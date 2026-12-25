"""Tests of the plan's notice that the base of a pull request is red, on recorded answers of the GitHub API."""

from __future__ import annotations

import http.server
import json
import os
import unittest
from unittest import mock

from tests.pipeline_fixtures import CONFIGURATION, Outcome, PipelineFixture
from tests.stand_in_server import StandInServer

NOTICE = "::notice title=red-default-branch::"
OTHER_COMMIT = "f" * 40
CUT_OFF = object()  # an answer whose connection closes inside its body


def job(name: str, conclusion: str | None = "success") -> dict:
    return {"id": 1, "name": name, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion}


RED_JOBS = [job("ci / plan"), job("ci / custom", "failure"), job("ci / suite-selection-jobs / shard 2", "cancelled"),
            job("ci / node-test", "skipped"), job("ci / verdict", "failure")]
GREEN_JOBS = [job("ci / plan"), job("ci / verdict")]


class RedBaseTests(PipelineFixture):
    def setUp(self) -> None:
        super().setUp()
        self.answers: dict[str, object] = {}
        self.requests: list[str] = []
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                test.requests.append(self.path)
                answer = test.answers.get(self.path)
                body = answer if isinstance(answer, bytes) else b'{"total' if answer is CUT_OFF else json.dumps(answer).encode()
                self.send_response(502 if answer is None else 200)
                self.send_header("Content-Length", str(500 if answer is CUT_OFF else len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *arguments) -> None:
                pass

        server = StandInServer(Handler)
        self.addCleanup(server.close)
        environment = {"GITHUB_API_URL": server.url, "GITHUB_REPOSITORY": "owner/repository", "GITHUB_TOKEN": "token-for-the-test"}
        for patch in (mock.patch.dict(os.environ, environment), mock.patch("time.sleep")):
            patch.start()
            self.addCleanup(patch.stop)
        self.base = self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-build:\n"})
        self.head = self.commit({"a.txt": "a"})
        self.runs_path = f"/repos/owner/repository/actions/workflows/ci.yml/runs?branch=main&head_sha={self.base}&per_page=30"

    def serve(self, *runs: tuple[dict, list[dict]]) -> None:
        """Serve the runs of the base, each with its jobs."""
        self.answers = {self.runs_path: {"total_count": len(runs), "workflow_runs": [run for run, _ in runs]}}
        for run, jobs in runs:
            self.answers[f"/repos/owner/repository/actions/runs/{run['id']}/jobs?per_page=100&page=1"] = {"total_count": len(jobs), "jobs": jobs}

    def run_of(self, number: int, conclusion: str | None, **fields) -> dict:
        return {"id": number, "event": "push", "head_sha": self.base, "display_title": "a landing", "conclusion": conclusion,
                "status": "completed" if conclusion else "in_progress", "html_url": f"https://github.example/runs/{number}"} | fields

    def plan_event(self, event: str = "pull_request") -> Outcome:
        self.requests.clear()
        return self.plan("--base", self.base, "--head", self.head, "--compare", "merge-base", "--event", event, "--pull-request", "7",
                         "--default-branch", "main", "--workflow-ref", "owner/repository/.github/workflows/ci.yml@refs/pull/7/merge")

    def test_a_red_base_gives_a_notice_and_a_summary_line_and_leaves_the_plan_as_it_is(self) -> None:
        self.serve((self.run_of(20, "success"), GREEN_JOBS))
        green = self.plan_event()
        self.assertEqual(0, green.status, green.stderr)
        self.assertNotIn(NOTICE, green.stdout)

        self.serve((self.run_of(20, "failure"), RED_JOBS))
        red = self.plan_event()

        self.assertEqual(0, red.status, red.stderr)
        self.assertEqual(green.plan, red.plan)
        notices = [line for line in red.stdout.splitlines() if line.startswith(NOTICE)]
        self.assertEqual(1, len(notices))
        added = red.summary.removeprefix(green.summary)
        self.assertNotEqual(red.summary, added)
        for text in (notices[0], added):
            for named in (self.base, "https://github.example/runs/20", "ci / custom", "ci / suite-selection-jobs / shard 2"):
                self.assertIn(named, text)
            for unnamed in ("ci / plan", "ci / node-test", "ci / verdict"):
                self.assertNotIn(unnamed, text)
        self.assertEqual(2, len(self.requests))

    def test_the_newest_run_of_the_base_with_a_verdict_decides(self) -> None:
        dispatch = {"event": "repository_dispatch"}
        named = dispatch | {"display_title": f"dependabot-merged {self.base}"}
        no_verdict = [job("ci / plan", "failure"), job("ci / verdict", "skipped")]
        red, green = (self.run_of(20, "failure"), RED_JOBS), (self.run_of(20, "success"), GREEN_JOBS)
        table = {
            "a run that has not finished": (False, [(self.run_of(20, None), [job("ci / custom", "failure"), job("ci / verdict", None)])]),
            "a newer green run": (False, [red, (self.run_of(21, "success"), GREEN_JOBS)]),
            "a newer red run": (True, [green, (self.run_of(21, "failure"), RED_JOBS)]),
            "a newer run that has not finished": (True, [red, (self.run_of(21, None), [])]),
            "a newer run without a verdict": (True, [red, (self.run_of(21, "failure"), no_verdict)]),
            "a red verdict in a run that ended otherwise": (True, [(self.run_of(20, "timed_out"), RED_JOBS)]),
            "a green verdict in a failed run": (False, [(self.run_of(20, "failure"), GREEN_JOBS)]),
            "a cancelled run": (False, [(self.run_of(20, "cancelled"), RED_JOBS)]),
            "a dispatch run that names the base": (True, [(self.run_of(20, "failure", **named), RED_JOBS)]),
            "a dispatch run that names another commit": (False, [
                (self.run_of(20, "failure", **dispatch, display_title=f"dependabot-merged {OTHER_COMMIT}"), RED_JOBS)]),
            "a dispatch run without a commit": (False, [(self.run_of(20, "failure", **dispatch, display_title="dependabot-merged"), RED_JOBS)]),
            "a run of another event": (False, [(self.run_of(20, "failure", event="schedule"), RED_JOBS)]),
            "no run": (False, []),
        }
        for name, (reported, runs) in table.items():
            with self.subTest(name):
                self.serve(*runs)
                outcome = self.plan_event()
                self.assertEqual(0, outcome.status, outcome.stderr)
                self.assertEqual(reported, NOTICE in outcome.stdout)

    def test_a_failed_answer_gives_no_notice_and_a_plan(self) -> None:
        run = self.run_of(20, "failure")
        table: dict[str, dict[str, object]] = {
            "no list of runs": {},
            "no JSON": {self.runs_path: b"<html>"},
            "a list of runs that is cut off": {self.runs_path: CUT_OFF},
            "another document": {self.runs_path: []},
            "no list of jobs": {self.runs_path: {"total_count": 1, "workflow_runs": [run]}},
        }
        for name, answers in table.items():
            with self.subTest(name):
                self.answers = answers
                outcome = self.plan_event()
                self.assertEqual(0, outcome.status, outcome.stderr)
                self.assertIn("fixture-build", outcome.plan["parts"])
                self.assertNotIn(NOTICE, outcome.stdout)

    def test_only_a_pull_request_asks_for_the_runs_of_its_base(self) -> None:
        self.serve((self.run_of(20, "failure"), RED_JOBS))
        outcome = self.plan_event("push")
        self.assertEqual(0, outcome.status, outcome.stderr)
        self.assertNotIn(NOTICE, outcome.stdout)
        self.assertEqual([], self.requests)


if __name__ == "__main__":
    unittest.main()
