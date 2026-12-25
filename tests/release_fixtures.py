"""A fixture consumer with release tags, SSH signing keys and a stand-in for the GitHub API, for the tests of the release
program of the part ``github-release``."""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit

from tests import temporary_support
from tests.ci_policy_support import read_workflow
from tests.pipeline_fixtures import CONFIGURATION, PART_FOLDER, REPOSITORY_ROOT, SCHEMAS, PipelineFixture, git, read_outputs
from tests.stand_in_server import StandInServer

SCRIPT = PART_FOLDER / "release.py"
import release  # noqa: E402  (tests.pipeline_fixtures puts the part folder on the module path)

RELEASE_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "release.yml"
PART = "github-release"
OWNER = "example-owner"
CONSUMER = f"{OWNER}/consumer"
CHANGES = f"https://github.com/{CONSUMER}"
FULL_CHANGELOG = f"**Full Changelog**: {CHANGES}/compare/v1.1.0...v1.2.0"
SIGNERS = ".github/allowed_signers"
TOKEN = "fixture-token"
# What a test needs to make a signed tag: the tests that sign skip without it.
SSH_KEYGEN = shutil.which("ssh-keygen")


def configuration(settings: str = "", tags: str = '["v*"]', files: str = "[dist/tool.zip]") -> str:
    """A configuration file with the release part; ``settings`` holds further lines of the part, each indented four spaces."""
    return f"version: 1\nparts:\n  {PART}:\n    tags: {tags}\n    allowed-signers: {SIGNERS}\n    files: {files}\n{settings}"


def kinds_configuration(*items: dict, **settings: object) -> str:
    values = {"allowed-signers": SIGNERS, "release-kinds": items, **settings}
    return f"version: 1\nparts:\n  {PART}: {json.dumps(values)}\n"


def release_kind(name: str, tag_pattern: str, **settings: object) -> dict:
    return {"name": name, "tags": [tag_pattern], "files": ["LICENSE.md"], **settings}


@dataclass(frozen=True)
class Outcome:
    status: int
    stdout: str
    stderr: str
    outputs: dict[str, str]
    summary: str

    @property
    def part(self) -> dict:
        return json.loads(self.outputs["plan"])["parts"][PART]


@dataclass
class Request:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes = b""
    query: dict = field(default_factory=dict)

    @property
    def document(self) -> dict:
        return json.loads(self.body.decode("utf-8"))


class GitHubStandIn:
    """A local HTTP server that answers the release requests of the fixture consumer as the GitHub API does, keeps the
    releases and their assets, and records every request."""

    def __init__(self) -> None:
        self.releases: dict[int, dict] = {}
        self.tags: dict[str, dict] = {}  # tag -> the object its ref holds: {"type": "commit" or "tag", "sha": ...}
        self.tag_objects: dict[str, dict] = {}  # SHA of a tag object -> the Git tag object document
        self.check_runs: dict[str, list[dict]] = {}  # commit -> check_runs list
        self.contents: dict[tuple[str, str], object] = {}  # (commit, path) -> the bytes of the file there, or the document that answers
        self.assets: dict[int, dict[str, bytes]] = {}
        self.asset_ids: dict[tuple[int, str], int] = {}
        self.workflow_assets: set[tuple[int, str]] = set()
        self.protected_branch: str | None = None
        self.immutable_releases = False
        self.withhold_immutable = False
        self.lose_patch_response = False
        self.after_patch: Callable[[int], None] | None = None
        self.next_release_id = 1
        self.latest: int | None = None
        self.unconfirmed_assets = False
        self.requests: list[Request] = []
        self.refuse: dict[tuple[str, str], int] = {}  # (method, start of the path, or the whole path followed by $) -> status
        self.after_upload: Callable[[], None] | None = None  # what happens in the repository once a file of a draft is uploaded
        self.owner = OWNER  # the owner of the repository as GitHub reports it
        # The body that releases/generate-notes answers with; None answers without a body.
        self.generated: str | None = f"## What's Changed\n* feat: add the export by @{OWNER} in {CHANGES}/pull/1\n\n{FULL_CHANGELOG}"
        stand_in = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def attached_assets(self, release_id: int) -> list[dict]:
                return [{"id": stand_in.asset_ids[release_id, name], "name": name, "state": "uploaded",
                         "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                         "uploader": {"login": "github-actions[bot]", "type": "Bot"} if (release_id, name) in stand_in.workflow_assets
                         else {"login": OWNER, "type": "User"}}
                        for name, data in stand_in.assets[release_id].items() if (release_id, name) in stand_in.asset_ids]

            def release_document(self, item: dict) -> dict:
                return {**item, "assets": [] if stand_in.unconfirmed_assets else self.attached_assets(item["id"])}

            def answer(self, code: int, document: object) -> None:
                payload = json.dumps(document).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def handle_request(self) -> None:
                address = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                request = Request(self.command, address.path, {name.lower(): value for name, value in self.headers.items()}, body, parse_qs(address.query))
                stand_in.requests.append(request)
                for (method, start), status in stand_in.refuse.items():
                    if method == self.command and (address.path == start.removesuffix("$") if start.endswith("$") else address.path.startswith(start)):
                        return self.answer(status, {"message": "refused"})
                prefix = f"/repos/{CONSUMER}/releases"
                upload = f"/upload/repos/{CONSUMER}/releases/"
                refs, objects, contents = f"/repos/{CONSUMER}/git/ref/tags/", f"/repos/{CONSUMER}/git/tags/", f"/repos/{CONSUMER}/contents/"
                if self.command == "GET" and address.path.startswith(contents):
                    path = unquote(address.path.removeprefix(contents))
                    held = stand_in.contents.get((request.query.get("ref", [""])[0], path))
                    if isinstance(held, bytes):
                        encoded = base64.encodebytes(held).decode("ascii")  # in lines of 76 characters, as GitHub answers
                        return self.answer(200, {"type": "file", "path": path, "encoding": "base64", "content": encoded})
                    return self.answer(200, held) if held is not None else self.answer(404, {"message": "Not Found"})
                if self.command == "GET" and address.path.startswith(refs):
                    tag = address.path.removeprefix(refs)
                    held = stand_in.tags.get(tag)
                    return self.answer(200, {"ref": f"refs/tags/{tag}", "object": held}) if held else self.answer(404, {"message": "Not Found"})
                if self.command == "GET" and address.path.startswith(objects):
                    named = stand_in.tag_objects.get(address.path.removeprefix(objects))
                    return self.answer(200, named) if named else self.answer(404, {"message": "Not Found"})
                if self.command == "GET" and address.path.startswith(f"/repos/{CONSUMER}/commits/") and address.path.endswith("/check-runs"):
                    commit = address.path.removeprefix(f"/repos/{CONSUMER}/commits/").removesuffix("/check-runs")
                    runs = stand_in.check_runs.get(commit, [])
                    return self.answer(200, {"total_count": len(runs), "check_runs": runs})
                if self.command == "GET" and address.path == f"/repos/{CONSUMER}":
                    return self.answer(200, {"full_name": CONSUMER, "owner": {"login": stand_in.owner}})
                if self.command == "GET" and address.path == f"/repos/{CONSUMER}/branches/main":
                    return self.answer(200, {"protected": stand_in.protected_branch is not None, "commit": {"sha": stand_in.protected_branch}})
                if self.command == "GET" and address.path == f"/repos/{CONSUMER}/immutable-releases":
                    if request.headers.get("authorization") != "Bearer fixture-admin":
                        return self.answer(403, {"message": "Administration: read required"})
                    return self.answer(200, {"enabled": stand_in.immutable_releases})
                if self.command == "GET" and address.path == prefix:  # newest first, in pages, drafts included as for a token that may push
                    size, page = int(request.query.get("per_page", ["30"])[0]), int(request.query.get("page", ["1"])[0])
                    listed = sorted(stand_in.releases.values(), key=lambda item: item["id"], reverse=True)
                    return self.answer(200, [self.release_document(item) for item in listed[(page - 1) * size:page * size]])
                if self.command == "GET" and address.path.startswith(prefix + "/") and address.path.endswith("/assets"):
                    number = int(address.path.removeprefix(prefix + "/").removesuffix("/assets"))
                    return self.answer(200, self.attached_assets(number)) if number in stand_in.assets else self.answer(404, None)
                if address.path.startswith(prefix + "/assets/"):
                    asset_id = int(address.path.removeprefix(prefix + "/assets/"))
                    key = next((key for key, value in stand_in.asset_ids.items() if value == asset_id), None)
                    if key is None or key[0] not in stand_in.assets:
                        return self.answer(404, None)
                    number, name = key
                    if self.command == "DELETE":
                        del stand_in.assets[number][name], stand_in.asset_ids[key]
                        stand_in.workflow_assets.discard(key)
                        self.send_response(204)
                        self.end_headers()
                        return None
                    payload = stand_in.assets[number][name]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return None
                if self.command == "POST" and address.path == prefix + "/generate-notes":
                    return self.answer(200, {"name": request.document["tag_name"], **({"body": stand_in.generated} if stand_in.generated is not None else {})})
                if self.command == "GET" and address.path.startswith(prefix + "/tags/"):
                    tag = address.path.removeprefix(prefix + "/tags/")
                    found = [item for item in stand_in.releases.values() if item["tag_name"] == tag and not item["draft"]]
                    return self.answer(200, self.release_document(found[0])) if found else self.answer(404, {"message": "Not Found"})
                if self.command == "GET" and address.path.startswith(prefix + "/"):
                    number = int(address.path.removeprefix(prefix + "/"))
                    item = stand_in.releases.get(number)
                    return self.answer(200, self.release_document(item)) if item else self.answer(404, {"message": "Not Found"})
                if self.command == "POST" and address.path == prefix:
                    number = stand_in.next_release_id
                    stand_in.next_release_id += 1
                    stand_in.releases[number] = {"id": number, "prerelease": False, **request.document,
                                                 "author": {"login": "github-actions[bot]", "type": "Bot"},
                                                 "html_url": f"https://github.invalid/{CONSUMER}/releases/{number}",
                                                 "upload_url": f"{stand_in.url}{upload}{number}/assets{{?name,label}}"}
                    stand_in.assets[number] = {}
                    return self.answer(201, stand_in.releases[number])
                if self.command == "POST" and address.path.startswith(upload):
                    number = int(address.path.removeprefix(upload).split("/")[0])
                    name = request.query["name"][0]
                    stand_in.assets[number][name] = body
                    asset_id = max(stand_in.asset_ids.values(), default=0) + 1
                    stand_in.asset_ids[number, name] = asset_id
                    stand_in.workflow_assets.add((number, name))
                    if stand_in.after_upload is not None:
                        stand_in.after_upload()
                    return self.answer(201, {"id": asset_id, "name": name, "state": "uploaded", "size": len(body)})
                if self.command == "PATCH" and address.path.startswith(prefix + "/"):
                    number = int(address.path.removeprefix(prefix + "/"))
                    stand_in.releases[number].update(request.document)
                    updated = stand_in.releases[number]
                    if not updated["draft"] and not updated["prerelease"] and request.document.get("make_latest", "true") == "true":
                        stand_in.latest = number
                    if stand_in.immutable_releases and not stand_in.withhold_immutable and not updated["draft"]:
                        updated["immutable"] = True
                    if stand_in.after_patch is not None:
                        stand_in.after_patch(number)
                    if stand_in.lose_patch_response:
                        return self.answer(503, {"message": "response lost"})
                    return self.answer(200, self.release_document(updated))
                if self.command == "DELETE" and address.path.startswith(prefix + "/"):
                    number = int(address.path.removeprefix(prefix + "/"))
                    if stand_in.releases.pop(number, None) is None:
                        return self.answer(404, {"message": "Not Found"})
                    del stand_in.assets[number]
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return None
                return self.answer(404, {"message": "Not Found"})

            do_GET = do_POST = do_PATCH = do_DELETE = handle_request

            def log_message(self, *arguments) -> None:
                pass

        self.server = StandInServer(Handler)
        self.url = self.server.url

    def close(self) -> None:
        self.server.close()

    def hold_release(self, tag: str, draft: bool = False, *, prerelease: bool = False, latest: bool = False) -> dict:
        """Let the repository hold a release of the tag: published, or a draft."""
        number = self.next_release_id
        self.next_release_id += 1
        self.releases[number] = {"id": number, "tag_name": tag, "name": tag, "body": "", "draft": draft, "prerelease": prerelease,
                                 "author": {"login": OWNER, "type": "User"}, "html_url": f"https://github.invalid/{CONSUMER}/releases/{number}",
                                 "upload_url": f"{self.url}/upload/repos/{CONSUMER}/releases/{number}/assets{{?name,label}}"}
        self.assets[number] = {}
        if latest:
            self.latest = number
        return self.releases[number]

    def hold_asset(self, release_id: int, name: str, data: bytes) -> None:
        self.assets[release_id][name] = data
        self.asset_ids.setdefault((release_id, name), max(self.asset_ids.values(), default=0) + 1)

    def generate_requests(self) -> list[dict]:
        """The documents of the requests to releases/generate-notes."""
        return [request.document for request in self.requests if request.method == "POST" and request.path.endswith("/releases/generate-notes")]

    def hold_tag(self, tag: str, commit: str, annotated: bool = True, *, tag_object: str | None = None, header_tag: str | None = None) -> str:
        """Let the repository hold the tag on the commit: through a tag object of its own, or as a lightweight tag."""
        if not annotated:
            self.tags[tag] = {"type": "commit", "sha": commit}
            return commit
        sha = tag_object or f"{len(self.tag_objects) + 10:040x}"
        self.tags[tag] = {"type": "tag", "sha": sha}
        self.tag_objects[sha] = {"sha": sha, "tag": tag if header_tag is None else header_tag, "object": {"type": "commit", "sha": commit}}
        return sha

    def hold_verdict(self, commit: str, status: str = "completed", conclusion: str | None = "success", *, app_id: int = 15368, run_id: int = 1) -> None:
        """Let the repository hold a ``ci / verdict`` check run on ``commit``."""
        self.check_runs.setdefault(commit, []).append(
            {"id": run_id, "name": "ci / verdict", "status": status, "conclusion": conclusion, "app": {"id": app_id}}
        )

    @property
    def published(self) -> list[dict]:
        return [item for item in self.releases.values() if not item["draft"]]


class ReleaseFixture(PipelineFixture):
    """A fixture consumer whose default branch ``main`` is also its remote-tracking branch ``origin/main``, as a checkout
    with the full history has it, checked against the real schema."""

    def setUp(self) -> None:
        super().setUp()
        self.schemas = SCHEMAS
        self.keys = self.directory / "keys"
        self.keys.mkdir()

    @temporary_support.measured("release-key")
    def key(self, name: str = "maintainer") -> tuple[Path, str]:
        """A new SSH key pair: the path of its private key and its line for an allowed-signers file."""
        path = self.keys / name
        subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(path)], check=True, capture_output=True)
        kind, public = path.with_suffix(".pub").read_text(encoding="utf-8").split()[:2]
        return path, f"{name}@example.invalid {kind} {public}\n"

    def repository_head(self) -> str:
        return git(self.repository, "rev-parse", "HEAD")

    def publish_main(self) -> None:
        """Make the default branch's tip what the checkout holds as ``origin/main``."""
        git(self.repository, "update-ref", "refs/remotes/origin/main", "refs/heads/main")

    def tag(self, name: str, key: Path | None = None, annotated: bool = True, commit: str = "HEAD") -> None:
        """A tag on the commit: signed with the key, annotated without a signature, or lightweight."""
        if key is not None:
            git(self.repository, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key.as_posix()}", "tag", "-s", "-m", f"Release {name}", name, commit)
        elif annotated:
            git(self.repository, "-c", "tag.gpgSign=false", "tag", "-a", "-m", f"Release {name}", name, commit)
        else:
            git(self.repository, "tag", name, commit)

    def arguments(self, command: str, *arguments: str) -> tuple[list[str], Path, Path]:
        outputs, summary = self.directory / "github-output", self.directory / "summary.md"
        for path in (outputs, summary):
            path.unlink(missing_ok=True)
        options = ["--root", str(self.repository), "--schemas", str(self.schemas), "--github-output", str(outputs)] if command == "plan" else []
        summary_options = ["--summary", str(summary)] if command != "verify-staged" else []
        return [command, *options, *summary_options, *arguments], outputs, summary

    def run_program(self, command: str, *arguments: str) -> Outcome:
        """Run a command of the release program in this process, through its command line."""
        argv, outputs, summary = self.arguments(command, *arguments)
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), mock.patch.dict(os.environ, {"GITHUB_TOKEN": TOKEN}):
            status = release.main(argv)
        return Outcome(status, stdout.getvalue(), stderr.getvalue(), read_outputs(outputs), summary.read_text(encoding="utf-8") if summary.exists() else "")

    def start_program(self, command: str, *arguments: str) -> Outcome:
        """Start the release program as a process of its own."""
        argv, outputs, summary = self.arguments(command, *arguments)
        completed = subprocess.run([sys.executable, str(SCRIPT), *argv], capture_output=True, text=True, encoding="utf-8", env={**os.environ, "GITHUB_TOKEN": TOKEN})
        return Outcome(completed.returncode, completed.stdout, completed.stderr, read_outputs(outputs), summary.read_text(encoding="utf-8") if summary.exists() else "")

    def plan(self, ref: str, *arguments: str) -> Outcome:
        return self.run_program("plan", "--ref", ref, *arguments)


@unittest.skipUnless(SSH_KEYGEN and shutil.which("bash"), "a signed fixture tag needs ssh-keygen, and the job's commands run in Bash")
class FixtureRelease(ReleaseFixture):
    """A release of a fixture consumer from the pushed tag to the published files: the plan, then the commands of the
    job that collects the files, then the publishing, as the workflow chains them."""

    def setUp(self) -> None:
        super().setUp()
        self.github = GitHubStandIn()
        self.addCleanup(self.github.close)
        self.maintainer, line = self.key()
        self.builds = 0
        self.commit({SIGNERS: line, "ci/build-release.sh": "mkdir -p dist\nprintf 'built from %s\\n' \"$(cat VERSION)\" > dist/tool.txt\n", "VERSION": "1.4.0\n", "LICENSE.md": "A licence.\n",
                     CONFIGURATION: configuration('    script: ci/build-release.sh\n    title: "Tool {version}"\n', files="[dist/tool.txt, LICENSE.md]")})
        self.publish_main()

    def release_run(self, tag: str, *, build_exit: int = 0, verdict: str = "success") -> tuple[Outcome, Outcome | None]:
        """The run of the release workflow for a pushed tag: the plan, and the publishing when the plan decides on it."""
        commit = git(self.repository, "rev-parse", f"refs/tags/{tag}^{{commit}}")
        self.github.hold_verdict(commit, conclusion=verdict, run_id=len(self.github.check_runs.get(commit, [])) + 1)
        planned = self.start_program("plan", "--ref", f"refs/tags/{tag}", "--repository", CONSUMER, "--api-url", self.github.url)
        if planned.status != 0 or not planned.part["run"]:
            return planned, None
        part = planned.part
        jobs = read_workflow(RELEASE_WORKFLOW)[1]["jobs"]
        self.builds += 1
        collected = self.directory / f"release-files-{self.builds}"
        git(self.repository, "checkout", "--quiet", "--detach", part["commit"])
        for step in jobs["github-release-files"]["steps"]:
            values = {"SCRIPT": part["script"], "FILES": part["files"], "COLLECTED": collected.as_posix()}
            if "run" in step and (step["name"].startswith("Collect") or part["script"]):
                completed = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]], cwd=self.repository, capture_output=True, text=True, encoding="utf-8",
                                           env={**os.environ, **{name: values[name] for name in step["env"]}})
                if completed.returncode != 0:
                    self.assertEqual(build_exit, completed.returncode, completed.stdout + completed.stderr)
                    return planned, None
        self.assertEqual(0, build_exit, "file collection and the package script both succeeded")
        path = self.directory / "release-plan.json"
        path.write_text(planned.outputs["plan"], encoding="utf-8")
        self.github.hold_tag(tag, commit, tag_object=part["tag-object"])
        if part["notes"]:  # GitHub holds the file as the tagged commit has it, whatever the job's script did to the working tree
            shown = subprocess.run(["git", "-C", str(self.repository), "cat-file", "blob", f"{part['commit']}:{part['notes']}"], capture_output=True, check=True)
            self.github.contents[(part["commit"], part["notes"])] = shown.stdout
        return planned, self.start_program("publish", "--plan", str(path), "--files", str(collected), "--repository", CONSUMER, "--api-url", self.github.url)

    def use_kinds(self, *items: dict, **files: str) -> str:
        return self.commit({CONFIGURATION: kinds_configuration(*items), "NOTES.md": "Notes from the tag.\n", **files})

    def dated_tag(self, name: str, day: int, commit: str = "HEAD") -> None:
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": f"2025-05-{day:02d}T12:00:00+00:00"}):
            self.tag(name, key=self.maintainer, commit=commit)

    def successful_release(self, tag: str) -> tuple[dict, dict]:
        planned, completed = self.release_run(tag)
        self.assertEqual(0, planned.status, planned.summary + planned.stderr)
        self.assertIsNotNone(completed)
        self.assertEqual(0, completed.status, completed.summary + completed.stderr)
        return planned.part, next(item for item in self.github.releases.values() if item["tag_name"] == tag)


__all__ = ["CHANGES", "CONFIGURATION", "CONSUMER", "FULL_CHANGELOG", "OWNER", "PART", "RELEASE_WORKFLOW", "SIGNERS", "SSH_KEYGEN", "TOKEN", "FixtureRelease",
           "GitHubStandIn", "Outcome", "ReleaseFixture", "configuration", "kinds_configuration", "release", "release_kind"]
