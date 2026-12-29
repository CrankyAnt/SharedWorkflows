"""Planning and upload behaviour for the ``nexus-release`` shared part."""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import math
import os
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from tests.pipeline_fixtures import PART_FOLDER, REPOSITORY_ROOT, git
from tests.release_fixtures import (
    CONFIGURATION,
    CONSUMER,
    PART,
    SIGNERS,
    SSH_KEYGEN,
    TOKEN,
    GitHubStandIn,
    ReleaseFixture,
    Request,
    release,
)
from tests.stand_in_server import StandInServer
from tests.workflow_commands import script_invocations

WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "release.yml"

NEXUS_PART = "nexus-release"
NEXUS_SCRIPT = PART_FOLDER / "nexus_release.py"
API_KEY = "fixture-nexus-key"


def combined_configuration(github: dict, nexus: dict | None = None) -> str:
    parts: dict[str, object] = {PART: github}
    if nexus is not None:
        parts[NEXUS_PART] = nexus
    return "version: 1\nparts: " + json.dumps(parts) + "\n"


@unittest.skipUnless(SSH_KEYGEN, "a signed fixture tag needs ssh-keygen")
class NexusReleasePlanTests(ReleaseFixture):
    def setUp(self) -> None:
        super().setUp()
        self.github = GitHubStandIn()
        self.addCleanup(self.github.close)
        self.maintainer, self.allowed = self.key("maintainer")

    def plan_tag(self, ref: str, *arguments: str) -> tuple[int, dict, str]:
        outcome = self.run_program("plan", "--ref", ref, "--repository", CONSUMER, "--api-url", self.github.url, *arguments)
        planned = json.loads(outcome.outputs["plan"]) if "plan" in outcome.outputs else {}
        return outcome.status, planned, outcome.summary

    def preflight_tag(self, ref: str, sha: str, *arguments: str) -> tuple[int, dict[str, str], str]:
        output_path = self.directory / "preflight-output"
        output_path.unlink(missing_ok=True)
        outcome = self.run_program(
            "preflight",
            "--schemas", str(self.schemas),
            "--ref", ref,
            "--sha", sha,
            "--repository", CONSUMER,
            "--api-url", self.github.url,
            "--github-output", str(output_path),
            *arguments,
        )
        outputs = (
            {line.split("=", 1)[0]: line.split("=", 1)[1] for line in output_path.read_text(encoding="utf-8").splitlines() if "=" in line}
            if output_path.is_file()
            else {}
        )
        return outcome.status, outputs, outcome.summary

    def test_single_release_hosted_tag_plans_github_and_nexus_with_defaults(self) -> None:
        config = combined_configuration(
            {"tags": ["v*"], "allowed-signers": SIGNERS, "files": ["dist/ExampleMod.zip"]},
            {"mod-id": "2760", "targets": [{"file-id": "9001", "asset": "ExampleMod.zip"}]},
        )
        self.commit({CONFIGURATION: config, SIGNERS: self.allowed, "dist/ExampleMod.zip": "bytes\n"})
        self.publish_main()
        commit = self.repository_head()
        self.github.hold_verdict(commit)
        self.tag("v1.2.3", key=self.maintainer)
        status, planned, summary = self.plan_tag("refs/tags/v1.2.3")
        self.assertEqual(0, status, summary)
        self.assertTrue(planned["parts"][PART]["run"])
        nexus = planned["parts"][NEXUS_PART]
        self.assertTrue(nexus["run"])
        self.assertEqual("v1.2.3", nexus["tag"])
        self.assertEqual(commit, nexus["commit"])
        self.assertEqual("2760", nexus["mod-id"])
        self.assertEqual(
            {
                "file-id": "9001",
                "asset": "ExampleMod.zip",
                "category": "main",
                "archive-previous": False,
                "update-mod-version": False,
                "display-name": "ExampleMod.zip",
            },
            nexus["target"],
        )

    def test_named_kinds_skip_unconfigured_or_draft_kinds_and_plan_local_build_target(self) -> None:
        config = combined_configuration(
            {
                "allowed-signers": SIGNERS,
                "release-kinds": [
                    {
                        "name": "stable",
                        "tags": ["v*"],
                        "local-build": {"files": ["ExampleMod.zip"], "archives": {"ExampleMod.zip": ["mod.dll"]}, "claims": ["loads"]},
                    },
                    {"name": "nightly", "tags": ["nightly/*"], "files": ["dist/Nightly.zip"], "prerelease": True},
                    {"name": "review", "tags": ["review/*"], "files": ["dist/Review.zip"], "draft": True},
                ],
            },
            {
                "mod-id": "2760",
                "targets": [
                    {
                        "release-kind": "stable",
                        "file-id": "9001",
                        "asset": "ExampleMod.zip",
                        "category": "optional",
                        "archive-previous": True,
                        "update-mod-version": True,
                        "display-name": "Example Mod",
                        "description": "Main release archive.",
                    }
                ],
            },
        )
        self.commit({CONFIGURATION: config, SIGNERS: self.allowed, "dist/Nightly.zip": "n\n", "dist/Review.zip": "r\n"})
        self.publish_main()
        commit = self.repository_head()
        self.github.hold_verdict(commit)
        self.tag("nightly/1", key=self.maintainer)
        self.tag("review/1", key=self.maintainer)
        self.tag("v1.0.0", key=self.maintainer)

        status, nightly, summary = self.plan_tag("refs/tags/nightly/1")
        self.assertEqual(0, status, summary)
        self.assertTrue(nightly["parts"][PART]["run"])
        self.assertFalse(nightly["parts"][NEXUS_PART]["run"])

        status, review, summary = self.plan_tag("refs/tags/review/1")
        self.assertEqual(0, status, summary)
        self.assertTrue(review["parts"][PART]["run"])
        self.assertFalse(review["parts"][NEXUS_PART]["run"])

        status, local, summary = self.plan_tag(
            "refs/heads/main", "--event-name", "workflow_dispatch", "--dispatch-tag", "v1.0.0"
        )
        self.assertEqual(0, status, summary)
        self.assertFalse(local["parts"][PART]["run"])
        self.assertTrue(local["parts"][PART]["local-build"])
        self.assertTrue(local["parts"][NEXUS_PART]["run"])
        self.assertEqual("stable", local["parts"][NEXUS_PART]["target"]["release-kind"])
        self.assertEqual("Main release archive.", local["parts"][NEXUS_PART]["target"]["description"])

    def test_absent_nexus_release_part_sets_run_false(self) -> None:
        config = combined_configuration({"tags": ["v*"], "allowed-signers": SIGNERS, "files": ["dist/ExampleMod.zip"]})
        self.commit({CONFIGURATION: config, SIGNERS: self.allowed, "dist/ExampleMod.zip": "bytes\n"})
        self.publish_main()
        commit = self.repository_head()
        self.github.hold_verdict(commit)
        self.tag("v1.0.0", key=self.maintainer)
        status, planned, summary = self.plan_tag("refs/tags/v1.0.0")
        self.assertEqual(0, status, summary)
        self.assertTrue(planned["parts"][PART]["run"])
        self.assertFalse(planned["parts"][NEXUS_PART]["run"])

    def test_manual_dispatch_retries_nexus_only_for_already_published_verified_hosted_release(self) -> None:
        config = combined_configuration(
            {"tags": ["v*"], "allowed-signers": SIGNERS, "files": ["dist/ExampleMod.zip"]},
            {"mod-id": "2760", "targets": [{"file-id": "9001", "asset": "ExampleMod.zip"}]},
        )
        self.commit({CONFIGURATION: config, SIGNERS: self.allowed, "dist/ExampleMod.zip": "bytes\n"})
        self.publish_main()
        commit = self.repository_head()
        self.github.contents[(commit, CONFIGURATION)] = config.encode("utf-8")
        self.github.hold_verdict(commit)
        self.tag("v1.2.3", key=self.maintainer)
        tag_object = git(self.repository, "rev-parse", "refs/tags/v1.2.3")
        self.github.hold_tag("v1.2.3", commit, tag_object=tag_object)

        # Preflight accepts manual dispatch for a hosted nexus-release target.
        pre_status, pre_outputs, pre_summary = self.preflight_tag(
            "refs/heads/main", commit, "--event-name", "workflow_dispatch", "--dispatch-tag", "v1.2.3"
        )
        self.assertEqual(0, pre_status, pre_summary)
        self.assertEqual("true", pre_outputs["match"])
        self.assertEqual(commit, pre_outputs["checkout"])

        # Without a published non-draft release, plan fails.
        self.github.hold_release("v1.2.3", draft=True)
        missing_status, _, missing_summary = self.plan_tag(
            "refs/heads/main", "--event-name", "workflow_dispatch", "--dispatch-tag", "v1.2.3"
        )
        self.assertEqual(1, missing_status, missing_summary)
        self.assertIn("no published GitHub release", missing_summary)

        # Once published, plan skips github-release and schedules nexus-release only.
        self.github.releases.clear()
        self.github.hold_release("v1.2.3", draft=False)
        status, planned, summary = self.plan_tag(
            "refs/heads/main", "--event-name", "workflow_dispatch", "--dispatch-tag", "v1.2.3"
        )
        self.assertEqual(0, status, summary)
        self.assertFalse(planned["parts"][PART]["run"])
        self.assertNotIn("local-build", planned["parts"][PART])
        self.assertTrue(planned["parts"][NEXUS_PART]["run"])
        self.assertEqual("v1.2.3", planned["parts"][NEXUS_PART]["tag"])

        # An unsigned tag or failing verdict still fails manual retry.
        self.tag("v1.2.4", annotated=True)
        self.github.hold_release("v1.2.4", draft=False)
        bad_sig, _, bad_sig_summary = self.plan_tag(
            "refs/heads/main", "--event-name", "workflow_dispatch", "--dispatch-tag", "v1.2.4"
        )
        self.assertEqual(1, bad_sig, bad_sig_summary)
        self.assertIn("no valid signature", bad_sig_summary)


class NexusStandIn:
    """Local HTTP stand-in implementing Nexus Mods v3 REST endpoints and S3 presigned URLs."""

    def __init__(self) -> None:
        self.api_key = API_KEY
        self.versions: dict[str, list[dict]] = {}  # file_id -> list of version dicts
        self.changelogs: dict[str, list[dict]] = {}  # mod_id -> list of {version, entries}
        self.uploads: dict[str, dict] = {}
        self.s3_objects: dict[str, bytes] = {}
        self.s3_parts: dict[str, dict[int, tuple[bytes, str]]] = {}
        self.requests: list[Request] = []
        self.s3_requests: list[Request] = []
        self.refuse: dict[tuple[str, str], tuple[int, object]] = {}
        self.poll_reads_until_available = 1
        self.poll_state_override: str | None = None
        self.changelog_meta_override: dict | None = None
        self.part_size_bytes = 16
        self.changelog_page_size_cap = 100
        self.next_upload = 1
        self.next_version = 100
        stand_in = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, code: int, document: object, headers: dict[str, str] | None = None) -> None:
                payload = json.dumps(document).encode("utf-8") if document is not None else b""
                self.send_response(code)
                if document is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for key, val in (headers or {}).items():
                    self.send_header(key, val)
                self.end_headers()
                if payload:
                    self.wfile.write(payload)

            def handle_request(self) -> None:
                address = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                headers = {name.lower(): value for name, value in self.headers.items()}
                req = Request(self.command, address.path, headers, body, parse_qs(address.query))

                if address.path.startswith("/s3/"):
                    stand_in.s3_requests.append(req)
                    if "apikey" in headers:
                        return self.answer(400, {"detail": "apikey must not be sent to S3 presigned URLs"})
                    if self.command == "PUT" and address.path.startswith("/s3/single/"):
                        if headers.get("content-type") != "application/octet-stream":
                            return self.answer(400, {"detail": f"expected Content-Type application/octet-stream, got {headers.get('content-type')!r}"})
                        upload_id = address.path.removeprefix("/s3/single/")
                        record = stand_in.uploads.get(upload_id)
                        if record is None:
                            return self.answer(404, {"detail": "unknown upload"})
                        expected_md5 = base64.b64encode(bytes.fromhex(record["md5"])).decode("ascii")
                        if headers.get("content-md5") != expected_md5:
                            return self.answer(400, {"detail": "Content-MD5 mismatch"})
                        expected_disp = f'attachment; filename="{record["filename"]}"'
                        if headers.get("content-disposition") != expected_disp:
                            return self.answer(400, {"detail": "Content-Disposition mismatch"})
                        stand_in.s3_objects[upload_id] = body
                        return self.answer(200, None)
                    if self.command == "PUT" and address.path.startswith("/s3/part/"):
                        if headers.get("content-type") != "application/octet-stream":
                            return self.answer(400, {"detail": f"expected Content-Type application/octet-stream, got {headers.get('content-type')!r}"})
                        _, _, _, upload_id, part_text = address.path.split("/", 4)
                        part_num = int(part_text)
                        etag = hashlib.md5(body).hexdigest()  # noqa: S324 - S3 ETag simulation
                        stand_in.s3_parts.setdefault(upload_id, {})[part_num] = (body, etag)
                        return self.answer(200, None, {"ETag": f'"{etag}"'})
                    if self.command == "POST" and address.path.startswith("/s3/complete/"):
                        if headers.get("content-type") != "application/xml":
                            return self.answer(400, {"detail": f"expected Content-Type application/xml, got {headers.get('content-type')!r}"})
                        upload_id = address.path.removeprefix("/s3/complete/")
                        root = ET.fromstring(body.decode("utf-8"))
                        assembled = bytearray()
                        parts_map = stand_in.s3_parts.get(upload_id, {})
                        for part_el in root.findall("Part"):
                            num = int(part_el.findtext("PartNumber") or "0")
                            etag = (part_el.findtext("ETag") or "").strip('"')
                            if num not in parts_map or parts_map[num][1] != etag:
                                return self.answer(400, {"detail": f"invalid part {num}"})
                            assembled.extend(parts_map[num][0])
                        stand_in.s3_objects[upload_id] = bytes(assembled)
                        return self.answer(200, None)
                    return self.answer(404, {"detail": "unknown s3 route"})

                stand_in.requests.append(req)
                if headers.get("apikey") != stand_in.api_key:
                    return self.answer(403, {"title": "Forbidden", "status": 403, "detail": "Invalid API key"})
                for (method, pattern), (status, payload) in stand_in.refuse.items():
                    if method == self.command and (
                        address.path == pattern.removesuffix("$") if pattern.endswith("$") else address.path.startswith(pattern)
                    ):
                        return self.answer(status, payload)

                if self.command == "POST" and address.path == "/v3/uploads":
                    doc = req.document
                    if type(doc.get("size_bytes")) is not int or not doc.get("md5"):
                        return self.answer(422, {"title": "Unprocessable Entity", "status": 422, "detail": "size_bytes int and md5 required"})
                    upload_id = f"upload-{stand_in.next_upload}"
                    stand_in.next_upload += 1
                    stand_in.uploads[upload_id] = {
                        "id": upload_id,
                        "state": "created",
                        "filename": doc["filename"],
                        "size_bytes": doc["size_bytes"],
                        "md5": doc["md5"],
                        "polls": 0,
                        "mode": "single",
                    }
                    return self.answer(
                        201,
                        {
                            "data": {
                                "id": upload_id,
                                "user": {"id": "1"},
                                "state": "created",
                                "presigned_url": f"{stand_in.url}/s3/single/{upload_id}",
                            }
                        },
                    )
                if self.command == "POST" and address.path == "/v3/uploads/multipart":
                    doc = req.document
                    if type(doc.get("size_bytes")) is not int:
                        return self.answer(422, {"title": "Unprocessable Entity", "status": 422, "detail": "size_bytes int required"})
                    upload_id = f"upload-{stand_in.next_upload}"
                    stand_in.next_upload += 1
                    part_count = max(1, math.ceil(doc["size_bytes"] / stand_in.part_size_bytes))
                    stand_in.uploads[upload_id] = {
                        "id": upload_id,
                        "state": "created",
                        "filename": doc["filename"],
                        "size_bytes": doc["size_bytes"],
                        "polls": 0,
                        "mode": "multipart",
                    }
                    return self.answer(
                        201,
                        {
                            "data": {
                                "id": upload_id,
                                "user": {"id": "1"},
                                "state": "created",
                                "part_size_bytes": stand_in.part_size_bytes,
                                "part_presigned_urls": [f"{stand_in.url}/s3/part/{upload_id}/{i}" for i in range(1, part_count + 1)],
                                "complete_presigned_url": f"{stand_in.url}/s3/complete/{upload_id}",
                            }
                        },
                    )
                if self.command == "POST" and address.path.startswith("/v3/uploads/") and address.path.endswith("/finalise"):
                    if "content-type" in headers:
                        return self.answer(400, {"detail": f"unexpected Content-Type: {headers['content-type']}"})
                    upload_id = address.path.removeprefix("/v3/uploads/").removesuffix("/finalise")
                    record = stand_in.uploads.get(upload_id)
                    if record is None or upload_id not in stand_in.s3_objects:
                        return self.answer(404, {"detail": "upload not found or bytes missing"})
                    record["finalised"] = True
                    state = "available" if stand_in.poll_reads_until_available == 0 else "created"
                    record["state"] = state
                    return self.answer(200, {"data": {"id": upload_id, "user": {"id": "1"}, "state": state}})
                if self.command == "GET" and address.path.startswith("/v3/uploads/"):
                    upload_id = address.path.removeprefix("/v3/uploads/")
                    record = stand_in.uploads.get(upload_id)
                    if record is None:
                        return self.answer(404, {"detail": "upload not found"})
                    record["polls"] += 1
                    if stand_in.poll_state_override is not None:
                        record["state"] = stand_in.poll_state_override
                    elif record["polls"] >= stand_in.poll_reads_until_available:
                        record["state"] = "available"
                    return self.answer(200, {"data": {"id": upload_id, "user": {"id": "1"}, "state": record["state"]}})
                if address.path.startswith("/v3/mod-files/") and address.path.endswith("/versions"):
                    file_id = address.path.removeprefix("/v3/mod-files/").removesuffix("/versions")
                    if self.command == "GET":
                        return self.answer(200, {"data": {"versions": stand_in.versions.get(file_id, [])}})
                    if self.command == "POST":
                        doc = req.document
                        upload_id = doc.get("upload_id")
                        if upload_id not in stand_in.uploads or stand_in.uploads[upload_id]["state"] != "available":
                            return self.answer(422, {"detail": "upload not available"})
                        version_id = str(stand_in.next_version)
                        stand_in.next_version += 1
                        created = {
                            "id": version_id,
                            "name": doc["name"],
                            "version": doc["version"],
                            "category": doc["file_category"],
                            "description": doc.get("description"),
                            "archive_existing_file": doc.get("archive_existing_file", False),
                            "update_mod_version": doc.get("update_mod_version", False),
                            "upload_id": upload_id,
                        }
                        stand_in.versions.setdefault(file_id, []).append(created)
                        return self.answer(
                            201,
                            {
                                "data": {
                                    "file": {"id": file_id, "game_scoped_id": "1", "name": doc["name"], "file_category": doc["file_category"]},
                                    "version": {"id": version_id, "position": "1"},
                                }
                            },
                        )
                if address.path.startswith("/v3/mods/") and address.path.endswith("/changelogs"):
                    mod_id = address.path.removeprefix("/v3/mods/").removesuffix("/changelogs")
                    if self.command == "GET":
                        page = int(req.query.get("page", ["1"])[0])
                        page_size = min(int(req.query.get("page_size", ["20"])[0]), stand_in.changelog_page_size_cap)
                        items = stand_in.changelogs.get(mod_id, [])
                        start = (page - 1) * page_size
                        meta = (
                            stand_in.changelog_meta_override
                            if stand_in.changelog_meta_override is not None
                            else {"page": page, "page_size": page_size, "total_count": len(items)}
                        )
                        return self.answer(
                            200,
                            {
                                "data": items[start : start + page_size],
                                "meta": meta,
                            },
                        )
                    if self.command == "POST":
                        doc = req.document
                        stand_in.changelogs.setdefault(mod_id, []).append({"version": doc["version"], "entries": [doc["changelog"]]})
                        return self.answer(201, {"data": {"version": doc["version"], "changelog": doc["changelog"]}})
                return self.answer(404, {"detail": f"unhandled {self.command} {address.path}"})

            do_GET = do_POST = do_PUT = handle_request

            def log_message(self, *arguments) -> None:
                pass

        self.server = StandInServer(Handler)
        self.url = self.server.url

    def close(self) -> None:
        self.server.close()


class NexusReleaseUploadTests(ReleaseFixture):
    def setUp(self) -> None:
        super().setUp()
        self.github = GitHubStandIn()
        self.addCleanup(self.github.close)
        self.nexus = NexusStandIn()
        self.addCleanup(self.nexus.close)

    def write_plan(
        self,
        *,
        tag: str = "v1.2.3",
        mod_id: str = "2760",
        file_id: str = "9001",
        asset: str = "ExampleMod.zip",
        category: str = "main",
        archive_previous: bool = False,
        update_mod_version: bool = False,
        display_name: str | None = None,
        description: str | None = None,
    ) -> Path:
        target: dict[str, object] = {
            "file-id": file_id,
            "asset": asset,
            "category": category,
            "archive-previous": archive_previous,
            "update-mod-version": update_mod_version,
            "display-name": display_name if display_name is not None else asset,
        }
        if description is not None:
            target["description"] = description
        document = {
            "parts": {
                NEXUS_PART: {
                    "run": True,
                    "reason": "test",
                    "tag": tag,
                    "commit": "a" * 40,
                    "mod-id": mod_id,
                    "target": target,
                }
            }
        }
        path = self.directory / "nexus-plan.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def run_upload(
        self,
        plan_path: Path,
        *,
        api_key: str | None = API_KEY,
        start: bool = False,
        single_part_limit: int | None = None,
    ) -> tuple[int, str, str, str]:
        summary = self.directory / "nexus-summary.md"
        summary.unlink(missing_ok=True)
        argv = [
            "upload",
            "--plan", str(plan_path),
            "--repository", CONSUMER,
            "--github-api-url", self.github.url,
            "--nexus-api-url", f"{self.nexus.url}/v3",
            "--summary", str(summary),
        ]
        env_updates = {"GITHUB_TOKEN": TOKEN}
        if api_key is not None:
            env_updates["NEXUSMODS_API_KEY"] = api_key
        if start:
            env = {k: v for k, v in os.environ.items() if k != "NEXUSMODS_API_KEY"}
            env.update(env_updates)
            completed = subprocess.run([sys.executable, str(NEXUS_SCRIPT), *argv], capture_output=True, text=True, encoding="utf-8", env=env)
            return completed.returncode, completed.stdout, completed.stderr, summary.read_text(encoding="utf-8") if summary.exists() else ""
        import nexus_release  # noqa: PLC0415

        stdout, stderr = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(redirect_stdout(stdout))
            stack.enter_context(redirect_stderr(stderr))
            stack.enter_context(mock.patch.dict(os.environ, env_updates, clear=False))
            stack.enter_context(mock.patch.object(nexus_release, "POLL_INITIAL_DELAY", 0.0))
            stack.enter_context(mock.patch.object(nexus_release, "READ_RETRY_BACKOFF", 0.0))
            if single_part_limit is not None:
                stack.enter_context(mock.patch.object(nexus_release, "SINGLE_PART_LIMIT", single_part_limit))
            saved = os.environ.pop("NEXUSMODS_API_KEY", None) if api_key is None else None
            try:
                status = nexus_release.main(argv)
            finally:
                if saved is not None:
                    os.environ["NEXUSMODS_API_KEY"] = saved
        return status, stdout.getvalue(), stderr.getvalue(), summary.read_text(encoding="utf-8") if summary.exists() else ""

    def test_single_part_upload_strips_marker_sends_md5_and_posts_changelog(self) -> None:
        asset_bytes = b"PK\x03\x04example-mod-payload-bytes"
        rel = self.github.hold_release("v1.2.3", draft=False)
        marker = release.release_marker("stable", rel["id"], {"tag": "v1.2.3", "tag-object": "b" * 40, "commit": "a" * 40})
        rel["body"] = f"## Changes\n* feat: add support\n\n{marker}"
        self.github.hold_asset(rel["id"], "ExampleMod.zip", asset_bytes)

        plan_path = self.write_plan(
            tag="v1.2.3",
            category="optional",
            archive_previous=True,
            update_mod_version=True,
            display_name="Example Mod (Main)",
            description="Main release file.",
        )
        status, stdout, stderr, summary = self.run_upload(plan_path, start=True)
        self.assertEqual(0, status, stdout + stderr + summary)
        self.assertNotIn(API_KEY, stdout + stderr + summary)

        # Verify single-part upload with MD5 and S3 headers without apikey.
        upload_req = next(r for r in self.nexus.requests if r.method == "POST" and r.path == "/v3/uploads")
        self.assertEqual(
            {"size_bytes": len(asset_bytes), "filename": "ExampleMod.zip", "md5": hashlib.md5(asset_bytes).hexdigest()},  # noqa: S324
            upload_req.document,
        )
        self.assertFalse(any(r.path == "/v3/uploads/multipart" for r in self.nexus.requests))
        self.assertEqual(1, len(self.nexus.s3_requests))
        s3_put = self.nexus.s3_requests[0]
        self.assertEqual("PUT", s3_put.method)
        self.assertEqual("application/octet-stream", s3_put.headers.get("content-type"))
        self.assertEqual(str(len(asset_bytes)), s3_put.headers.get("content-length"))
        self.assertEqual(base64.b64encode(hashlib.md5(asset_bytes).digest()).decode("ascii"), s3_put.headers.get("content-md5"))  # noqa: S324
        self.assertEqual('attachment; filename="ExampleMod.zip"', s3_put.headers.get("content-disposition"))
        self.assertNotIn("apikey", s3_put.headers)
        finalise_req = next(r for r in self.nexus.requests if r.method == "POST" and r.path == "/v3/uploads/upload-1/finalise")
        self.assertEqual("0", finalise_req.headers.get("content-length"))
        self.assertNotIn("content-type", finalise_req.headers)
        self.assertEqual(asset_bytes, self.nexus.s3_objects["upload-1"])

        # Verify version creation payload and changelog without workflow marker.
        created = self.nexus.versions["9001"]
        self.assertEqual(1, len(created))
        self.assertEqual("1.2.3", created[0]["version"])
        self.assertEqual("Example Mod (Main)", created[0]["name"])
        self.assertEqual("optional", created[0]["category"])
        self.assertEqual("Main release file.", created[0]["description"])
        self.assertTrue(created[0]["archive_existing_file"])
        self.assertTrue(created[0]["update_mod_version"])
        self.assertEqual([{"version": "1.2.3", "entries": ["Changes: feat: add support"]}], self.nexus.changelogs["2760"])

    def test_release_body_without_text_skips_changelog_submission(self) -> None:
        rel = self.github.hold_release("v2.0.0", draft=False)
        marker = release.release_marker("stable", rel["id"], {"tag": "v2.0.0", "tag-object": "b" * 40, "commit": "a" * 40})
        rel["body"] = f"## Changes\n\n![screenshot](shot.png)\n\n{marker}\n"
        self.github.hold_asset(rel["id"], "ExampleMod.zip", b"mod-bytes")
        status, stdout, stderr, summary = self.run_upload(self.write_plan(tag="v2.0.0"))
        self.assertEqual(0, status, stdout + stderr + summary)
        self.assertEqual(1, len(self.nexus.versions["9001"]))
        self.assertEqual([], self.nexus.changelogs.get("2760", []))
        self.assertFalse(any(r.method == "POST" and r.path.endswith("/changelogs") for r in self.nexus.requests))

    def test_release_notes_reach_nexus_mods_as_plain_text_with_one_change_per_line(self) -> None:
        cases = {
            "worked example": (
                "First release.\n\n- Move objects, turn them off or\n  copy them to another place.\n\n### Fixed\n\n"
                "- The **gate** closes again. See the [wiki](https://example.com/wiki).\n",
                "First release.\nMove objects, turn them off or copy them to another place.\nFixed: The gate closes again. See the wiki.",
            ),
            "Windows line endings": ("- One\r\n  more\r\n- Two\r\n", "One more\nTwo"),
            "byte-order mark": ("\ufeff## Fixed\r\n\r\n- a\r\n", "Fixed: a"),
            "list markers": ("- a\n* b\n+ c\n\n1. d\n2) e\n- [x] f\n- [ ] > 30 fps\n", "a\nb\nc\nd\ne\nf\n> 30 fps"),
            "nested items": ("- a\n  - b\n    1. c\n       more\n\n       next\n- d\n", "a\nb\nc more\nnext\nd"),
            "nested items indented with tabs": ("-\ta\n\t- b\n\t\t- c\n", "a\nb\nc"),
            "blank line with a space in an item": ("- a\n \n  - **b**\n    c\n", "a\nb c"),
            "lazy continuation": ("- a\nb\n> c\nd\n", "a b\nc d"),
            "a wrapped line that starts with a number": ("Needs version\n2. or newer.\n", "Needs version 2. or newer."),
            "hard breaks": ("one  \ntwo\\\nthree\n", "one two three"),
            "emphasis": ("**a** *b* __c__ _d_ ***e*** **f *g*** ~~h~~ un*frigging*real", "a b c d e f g h unfriggingreal"),
            "emphasis around a link": ("**[a](https://example.com)** and [*b*](<x y> \"t\")", "a and b"),
            "characters that are not syntax": (
                "snake_case 2 * 3 *.dll a ~ b C# 1 < 2 [note] !important `",
                "snake_case 2 * 3 *.dll a ~ b C# 1 < 2 [note] !important `",
            ),
            "two file patterns": ("Loads *.dll and *.exe files", "Loads *.dll and *.exe files"),
            "escapes and entities": ("\\*a\\* \\_b C:\\Mods R&amp;D &lt;x&gt; AT&T", "*a* _b C:\\Mods R&D <x> AT&T"),
            "code spans": ("`**a**` ``b ` c`` `[d](e)` `<!-- f -->` `g\\`", "**a** b ` c [d](e) <!-- f --> g\\"),
            "fenced code": ("```ini\n# a\n\n  *b* = `c`\n```\nafter\n~~~\n- d\n~~~\n", "# a\n  *b* = `c`\nafter\n- d"),
            "fenced code in an item": ("- a\n  ```\n  **b**\n  ```\n- c\n", "a\n**b**\nc"),
            "indented code": ("a\n\n    **b**\n\nc\n", "a\n**b**\nc"),
            "indented code after an empty item": ("-\n\n    - **b**\n", "- **b**"),
            "quotes": ("> a\n> b\n>\n> - c\n>> d\n", "a b\nc\nd"),
            "links": (
                "[a](https://example.com/x_(y)) [b][ref] [ref][] [ref] <https://example.com/_c_> https://example.com/*d*_e_?f=1&amp=2\n\n"
                "[ref]: https://example.com 'title'\n",
                "a b ref ref https://example.com/_c_ https://example.com/*d*_e_?f=1&amp=2",
            ),
            "emphasised address": ("**Full Changelog**: **https://example.com/a...b**", "Full Changelog: https://example.com/a...b"),
            "emphasised address in parentheses": (
                "a (*see https://example.com/b*). (https://example.com/x_(y)) &lt;https://example.com/c&gt;",
                "a (see https://example.com/b). (https://example.com/x_(y)) <https://example.com/c>",
            ),
            "images": ("![a](b.png)\n\nc ![d][ref] e [![f](g)](h)\n\n- ![i](j)\n\n[ref]: k.png\n", "c e"),
            "comments": ("a <!-- b --> c\n<!-- d\n\n- e\n-->\n\nf\n<!-- g --> h\n", "a c\nf\nh"),
            "headings": ("a\n\n## **B** `c` ##\n\nd\n\n- e\n\n### F:\ng\n\nH\n---\ni\n", "a\nB c: d\nB c: e\nF: g\nH: i"),
            "code under a heading": ("## A\n```\nb\n\nc\n```\n", "A: b\nA: c"),
            "headings without content": ("## A\n### B\n- c\n## D\n", "B: c"),
            "headings that end a prefix": (
                "## A\nb\n# C\nd\n## A\ne\n## v1.2.3\nf\n## A\ng\n## 1.2.3\nh\n## A\ni\n## What's Changed\n* j\n## A\nk\n\nL\n===\nm\n",
                "A: b\nd\nA: e\nf\nA: g\nh\nA: i\nj\nA: k\nm",
            ),
            "GitHub's generated notes": (
                "## What's Changed\n### New\n* a by @b in https://example.com/1\n\n## New Contributors\n* @b made their first contribution\n\n"
                "**Full Changelog**: https://example.com/compare/v1.2.2...v1.2.3",
                "New: a by @b in https://example.com/1\nNew Contributors: @b made their first contribution\n"
                "Full Changelog: https://example.com/compare/v1.2.2...v1.2.3",
            ),
            "other versions": ("## 1.2.2\na\n", "1.2.2: a"),
            "separators": ("a\n\n---\n* * *\nb\n", "a\nb"),
            "own release verification section": ("- a\n\n## Release verification\n\nChecked by hand.\n", "a\nRelease verification: Checked by hand."),
        }
        for name, (notes, expected) in cases.items():
            with self.subTest(name):
                self.nexus.versions["9001"] = [{"id": "1", "version": "1.2.3"}]
                self.nexus.changelogs["2760"] = []
                self.github.releases.clear()
                rel = self.github.hold_release("v1.2.3", draft=False)
                rel["body"] = notes
                self.github.hold_asset(rel["id"], "ExampleMod.zip", b"mod-bytes")
                status, stdout, stderr, summary = self.run_upload(self.write_plan(tag="v1.2.3"))
                self.assertEqual(0, status, stdout + stderr + summary)
                self.assertEqual([{"version": "1.2.3", "entries": [expected]}], self.nexus.changelogs["2760"])

    def test_multipart_upload_runs_when_asset_exceeds_single_part_limit(self) -> None:
        asset_bytes = bytes(range(40))
        rel = self.github.hold_release("v3.0.0", draft=False)
        rel["body"] = "Large archive release."
        self.github.hold_asset(rel["id"], "ExampleMod.zip", asset_bytes)
        status, stdout, stderr, summary = self.run_upload(self.write_plan(tag="v3.0.0"), single_part_limit=16)
        self.assertEqual(0, status, stdout + stderr + summary)
        self.assertFalse(any(r.path == "/v3/uploads" for r in self.nexus.requests))
        mp_req = next(r for r in self.nexus.requests if r.method == "POST" and r.path == "/v3/uploads/multipart")
        self.assertEqual({"size_bytes": 40, "filename": "ExampleMod.zip"}, mp_req.document)
        self.assertEqual(4, len(self.nexus.s3_requests))  # 3 part PUTs + 1 complete POST
        part_puts = self.nexus.s3_requests[:3]
        for expected_length, part_req in zip((16, 16, 8), part_puts, strict=True):
            self.assertEqual("PUT", part_req.method)
            self.assertEqual("application/octet-stream", part_req.headers.get("content-type"))
            self.assertEqual(str(expected_length), part_req.headers.get("content-length"))
            self.assertNotIn("apikey", part_req.headers)
        complete_req = self.nexus.s3_requests[3]
        self.assertEqual("POST", complete_req.method)
        self.assertEqual("application/xml", complete_req.headers.get("content-type"))
        self.assertEqual(str(len(complete_req.body)), complete_req.headers.get("content-length"))
        self.assertNotIn("apikey", complete_req.headers)
        finalise_req = next(r for r in self.nexus.requests if r.method == "POST" and r.path == "/v3/uploads/upload-1/finalise")
        self.assertEqual("0", finalise_req.headers.get("content-length"))
        self.assertNotIn("content-type", finalise_req.headers)
        self.assertEqual(asset_bytes, self.nexus.s3_objects["upload-1"])
        self.assertEqual("3.0.0", self.nexus.versions["9001"][0]["version"])

    def test_invalid_version_draft_release_missing_asset_or_missing_key_fail_before_upload(self) -> None:
        cases = (
            ("invalid version slash", "preview/2026-12-24", False, True, API_KEY, "version"),
            ("invalid version plus", "v1.0.0+build1", False, True, API_KEY, "version"),
            ("invalid version length", "v" + "1" * 51, False, True, API_KEY, "version"),
            ("draft release", "v1.0.0", True, True, API_KEY, "no published non-draft GitHub release"),
            ("missing asset", "v1.0.0", False, False, API_KEY, "has no uploaded asset"),
            ("missing api key", "v1.0.0", False, True, None, "NEXUSMODS_API_KEY"),
            ("blank api key", "v1.0.0", False, True, "   ", "NEXUSMODS_API_KEY"),
        )
        for label, tag, is_draft, with_asset, key, expected in cases:
            with self.subTest(case=label):
                self.github.releases.clear()
                self.github.assets.clear()
                self.github.asset_ids.clear()
                self.nexus.requests.clear()
                self.nexus.s3_requests.clear()
                rel = self.github.hold_release(tag, draft=is_draft)
                rel["body"] = "Notes"
                if with_asset:
                    self.github.hold_asset(rel["id"], "ExampleMod.zip", b"payload")
                status, stdout, stderr, summary = self.run_upload(self.write_plan(tag=tag), api_key=key)
                self.assertEqual(1, status, stdout + stderr + summary)
                self.assertIn(expected, summary + stdout)
                self.assertFalse(any(r.method == "POST" for r in self.nexus.requests))
                self.assertEqual([], self.nexus.s3_requests)
                self.assertIn(rel["id"], self.github.releases)

    def test_retry_after_changelog_failure_skips_duplicate_upload_and_subsequent_retry_is_noop(self) -> None:
        rel = self.github.hold_release("v1.5.0", draft=False)
        rel["body"] = "Changelog text."
        self.github.hold_asset(rel["id"], "ExampleMod.zip", b"payload")
        # Seed prior changelogs across 2 pages to verify pagination.
        self.nexus.changelog_page_size_cap = 2
        self.nexus.changelogs["2760"] = [
            {"version": "1.0.0", "entries": ["Initial"]},
            {"version": "1.1.0", "entries": ["Update 1"]},
            {"version": "1.2.0", "entries": ["Update 2"]},
        ]
        plan_path = self.write_plan(tag="v1.5.0")

        # Run 1: version succeeds, changelog fails with HTTP 503.
        self.nexus.refuse[("POST", "/v3/mods/2760/changelogs$")] = (503, {"title": "Service Unavailable", "detail": "Try later"})
        status1, stdout1, stderr1, summary1 = self.run_upload(plan_path)
        self.assertEqual(1, status1, stdout1 + stderr1 + summary1)
        self.assertIn("HTTP 503", summary1)
        self.assertIn("changelog", summary1.lower())
        self.assertEqual(1, len(self.nexus.versions["9001"]))
        self.assertEqual(3, len(self.nexus.changelogs["2760"]))

        # Run 2: retry uploads nothing, skips version creation, posts only the missing changelog.
        self.nexus.refuse.clear()
        self.nexus.requests.clear()
        self.nexus.s3_requests.clear()
        status2, stdout2, stderr2, summary2 = self.run_upload(plan_path)
        self.assertEqual(0, status2, stdout2 + stderr2 + summary2)
        self.assertEqual(1, len(self.nexus.versions["9001"]))
        self.assertEqual([], self.nexus.s3_requests)
        self.assertEqual(["/v3/mods/2760/changelogs"], [r.path for r in self.nexus.requests if r.method == "POST"])
        self.assertEqual(4, len(self.nexus.changelogs["2760"]))

        # Run 3: both version and changelog exist (on page 2) -> zero writes.
        self.nexus.requests.clear()
        self.nexus.s3_requests.clear()
        status3, stdout3, stderr3, summary3 = self.run_upload(plan_path)
        self.assertEqual(0, status3, stdout3 + stderr3 + summary3)
        self.assertEqual([], [r for r in self.nexus.requests if r.method != "GET"])
        self.assertEqual([], self.nexus.s3_requests)
        self.assertIn("already exist", summary3.lower())

    def test_version_creation_failure_does_not_blindly_retry_and_redacts_api_key(self) -> None:
        rel = self.github.hold_release("v1.6.0", draft=False)
        rel["body"] = "Notes"
        self.github.hold_asset(rel["id"], "ExampleMod.zip", b"payload")
        plan_path = self.write_plan(tag="v1.6.0")
        self.nexus.refuse[("POST", "/v3/mod-files/9001/versions$")] = (
            502,
            {"title": "Bad Gateway", "detail": f"echoed secret {API_KEY}"},
        )
        status, stdout, stderr, summary = self.run_upload(plan_path)
        self.assertEqual(1, status, stdout + stderr + summary)
        self.assertEqual(
            1,
            sum(r.method == "POST" and r.path == "/v3/mod-files/9001/versions" for r in self.nexus.requests),
            "non-idempotent version creation must not be retried blindly",
        )
        self.assertIn("HTTP 502", summary)
        self.assertNotIn(API_KEY, stdout)
        self.assertNotIn(API_KEY, stderr)
        self.assertNotIn(API_KEY, summary)
        self.assertEqual([rel], self.github.published)

    def test_version_creation_timeout_does_not_blindly_retry_and_leaves_github_release_intact(self) -> None:
        import nexus_release  # noqa: PLC0415

        rel = self.github.hold_release("v1.7.0", draft=False)
        rel["body"] = "Notes"
        self.github.hold_asset(rel["id"], "ExampleMod.zip", b"payload")
        plan_path = self.write_plan(tag="v1.7.0")
        real_open = nexus_release._open_without_auto_content_type
        version_calls = 0

        def flaky_open(req, *, timeout):
            nonlocal version_calls
            if req.get_method() == "POST" and req.full_url.endswith("/v3/mod-files/9001/versions"):
                version_calls += 1
                raise TimeoutError(f"timed out sending {API_KEY}")
            return real_open(req, timeout=timeout)

        with mock.patch.object(nexus_release, "_open_without_auto_content_type", side_effect=flaky_open):
            status, stdout, stderr, summary = self.run_upload(plan_path)
        self.assertEqual(1, status, stdout + stderr + summary)
        self.assertEqual(1, version_calls, "timeout on version creation must not blindly retry")
        self.assertIn("timed out", summary)
        self.assertNotIn(API_KEY, stdout + stderr + summary)
        self.assertEqual([rel], self.github.published)

    @unittest.skipUnless(SSH_KEYGEN, "a signed fixture tag needs ssh-keygen")
    def test_local_build_publication_hands_off_published_asset_and_posts_only_the_repository_notes(self) -> None:
        maintainer, allowed = self.key("maintainer")
        tag_name = "v1.8.0"
        kind = {
            "name": "stable",
            "tags": ["v*"],
            "notes": "NOTES.md",
            "local-build": {"files": ["ExampleMod.zip"], "archives": {"ExampleMod.zip": ["mod.txt"]}, "claims": ["loads"]},
        }
        nexus_cfg = {"mod-id": "2760", "targets": [{"release-kind": "stable", "file-id": "9001", "asset": "ExampleMod.zip"}]}
        self.commit({CONFIGURATION: combined_configuration({"allowed-signers": SIGNERS, "release-kinds": [kind]}, nexus_cfg), SIGNERS: allowed, "NOTES.md": "# Local Release\n\n- Works cleanly.\n\n## Release verification\n\nChecked by hand.\n"})
        self.publish_main()
        commit_sha = self.repository_head()
        self.github.protected_branch = commit_sha
        self.github.contents[commit_sha, "NOTES.md"] = b"# Local Release\n\n- Works cleanly.\n\n## Release verification\n\nChecked by hand.\n"
        self.tag(tag_name, key=maintainer)
        tag_object = git(self.repository, "rev-parse", f"refs/tags/{tag_name}")
        self.github.hold_tag(tag_name, commit_sha, tag_object=tag_object)
        self.github.hold_verdict(commit_sha, run_id=101)
        self.github.check_runs[commit_sha][0].update(
            head_sha=commit_sha, details_url=f"https://github.com/{CONSUMER}/actions/runs/11/job/22"
        )
        self.github.immutable_releases = True
        draft = self.github.hold_release(tag_name, draft=True)

        import zipfile  # noqa: PLC0415

        zip_path = self.directory / "ExampleMod.zip"
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr("mod.txt", b"mod-content")
        player = zip_path.read_bytes()
        player_digest = hashlib.sha256(player).hexdigest()
        evidence = {
            "_type": "https://in-toto.io/Statement/v1",
            "predicateType": "https://in-toto.io/attestation/scai/v0.3",
            "subject": [{"name": "ExampleMod.zip", "digest": {"sha256": player_digest}}],
            "predicate": {"attributes": [{"attribute": "loads", "conditions": {"result": "pass", "game": "1.0", "loader": "2.0", "dependencies": {}}}]},
        }

        def sign_doc(name: str, doc: dict, namespace: str) -> tuple[bytes, bytes]:
            file_path = self.directory / name
            raw = json.dumps(doc).encode("utf-8")
            file_path.write_bytes(raw)
            subprocess.run([SSH_KEYGEN, "-Y", "sign", "-f", str(maintainer), "-n", namespace, str(file_path)], check=True, capture_output=True)
            return raw, file_path.with_suffix(".json.sig").read_bytes()

        stmt, stmt_sig = sign_doc("compatibility.intoto.json", evidence, "shared-workflows/compatibility")
        rec = {
            "repository": CONSUMER,
            "kind": "stable",
            "tag-object": tag_object,
            "commit": commit_sha,
            "redistribution": True,
            "player-files": {"ExampleMod.zip": player_digest},
            "evidence": {
                "compatibility.intoto.json": hashlib.sha256(stmt).hexdigest(),
                "compatibility.intoto.json.sig": hashlib.sha256(stmt_sig).hexdigest(),
            },
        }
        rec_bytes, rec_sig = sign_doc("release-record.json", rec, "shared-workflows/release-record")
        for asset_name, payload in (
            ("ExampleMod.zip", player),
            ("compatibility.intoto.json", stmt),
            ("compatibility.intoto.json.sig", stmt_sig),
            ("release-record.json", rec_bytes),
            ("release-record.json.sig", rec_sig),
        ):
            self.github.hold_asset(draft["id"], asset_name, payload)

        planned = self.run_program(
            "plan", "--ref", "refs/heads/main", "--event-name", "workflow_dispatch", "--dispatch-tag", tag_name,
            "--repository", CONSUMER, "--api-url", self.github.url,
        )
        self.assertEqual(0, planned.status, planned.stdout + planned.stderr + planned.summary)
        plan_path = self.directory / "handoff-plan.json"
        plan_path.write_text(planned.outputs["plan"], encoding="utf-8")

        stage_out = self.directory / "stage-out"
        staged = self.run_program(
            "stage", "--root", str(self.repository), "--plan", str(plan_path),
            "--files", str(self.directory / "staged-files"), "--github-output", str(stage_out),
            "--repository", CONSUMER, "--api-url", self.github.url,
        )
        self.assertEqual(0, staged.status, staged.stdout + staged.stderr + staged.summary)
        receipt_path = self.directory / "handoff-receipt.json"
        receipt_path.write_text(stage_out.read_text(encoding="utf-8").removeprefix("receipt=").strip(), encoding="utf-8")

        with mock.patch.dict(os.environ, {"RELEASE_ADMIN_TOKEN": "fixture-admin"}):
            published = self.run_program(
                "publish", "--root", str(self.repository), "--plan", str(plan_path),
                "--files", str(self.directory / "unused"), "--receipt", str(receipt_path),
                "--repository", CONSUMER, "--api-url", self.github.url,
            )
        self.assertEqual(0, published.status, published.stdout + published.stderr + published.summary)
        self.assertFalse(draft["draft"])
        self.assertIn("<!-- shared-workflows.github-release.v1:", draft["body"])
        self.assertEqual(2, draft["body"].count("## Release verification"))
        published_body = draft["body"]

        status, stdout, stderr, summary = self.run_upload(plan_path)
        self.assertEqual(0, status, stdout + stderr + summary)
        self.assertEqual(published_body, draft["body"])
        self.assertEqual(player, self.nexus.s3_objects["upload-1"])
        self.assertEqual("1.8.0", self.nexus.versions["9001"][0]["version"])
        posted_changelog = self.nexus.changelogs["2760"][0]["entries"][0]
        self.assertEqual("Works cleanly.\nRelease verification: Checked by hand.", posted_changelog)

    def test_oversized_release_notes_fail_before_uploading(self) -> None:
        rel = self.github.hold_release("v1.9.0", draft=False)
        rel["body"] = f"## {'x' * 60}\n\n" + "- a\n" * 1500
        self.github.hold_asset(rel["id"], "ExampleMod.zip", b"payload")
        status, stdout, stderr, summary = self.run_upload(self.write_plan(tag="v1.9.0"))
        self.assertEqual(1, status, stdout + stderr + summary)
        self.assertIn("65535", summary)
        self.assertFalse(any(r.method == "POST" for r in self.nexus.requests))
        self.assertEqual([], self.nexus.s3_requests)

        # The limit counts the converted text, so longer notes pass when their text fits.
        rel["body"] = "<!-- " + "x" * 65536 + " -->\n\n- a\n"
        status, stdout, stderr, summary = self.run_upload(self.write_plan(tag="v1.9.0"))
        self.assertEqual(0, status, stdout + stderr + summary)
        self.assertEqual([{"version": "1.9.0", "entries": ["a"]}], self.nexus.changelogs["2760"])

    def test_malformed_changelog_meta_fails_without_writing_and_null_entries_still_posts(self) -> None:
        rel = self.github.hold_release("v1.9.1", draft=False)
        rel["body"] = "Release notes."
        self.github.hold_asset(rel["id"], "ExampleMod.zip", b"payload")
        plan_path = self.write_plan(tag="v1.9.1")
        self.nexus.versions["9001"] = [{"id": "1", "version": "1.9.1"}]
        self.nexus.changelog_meta_override = {"page": 1}
        status, stdout, stderr, summary = self.run_upload(plan_path)
        self.assertEqual(1, status, stdout + stderr + summary)
        self.assertIn("pagination metadata", summary)
        self.assertFalse(any(r.method == "POST" for r in self.nexus.requests))

        # Null or empty entries must not falsely suppress posting the changelog.
        self.nexus.changelog_meta_override = None
        self.nexus.requests.clear()
        self.nexus.changelogs["2760"] = [{"version": "1.9.1", "entries": None}]
        status2, stdout2, stderr2, summary2 = self.run_upload(plan_path)
        self.assertEqual(0, status2, stdout2 + stderr2 + summary2)
        self.assertEqual(["/v3/mods/2760/changelogs"], [r.path for r in self.nexus.requests if r.method == "POST"])

    def test_upload_poll_unexpected_state_and_timeout_fail_before_version_creation(self) -> None:
        import nexus_release  # noqa: PLC0415

        rel = self.github.hold_release("v1.9.2", draft=False)
        rel["body"] = "Notes"
        self.github.hold_asset(rel["id"], "ExampleMod.zip", b"payload")
        plan_path = self.write_plan(tag="v1.9.2")

        self.nexus.poll_state_override = "failed"
        status, stdout, stderr, summary = self.run_upload(plan_path)
        self.assertEqual(1, status, stdout + stderr + summary)
        self.assertIn("unexpected upload state `failed`", summary)
        self.assertFalse(any(r.path.endswith("/versions") and r.method == "POST" for r in self.nexus.requests))

        self.nexus.requests.clear()
        self.nexus.poll_state_override = "created"
        with mock.patch.object(nexus_release, "POLL_MAX_ATTEMPTS", 2):
            status2, stdout2, stderr2, summary2 = self.run_upload(plan_path)
        self.assertEqual(1, status2, stdout2 + stderr2 + summary2)
        self.assertIn("timed out waiting for upload", summary2)
        self.assertFalse(any(r.path.endswith("/versions") and r.method == "POST" for r in self.nexus.requests))

    def test_presigned_url_validation_rejects_unsafe_urls_and_allows_https(self) -> None:
        import nexus_release  # noqa: PLC0415

        self.assertEqual(
            "https://s3.example.invalid/bucket/obj?sig=1",
            nexus_release.validate_presigned_url("https://s3.example.invalid/bucket/obj?sig=1", "https://api.nexusmods.com/v3"),
        )
        self.assertEqual(
            "http://127.0.0.1:9999/s3/1",
            nexus_release.validate_presigned_url("http://127.0.0.1:9999/s3/1", "http://127.0.0.1:9999/v3"),
        )
        for url, api in (
            ("http://s3.example.invalid/bucket/obj", "https://api.nexusmods.com/v3"),
            ("http://127.0.0.1:9999/s3/1", "https://api.nexusmods.com/v3"),
            ("https://user:pass@s3.example.invalid/bucket/obj", "https://api.nexusmods.com/v3"),
            ("https:///missing-host", "https://api.nexusmods.com/v3"),
            ("file:///etc/passwd", "https://api.nexusmods.com/v3"),
        ):
            with self.subTest(url=url, api=api), self.assertRaises(nexus_release.NexusReleaseError):
                nexus_release.validate_presigned_url(url, api)

    def test_workflow_invocations_of_nexus_release_parse_with_its_cli(self) -> None:
        import nexus_release  # noqa: PLC0415

        invocations = script_invocations(WORKFLOW, "nexus_release.py")
        self.assertEqual(1, len(invocations))
        for arguments in invocations:
            parsed = nexus_release.parser().parse_args(arguments)
            self.assertEqual("upload", parsed.command)


if __name__ == "__main__":
    unittest.main()
