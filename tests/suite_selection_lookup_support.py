"""A local stand-in for the GitHub API with recorded answers, and the fixture of the lookup command."""

from __future__ import annotations

import http.server
import io
import json
import os
import re
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from unittest import mock

from tests.stand_in_server import StandInServer
from tests.suite_selection_reuse_support import FixtureRepository, reuse, suite_selection

FULL_ID = re.compile(r"[0-9a-f]{40}")
NOT_FOUND = (404, b'{"message": "Not Found"}', {})


class RecordedApi:
    """A local HTTP server that answers the recorded responses by path and records every request. Like GitHub, it
    answers the Git database read of a commit only for a full commit id."""

    def __init__(self) -> None:
        self.responses: dict[str, tuple[int, bytes, dict[str, str]]] = {}
        self.later: dict[str, list[tuple[int, bytes, dict[str, str]]]] = {}  # the answers after the first, by path
        self.requests: list[tuple[str, str | None]] = []
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                api.requests.append((self.path, self.headers.get("Authorization")))
                status, body, headers = api.responses.get(self.path, NOT_FOUND)
                if api.later.get(self.path):
                    api.responses[self.path] = api.later[self.path].pop(0)
                commit = self.path.removeprefix("/repos/owner/repository/git/commits/")
                if commit != self.path and not FULL_ID.fullmatch(commit):
                    status, body, headers = NOT_FOUND
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value.replace("{url}", api.url))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *arguments) -> None:
                pass

        self.server = StandInServer(Handler)
        self.url = self.server.url

    def close(self) -> None:
        self.server.close()

    def json(self, path: str, document, request_id: str = "") -> None:
        headers = {"Content-Type": "application/json"}
        if request_id:
            headers["X-GitHub-Request-Id"] = request_id
        self.responses["/repos/owner/repository/" + path] = (200, json.dumps(document).encode(), headers)

    def first_answer(self, path: str, document) -> None:
        """Answer ``path`` once with ``document``, or with a server error for None, before its recorded answer."""
        full = "/repos/owner/repository/" + path
        self.later.setdefault(full, []).insert(0, self.responses[full])
        self.responses[full] = (502, b"", {}) if document is None else (200, json.dumps(document).encode(), {})

    def log(self, job: int, text: str) -> None:
        # The job-log endpoint redirects to a storage URL, which must be read without the token.
        self.responses[f"/repos/owner/repository/actions/jobs/{job}/logs"] = (302, b"", {"Location": "{url}/storage/" + str(job)})
        self.responses[f"/storage/{job}"] = (200, text.encode(), {"Content-Type": "text/plain"})

    def artifact(self, run: int, artifact_id: int, name: str, files: dict[str, bytes] | bytes, *, expired: bool = False) -> None:
        """Serve a workflow run artifact list and redirected zip archive (read without token)."""
        self.json(f"actions/runs/{run}/artifacts?name={name}", {
            "total_count": 1,
            "artifacts": [{"id": artifact_id, "name": name, "expired": expired}],
        })
        if isinstance(files, bytes):
            archive = files
        else:
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as zf:
                for member, content in files.items():
                    zf.writestr(member, content)
            archive = buffer.getvalue()
        self.responses[f"/repos/owner/repository/actions/artifacts/{artifact_id}/zip"] = (
            302, b"", {"Location": "{url}/artifact-storage/" + str(artifact_id)}
        )
        self.responses[f"/artifact-storage/{artifact_id}"] = (200, archive, {"Content-Type": "application/zip"})


class LookupFixture(FixtureRepository):
    """A fixture repository with the recorded answers of GitHub, the runs on its default branch and the lookup command."""

    OWN_RUN = 5900

    def setUp(self) -> None:
        super().setUp()
        self.api = RecordedApi()
        self.addCleanup(self.api.close)

    def branch_runs(self, *runs: dict, page: int = 1, total: int | None = None) -> None:
        """Serve one page of the workflow's runs on the default branch, and the jobs of each."""
        for run in runs:
            if "jobs" in run:
                self.api.json(f"actions/runs/{run['id']}/jobs?per_page=100&page=1", {"total_count": len(run["jobs"]), "jobs": run["jobs"]})
        self.api.json(f"actions/workflows/validate.yml/runs?branch=main&per_page=30&page={page}",
                      {"total_count": len(runs) if total is None else total, "workflow_runs": list(runs)})

    def branch_run(self, run: int, commit: str, verdict: str | None = "success", **fields) -> dict:
        """A run on the default branch with its jobs; ``verdict`` is the conclusion of its verdict job, None without one."""
        jobs = [{"id": 1, "name": "ci / plan", "status": "completed", "conclusion": "success"}]
        if verdict is not None:
            jobs.append({"id": 2, "name": "ci / verdict", "status": "completed", "conclusion": verdict})
        return {"id": run, "jobs": jobs, "event": "push", "head_sha": commit, "status": "completed", "display_title": "a landing",
                "conclusion": "success" if verdict == "success" else "failure"} | fields

    def lookup(self, sha: str, before: str, attempt: int = 1, *extra: str, own_run: int = OWN_RUN) -> tuple[dict, str]:
        output = self.root.parent / "lookup.json"
        printed = io.StringIO()
        with self.github(), redirect_stdout(printed):
            code = suite_selection.main(["lookup", "--root", str(self.root), "--sha", sha, "--before", before,
                                         "--workflow", "owner/repository/.github/workflows/validate.yml@refs/heads/main",
                                         "--branch", "main", "--run-id", str(own_run), "--run-attempt", str(attempt), "--output", str(output), *extra])
        self.assertEqual(code, 0)
        return json.loads(output.read_text(encoding="utf-8")), printed.getvalue()

    @contextmanager
    def github(self) -> Iterator[None]:
        """The environment of a job that asks the stand-in, without the waiting time between two attempts."""
        environment = {"GITHUB_API_URL": self.api.url, "GITHUB_REPOSITORY": "owner/repository", "GITHUB_TOKEN": "token-for-the-test"}
        with mock.patch.dict(os.environ, environment), mock.patch.object(reuse.time, "sleep"):
            yield
