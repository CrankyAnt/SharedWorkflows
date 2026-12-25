"""The push lookup and shared CI digest lookup of select, on fixture repositories with recorded API responses."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tests.suite_selection_fixtures import git
from tests.suite_selection_lookup_support import CUT_OFF, LookupFixture
from tests.suite_selection_reuse_support import (
    FixtureRepository,
    landing_lookup,
    record_document,
    suite_selection,
)


class SharedLookupFixture(FixtureRepository):
    """A fixture repository with a default-branch record for the shared lookup, and the commands that run it and select over it."""

    DIGESTS = {"language:python": "3" * 64, "platform:linux": "a" * 64, "platform:windows": "1" * 64, "tool:gitleaks": "2" * 64}
    MOVED = {"language:python": "3" * 64, "platform:linux": "b" * 64, "platform:windows": "9" * 64, "tool:gitleaks": "2" * 64}
    RUN = 5100
    ALL = ["both", "main-only", "per-entry", "pr-only", "windows"]

    def setUp(self) -> None:
        super().setUp()
        self.record = self.root.parent / "record.json"
        self.default_record = self.root.parent / "default-record.json"

    def write_default_record(self, *, run_id: int = RUN, commit: str | None = None, digests: dict[str, str] | None = DIGESTS,
                             passed: dict[str, int] | None = None, raw_text: str | None = None) -> Path:
        if raw_text is not None:
            self.default_record.write_text(raw_text, encoding="utf-8")
            return self.default_record
        tip = commit or self.base
        tree = git(self.root, "rev-parse", f"{tip}^{{tree}}")
        self.default_record.write_text(json.dumps(record_document(run_id, tip, tree, digests, passed)), encoding="utf-8")
        return self.default_record

    def write_pull_request_record(self, units: dict) -> None:
        """A pull request's record in which every unit passed in run 9101."""
        self.record.write_text(json.dumps(record_document(9101, self.base, self.base, passed={key: 9101 for key in units})), encoding="utf-8")

    def shared_lookup(self, digests: dict[str, str] | None = None, default_record: Path | None = None) -> Path:
        self.printed = io.StringIO()
        output = self.root.parent / "shared.json"
        rendered = json.dumps(self.DIGESTS if digests is None else digests, sort_keys=True, separators=(",", ":"))
        record_path = self.default_record if default_record is None else default_record
        with redirect_stdout(self.printed):
            code = suite_selection.main(["shared-lookup", "--root", str(self.root), "--digests", rendered,
                                         "--default-record", str(record_path), "--output", str(output)])
        self.assertEqual(code, 0)
        return output

    def looked_up(self, digests: dict[str, str] | None = None, default_record: Path | None = None) -> dict:
        return json.loads(self.shared_lookup(digests, default_record).read_text(encoding="utf-8"))

    def runs(self, outputs: dict[str, str]) -> list[str]:
        return sorted(name for name, result in json.loads(outputs["suites"]).items() if result == "run")

    def every_suite_runs(self, base: str) -> str:
        head = self.commit("head", {"README.md": "a change no suite reads\n"})
        outputs, printed, _ = self.select("--base", base, "--head", head, "--compare", "merge-base",
                                          "--shared-lookup", str(self.root.parent / "shared.json"))
        self.assertEqual(self.runs(outputs), self.ALL)
        return printed


class PushLookupTests(LookupFixture):
    """The push lookup with structured PR tested-state artifacts, without log scraping."""

    NUMBER = 7
    RUN = 4100
    ARTIFACT = 4300
    DIGESTS = {"language:python": "e" * 64, "platform:linux": "c" * 64, "platform:windows": "d" * 64}

    def setUp(self) -> None:
        super().setUp()
        # The pull request branches from the base and changes src/feature.py; GitHub tests its merge into the base.
        git(self.root, "checkout", "-q", "-b", "topic")
        self.pr_head = self.commit("feature", {"src/feature.py": "feature v2\n"})
        git(self.root, "checkout", "-q", "main")
        git(self.root, "merge", "-q", "--no-ff", "-m", f"Merge {self.pr_head} into {self.base}", "topic")
        self.merge = git(self.root, "rev-parse", "HEAD")
        git(self.root, "reset", "-q", "--hard", self.base)

    def record(self, *, artifact: bool = True, expired: bool = False, state_override: dict | None = None,
               raw_zip: bytes | None = None, parents: list[str] | None = None, pulls: list | None = None,
               digests: dict[str, str] | None = DIGESTS, runs: list | None = None) -> None:
        self.api.json(f"commits/{self.pushed}/pulls", pulls if pulls is not None else
                      [{"number": self.NUMBER, "state": "closed", "merge_commit_sha": self.pushed, "head": {"sha": self.pr_head, "ref": "topic"}}])
        workflow_runs = runs if runs is not None else [
            {"id": self.RUN, "head_sha": self.pr_head, "event": "pull_request", "conclusion": "success"}
        ]
        self.api.json(f"actions/workflows/validate.yml/runs?head_sha={self.pr_head}&event=pull_request&status=success&per_page=20",
                      {"total_count": len(workflow_runs), "workflow_runs": workflow_runs})
        tree = git(self.root, "rev-parse", f"{self.merge}^{{tree}}")
        if artifact:
            state = {
                "version": 1,
                "pull_request": self.NUMBER,
                "run_id": self.RUN,
                "run_attempt": 1,
                "head": self.pr_head,
                "tested_base": self.base,
                "tested_merge": self.merge,
                "tree": tree,
                "digests": digests,
            }
            if state_override:
                state.update(state_override)
            payload = raw_zip if raw_zip is not None else {"tested-state.json": json.dumps(state).encode("utf-8")}
            self.api.artifact(self.RUN, self.ARTIFACT, "tested-state", payload, expired=expired)
        else:
            self.api.json(f"actions/runs/{self.RUN}/artifacts?name=tested-state", {"total_count": 0, "artifacts": []})
        self.api.json(f"git/commits/{self.merge}", {"sha": self.merge, "tree": {"sha": tree},
                                                    "parents": [{"sha": sha} for sha in (parents or [self.base, self.pr_head])]})
        self.branch_runs(self.own_run(), self.branch_run(5100, self.base))

    def own_run(self) -> dict:
        return {"id": self.OWN_RUN, "event": "push", "head_sha": self.pushed, "status": "in_progress", "conclusion": None,
                "display_title": "the landing"}

    def squash_onto(self, base: str) -> str:
        git(self.root, "reset", "-q", "--hard", base)
        return self.commit("feat: the feature (#7)", {"src/feature.py": "feature v2\n"})

    def test_write_tested_state_records_the_merge_commit_tree_and_digests(self) -> None:
        git(self.root, "checkout", "-q", self.merge)
        output = self.root.parent / "tested-state.json"
        rendered = json.dumps(self.DIGESTS, sort_keys=True, separators=(",", ":"))
        with redirect_stdout(io.StringIO()):
            code = suite_selection.main([
                "tested-state", "--root", str(self.root), "--pull-request", str(self.NUMBER),
                "--run-id", str(self.RUN), "--run-attempt", "1", "--digests", rendered, "--output", str(output),
            ])
        self.assertEqual(0, code)
        state = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual({
            "version": 1,
            "pull_request": self.NUMBER,
            "run_id": self.RUN,
            "run_attempt": 1,
            "head": self.pr_head,
            "tested_base": self.base,
            "tested_merge": self.merge,
            "tree": git(self.root, "rev-parse", f"{self.merge}^{{tree}}"),
            "digests": self.DIGESTS,
        }, state)

    def test_the_lookup_reads_the_structured_tested_state_artifact_without_reading_logs_and_verifies_the_merge(self) -> None:
        self.pushed = self.squash_onto(self.base)
        self.record()
        found, _ = self.lookup(self.pushed, self.base)
        self.assertEqual(found["case"], "identical", found)
        self.assertEqual((found["pull_request"], found["tested_merge"], found["tested_base"], found["tested_run"], found["tested_digests"]),
                         (self.NUMBER, self.merge, self.base, self.RUN, self.DIGESTS))
        self.assertEqual({}, found["fallbacks"])
        paths = [path for path, _ in self.api.requests]
        self.assertEqual(paths, [
            f"/repos/owner/repository/commits/{self.pushed}/pulls",
            f"/repos/owner/repository/actions/workflows/validate.yml/runs?head_sha={self.pr_head}&event=pull_request&status=success&per_page=20",
            f"/repos/owner/repository/actions/runs/{self.RUN}/artifacts?name=tested-state",
            f"/repos/owner/repository/actions/artifacts/{self.ARTIFACT}/zip",
            f"/artifact-storage/{self.ARTIFACT}",
            f"/repos/owner/repository/git/commits/{self.merge}",
            "/repos/owner/repository/actions/workflows/validate.yml/runs?branch=main&per_page=30&page=1",
            "/repos/owner/repository/actions/runs/5100/jobs?per_page=100&page=1",
        ])
        self.assertFalse(any("/logs" in path for path in paths), "push lookup reads no job logs")
        tokens = dict(self.api.requests)
        self.assertEqual(tokens[f"/repos/owner/repository/commits/{self.pushed}/pulls"], "Bearer token-for-the-test")
        self.assertIsNone(tokens[f"/artifact-storage/{self.ARTIFACT}"], "the redirected artifact archive is read without the token")

    def test_the_lookup_skips_an_edited_run_without_tested_state_and_takes_the_previous_code_run(self) -> None:
        self.pushed = self.squash_onto(self.base)
        self.record(runs=[
            {"id": self.RUN + 1, "head_sha": self.pr_head, "event": "pull_request", "conclusion": "success"},
            {"id": self.RUN, "head_sha": self.pr_head, "event": "pull_request", "conclusion": "success"},
        ])
        self.api.json(f"actions/runs/{self.RUN + 1}/artifacts?name=tested-state", {"total_count": 0, "artifacts": []})
        found, _ = self.lookup(self.pushed, self.base)
        self.assertEqual((found["case"], found["tested_run"]), ("identical", self.RUN))

    def test_the_newest_artifact_of_a_run_counts_when_an_earlier_attempt_left_one_that_is_listed_first(self) -> None:
        self.pushed = self.squash_onto(self.base)
        newest = {**self.DIGESTS, "platform:linux": "f" * 64}
        self.record()
        self.ARTIFACT += 1
        self.record(digests=newest)
        self.api.json(f"actions/runs/{self.RUN}/artifacts?name=tested-state", {"total_count": 2, "artifacts": [
            {"id": artifact, "name": "tested-state", "expired": False} for artifact in (self.ARTIFACT - 1, self.ARTIFACT)]})
        found, _ = self.lookup(self.pushed, self.base)
        self.assertEqual(newest, found["tested_digests"])

    def test_the_recorded_git_database_answers_only_a_full_commit_id(self) -> None:
        self.api.json(f"git/commits/{self.merge[:7]}", {"sha": self.merge})
        self.api.json(f"git/commits/{self.merge}", {"sha": self.merge})
        api = landing_lookup.Api(self.api.url, "owner/repository", None)
        self.assertEqual(api.json(f"git/commits/{self.merge}"), {"sha": self.merge})
        with self.assertRaisesRegex(landing_lookup.ApiError, "answered 404"):
            api.json(f"git/commits/{self.merge[:7]}")

    def test_a_missing_expired_or_unreadable_pr_record_falls_back_with_a_counted_notice(self) -> None:
        self.pushed = self.squash_onto(self.base)
        for label, kwargs, expected_fallback in (
                ("missing artifact", {"artifact": False}, "missing-pr-record"),
                ("expired artifact", {"artifact": True, "expired": True}, "missing-pr-record"),
                ("corrupt zip", {"artifact": True, "raw_zip": b"not a zip"}, "unreadable-pr-record"),
                ("wrong pull request", {"artifact": True, "state_override": {"pull_request": self.NUMBER + 1}}, "unreadable-pr-record"),
                ("unverified parents", {"artifact": True, "parents": [self.base, self.base]}, "unreadable-pr-record")):
            with self.subTest(case=label):
                self.api.responses.clear()
                self.api.requests.clear()
                self.record(**kwargs)
                found, printed = self.lookup(self.pushed, self.base)
                self.assertEqual("pull-request", found["case"], found)
                self.assertEqual([expected_fallback], list(found["fallbacks"]), found)
                self.assertIn(f"::notice title=ci-fallback::{expected_fallback}:", printed)
                lookup = self.root.parent / "lookup.json"
                lookup.write_text(json.dumps(found), encoding="utf-8")
                unit_decisions = self.root.parent / "unit-decisions.json"
                self.select("--lookup", str(lookup), "--unit-decisions", str(unit_decisions))
                decisions_doc = json.loads(unit_decisions.read_text(encoding="utf-8"))
                self.assertEqual({expected_fallback: 1}, decisions_doc["fallbacks"])
                self.assertTrue(decisions_doc["shards"])
                self.assertTrue(all(set(item) == {"shard", "estimate", "entries"} for item in decisions_doc["shards"]))

    def test_an_artifact_that_is_cut_off_after_its_redirect_counts_as_a_failed_lookup(self) -> None:
        self.pushed = self.squash_onto(self.base)
        self.record()
        self.api.responses[f"/artifact-storage/{self.ARTIFACT}"] = CUT_OFF
        found, _ = self.lookup(self.pushed, self.base)
        self.assertEqual(("pull-request", ["push-lookup-api-error"]), (found["case"], list(found["fallbacks"])), found)

    def test_a_push_without_a_pull_request_selects_over_every_change_since_the_last_passed_commit(self) -> None:
        self.pushed = self.commit("direct push", {"src/moved.py": "moved v3\n"})
        self.record(pulls=[])
        found, _ = self.lookup(self.pushed, self.base)
        self.assertEqual((found["case"], found["pull_request"], list(found["fallbacks"]), found["last_passed"]),
                         ("own", None, ["no-pull-request"], {"commit": self.base, "run": 5100}), found)
        lookup = self.root.parent / "lookup.json"
        lookup.write_text(json.dumps(found), encoding="utf-8")
        outputs, _, _ = self.select("--lookup", str(lookup))
        self.assertEqual(json.loads(outputs["suites"]), {"pr-only": "skip", "both": "run", "main-only": "run", "per-entry": "skip", "windows": "skip"})

    def test_a_dependabot_merged_run_starts_its_lookup_from_the_payload_commit(self) -> None:
        self.pushed = self.squash_onto(self.base)
        later = self.commit("a later commit on the default branch", {"README.md": "later\n"})
        self.record()
        found, _ = self.lookup(self.pushed, "")
        self.assertEqual((found["case"], found["head"], found["landing_base"]), ("identical", self.pushed, self.base))
        self.assertEqual(self.api.requests[0][0], f"/repos/owner/repository/commits/{self.pushed}/pulls")
        self.assertNotIn(later, " ".join(path for path, _ in self.api.requests))

    def test_a_re_run_of_a_push_reads_no_pull_request_and_selects_over_every_change_since_the_last_passed_commit(self) -> None:
        self.pushed = self.squash_onto(self.base)
        self.record()
        found, _ = self.lookup(self.pushed, self.base, attempt=2)
        self.assertEqual((found["case"], found["landing_base"], found["last_passed"], found["fallbacks"]),
                         ("own", self.base, {"commit": self.base, "run": 5100}, {}), found)
        self.assertFalse(any("/pulls" in path for path, _ in self.api.requests))
        lookup = self.root.parent / "lookup.json"
        lookup.write_text(json.dumps(found), encoding="utf-8")
        outputs, _, _ = self.select("--lookup", str(lookup))
        self.assertEqual(json.loads(outputs["suites"])["pr-only"], "run")

    def test_an_unreachable_api_never_skips_and_counts_as_a_fallback(self) -> None:
        self.pushed = self.squash_onto(self.base)
        self.api.close()
        found, printed = self.lookup(self.pushed, self.base)
        self.assertEqual(("own", None, ["push-lookup-api-error", "unreadable-default-branch-runs"]),
                         (found["case"], found["last_passed"], list(found["fallbacks"])))
        self.assertIn("could not be looked up", found["reason"])
        self.assertIn("::notice title=ci-fallback::push-lookup-api-error:", printed)
        self.assertIn("::notice title=ci-fallback::unreadable-default-branch-runs:", printed)

    PULLS = "commits/{pushed}/pulls"
    BRANCH_RUNS = "actions/workflows/validate.yml/runs?branch=main&per_page=30&page=1"

    def landings(self) -> tuple[str, str, str]:
        """Three commits on main after the base, and a direct push on top of them."""
        first, second, third = (self.commit(name, {"src/moved.py": name + "\n"}) for name in ("first", "second", "third"))
        self.pushed = self.commit("direct push", {"README.md": "pushed\n"})
        self.record(pulls=[])
        return first, second, third

    def last_passed(self, landing: str) -> tuple[str | None, list[str]]:
        found, _ = self.lookup(self.pushed, landing)
        return (found["last_passed"] or {}).get("commit"), [reason for reason in found["fallbacks"] if reason != "no-pull-request"]

    def test_the_last_passed_commit_is_the_newest_one_whose_own_run_gave_a_green_verdict(self) -> None:
        first, second, third = self.landings()
        dispatched = {"event": "repository_dispatch", "head_sha": self.pushed}
        green = self.branch_run
        base = green(5001, self.base)
        for label, runs, expected in (
                ("the landing base passed", [green(5030, third), green(5020, second)], third),
                ("a red landing base", [self.branch_run(5030, third, "failure"), green(5020, second)], second),
                ("two landings after a red one", [self.branch_run(5030, third, "failure"), self.branch_run(5020, second, "failure"),
                                                  green(5010, first)], first),
                ("a landing base without a run", [green(5020, second)], second),
                ("an unfinished landing base", [green(5030, third, status="in_progress", conclusion=None), green(5020, second)], second),
                ("a cancelled run", [green(5030, third, conclusion="cancelled"), green(5020, second)], second),
                ("a red run whose verdict was green", [green(5030, third, conclusion="failure")], third),
                ("a green run without a verdict", [self.branch_run(5030, third, None, conclusion="success"), green(5020, second)], second),
                ("a skipped verdict", [self.branch_run(5030, third, "skipped", conclusion="success"), green(5020, second)], second),
                ("a dispatch run for the commit in its title", [green(5030, third, **dispatched, display_title=f"dependabot-merged {second}")], second),
                ("a dispatch run whose title names no commit",
                 [green(5030, third, **dispatched | {"head_sha": third}, display_title="dependabot-merged")], self.base),
                ("a full recording", [green(5030, third, event="workflow_dispatch"), green(5029, third, event="schedule")], self.base),
                ("a pull request from a branch of the same name", [green(5030, third, event="pull_request")], self.base),
                ("a run listed after that of an older commit", [green(5040, first), green(5030, third)], third),
                ("a second run that turned red", [self.branch_run(5031, third, "failure"), green(5030, third), green(5020, second)], second),
                ("a commit after the landing base", [green(5050, self.pushed), green(5020, second)], second)):
            with self.subTest(case=label):
                self.branch_runs(self.own_run(), *runs, base)
                self.assertEqual((expected, []), self.last_passed(third))

    def test_no_green_run_names_no_last_passed_commit(self) -> None:
        _, _, third = self.landings()
        self.branch_runs(self.own_run(), self.branch_run(5030, third, "failure"), self.branch_run(5001, self.base, "failure"))
        self.assertEqual((None, []), self.last_passed(third))

    def test_the_search_for_the_last_passed_commit_continues_on_the_next_page_and_ends_at_its_request_limit(self) -> None:
        _, second, third = self.landings()
        red = [self.branch_run(5100 - number, third, "failure", conclusion="cancelled") for number in range(29)]
        self.branch_runs(self.own_run(), *red, total=31)
        self.branch_runs(self.branch_run(5001, second), page=2, total=31)
        self.assertEqual((second, []), self.last_passed(third))
        with mock.patch.object(landing_lookup, "LAST_PASSED_REQUESTS", 2):
            self.assertEqual((None, ["last-passed-commit-limit"]), self.last_passed(third))

    def test_an_empty_or_incomplete_answer_is_asked_again(self) -> None:
        self.pushed = self.squash_onto(self.base)
        head_runs = f"actions/workflows/validate.yml/runs?head_sha={self.pr_head}&event=pull_request&status=success&per_page=20"
        nothing = {"total_count": 0, "workflow_runs": []}
        green = self.branch_run(5100, self.base)
        for label, path, answer in (
                ("no pull request", self.PULLS.format(pushed=self.pushed), []),
                ("a failed pull request lookup", self.PULLS.format(pushed=self.pushed), None),
                ("a pull request lookup cut off inside its body", self.PULLS.format(pushed=self.pushed), CUT_OFF),
                ("no run of the pull request", head_runs, nothing),
                ("no run on the default branch", self.BRANCH_RUNS, nothing),
                ("fewer runs than counted", self.BRANCH_RUNS, {"total_count": 2, "workflow_runs": [self.own_run()]}),
                ("a list without the run that asks", self.BRANCH_RUNS,
                 {"total_count": 1, "workflow_runs": [green | {"status": "in_progress", "conclusion": None}]}),
                ("a failed list", self.BRANCH_RUNS, None),
                ("a list cut off inside its body", self.BRANCH_RUNS, CUT_OFF),
                ("no job", "actions/runs/5100/jobs?per_page=100&page=1", {"total_count": 0, "jobs": []})):
            with self.subTest(case=label):
                self.record()
                self.api.first_answer(path, answer)
                found, printed = self.lookup(self.pushed, self.base)
                self.assertEqual(("identical", {"commit": self.base, "run": 5100}, {}),
                                 (found["case"], found["last_passed"], found["fallbacks"]), found)
                self.assertNotIn("ci-fallback", printed)

    def test_an_answer_that_stays_empty_or_incomplete_counts_its_own_fallback(self) -> None:
        self.pushed = self.squash_onto(self.base)
        green = self.branch_run(5100, self.base)
        jobs = "actions/runs/5100/jobs?per_page=100&page=1"
        passed = {"commit": self.base, "run": 5100}
        for label, path, answer, last_passed, fallback in (
                ("no run", self.BRANCH_RUNS, {"total_count": 0, "workflow_runs": []}, None, "incomplete-default-branch-runs"),
                ("fewer runs than counted", self.BRANCH_RUNS, {"total_count": 3, "workflow_runs": [self.own_run(), green]}, passed,
                 "incomplete-default-branch-runs"),
                ("no job", jobs, {"total_count": 0, "jobs": []}, None, "unreadable-default-branch-runs"),
                ("no JSON object", self.BRANCH_RUNS, "", None, "incomplete-default-branch-runs")):
            with self.subTest(case=label):
                self.record()
                self.api.json(path, answer)
                found, printed = self.lookup(self.pushed, self.base)
                self.assertEqual(("identical", last_passed, [fallback]),
                                 (found["case"], found["last_passed"], list(found["fallbacks"])), found)
                self.assertIn(f"::notice title=ci-fallback::{fallback}:", printed)


class SharedLookupTests(SharedLookupFixture):
    """In a consumer, shared CI digests come from the default-branch record. Missing, evicted or unreadable records or digests fail closed and emit counted fallback notices."""

    def test_the_digest_of_the_default_branch_record_decides_whether_every_suite_runs(self) -> None:
        self.write_default_record()
        head = self.commit("head", {"README.md": "a change no suite reads\n"})
        outputs, _, summary = self.select("--base", self.base, "--head", head, "--compare", "merge-base",
                                          "--shared-lookup", str(self.shared_lookup(self.DIGESTS)))
        self.assertEqual(self.runs(outputs), [])
        self.assertIn("The selection runs as usual: the shared CI digests equal those of run 5100", summary)
        outputs, printed, summary = self.select("--base", self.base, "--head", head, "--compare", "merge-base",
                                                "--shared-lookup", str(self.shared_lookup(self.MOVED)))
        self.assertEqual(self.runs(outputs), self.ALL)
        self.assertEqual(sorted(entry["entry"] for shard in json.loads(outputs["shards"]) for entry in shard["entries"]),
                         ["tests/test_both.py", "tests/test_main.py", "tests/test_one.py", "tests/test_pr.py", "tests/test_two.py"])
        self.assertIn("pr-only: run (`platform:linux` digest moved", printed)
        self.assertIn("## Shared CI digests\n\nMoved digests (`platform:linux`, `platform:windows`): ", summary)

    def test_a_windows_only_digest_move_runs_only_windows_suites_and_reuses_linux_units(self) -> None:
        self.write_default_record()
        head = self.commit("head", {"README.md": "a change no suite reads\n"})
        windows_moved = dict(self.DIGESTS, **{"platform:windows": "9" * 64})
        outputs, printed, _ = self.select("--base", self.base, "--head", head, "--compare", "merge-base",
                                          "--shared-lookup", str(self.shared_lookup(windows_moved)))
        self.assertEqual(self.runs(outputs), ["windows"], "only Windows suites run when only platform:windows moves")
        self.assertIn("windows: run (`platform:windows` digest moved", printed)

        # Reuse keys: Linux units keep their keys when only platform:windows moves; Windows units get new keys.
        first = self.commit("first", {"src/feature.py": "feature v2\n"})
        arguments = ("--base", self.base, "--compare", "merge-base", "--results", str(self.record), "--runner-label", "linux=ubuntu-26.04")
        outputs, _, _ = self.select("--head", first, *arguments, "--shared-lookup", str(self.shared_lookup(self.DIGESTS)))
        units = json.loads(outputs["units"])
        self.write_pull_request_record(units)
        self.write_default_record(digests=windows_moved)
        outputs, _, _ = self.select("--head", first, *arguments, "--shared-lookup", str(self.shared_lookup(windows_moved)))
        self.assertEqual(self.runs(outputs), ["windows"], "Linux units are reused when only platform:windows changes")
        self.assertTrue(json.loads(outputs["reused"]), "Linux passes are reused")

    def test_a_pinned_tool_digest_move_runs_and_rekeys_only_units_that_use_that_tool(self) -> None:
        suites_doc = json.loads((self.root / "suites.json").read_text(encoding="utf-8"))
        for item in suites_doc["suites"]:
            if item["name"] == "pr-only":
                item["setups"] = ["gitleaks"]
        self.commit("add gitleaks setup", {"suites.json": json.dumps(suites_doc, indent=2) + "\n"})
        tip = git(self.root, "rev-parse", "HEAD")
        self.write_default_record(commit=tip, digests=self.DIGESTS)
        head = self.commit("head", {"README.md": "a change no suite reads\n"})
        gitleaks_moved = dict(self.DIGESTS, **{"tool:gitleaks": "f" * 64})
        outputs, printed, _ = self.select("--base", tip, "--head", head, "--compare", "merge-base",
                                          "--shared-lookup", str(self.shared_lookup(gitleaks_moved)))
        self.assertEqual(self.runs(outputs), ["pr-only"], "only the suite using gitleaks runs")
        self.assertIn("pr-only: run (`tool:gitleaks` digest moved", printed)

        # Reuse keys: only the unit using gitleaks loses its cached pass when tool:gitleaks changes.
        first = self.commit("first", {"src/feature.py": "feature v2\n"})
        arguments = ("--base", tip, "--compare", "merge-base", "--results", str(self.record), "--runner-label", "linux=ubuntu-26.04")
        outputs, _, _ = self.select("--head", first, *arguments, "--shared-lookup", str(self.shared_lookup(self.DIGESTS)))
        units = json.loads(outputs["units"])
        self.write_pull_request_record(units)
        self.write_default_record(commit=tip, digests=gitleaks_moved)
        outputs, _, _ = self.select("--head", first, *arguments, "--shared-lookup", str(self.shared_lookup(gitleaks_moved)))
        self.assertEqual(self.runs(outputs), ["pr-only"], "units not using gitleaks are reused")

    def test_a_moved_digest_of_node_js_runs_and_rekeys_only_the_units_that_use_what_it_covers(self) -> None:
        own = {"commit-rules": {"script": "ci/setup.sh", "tool": "node", "version": "24.0.0"}, "node": {"script": "ci/setup.sh"}}
        pins = self.root.parent / "pins.json"
        pins.write_text(json.dumps({"node": {"version": "24.1.0"}}), encoding="utf-8")
        pinned = ("--pinned-tool", "node", "--pins", str(pins))
        before = self.DIGESTS | {"tool:node": "7" * 64, "pin:node": "6" * 64}
        base = json.loads((self.root / "suites.json").read_text(encoding="utf-8"))
        for label, setups, stated, extra, moved, expected in (
                ("the install steps, a setup of its own version", own, "commit-rules", (), "tool:node", ["pr-only"]),
                ("the pin, a setup of its own version", own, "commit-rules", (), "pin:node", []),
                ("the install steps, a setup of the tool's name that installs it itself", own, "node", (), "tool:node", []),
                ("the install steps, the pinned tool", {}, "node", pinned, "tool:node", ["pr-only"]),
                ("the pin, the pinned tool", {}, "node", pinned, "pin:node", ["pr-only"])):
            with self.subTest(moved=label):
                suites = [{key: value for key, value in item.items() if key not in ("setups", "entry_setups")} for item in base["suites"]]
                next(item for item in suites if item["name"] == "pr-only")["setups"] = [stated]
                document = base | {"suites": suites, "setups": setups | {"python": {"script": "ci/setup.sh"}}}
                tip = self.commit(label, {"suites.json": json.dumps(document, indent=2) + "\n", "ci/setup.sh": "exit 0\n"})
                self.write_default_record(commit=tip, digests=before)
                after = before | {moved: "8" * 64}

                def selected(head: str, digests: dict[str, str]) -> tuple[dict[str, str], str]:
                    outputs, printed, _ = self.select("--base", tip, "--head", head, "--compare", "merge-base", *extra, "--results", str(self.record),
                                                      "--shared-lookup", str(self.shared_lookup(digests)))
                    return outputs, printed

                outputs, printed = selected(self.commit("head", {"README.md": label + "\n"}), after)
                self.assertEqual(expected, self.runs(outputs))
                self.assertEqual(bool(expected), f"pr-only: run (`{moved}` digest moved" in printed)
                read = self.commit("a change that pr-only reads", {"src/feature.py": label + "\n"})
                keys, moved_keys = (set(json.loads(selected(read, digests)[0]["units"])) for digests in (before, after))
                self.assertEqual(len(expected), len(keys - moved_keys), "the key changes for the units that the move selects, and for no other")

    def test_a_language_step_digest_move_runs_only_that_language_step_and_not_suites(self) -> None:
        self.write_default_record()
        head = self.commit("head", {"README.md": "a change no suite reads\n"})
        lang_moved = dict(self.DIGESTS, **{"language:python": "e" * 64})
        outputs, _, _ = self.select("--base", self.base, "--head", head, "--compare", "merge-base",
                                    "--language-step", "python", "--shared-lookup", str(self.shared_lookup(lang_moved)))
        self.assertEqual(self.runs(outputs), [], "no test suite runs when only language:python moves")
        self.assertEqual(json.loads(outputs["language-steps"]), {"python": "run"})
        self.assertEqual(len(json.loads(outputs["shards"])), 1, "shard 1 runs to execute the language step")

    def test_a_language_step_of_a_landing_on_a_newer_base_compares_its_digest_with_the_tested_one(self) -> None:
        self.write_default_record()
        moved = self.DIGESTS | {"language:python": "e" * 64}
        lookup, decisions = self.root.parent / "lookup.json", self.root.parent / "decisions.json"
        newer = self.commit("the newer base", {"README.md": "read by no language step\n"})
        head = self.commit("the landing", {"src/feature.py": "feature v2\n"})
        other = self.commit("a landing that no language step reads", {"README.md": "read by no language step either\n"})
        for label, landed, tested, expected, fallbacks in (
                ("the same digest", head, self.DIGESTS, "skip", {}), ("a moved digest", head, moved, "run", {}),
                ("unknown digests", head, None, "run", {"unreadable-tested-digests": 1}),
                ("unknown digests of a landing that selects no language step", other, None, "skip", {})):
            with self.subTest(label):
                lookup.write_text(json.dumps({
                    "case": "behind", "head": landed, "landing_base": newer if landed == head else head, "tested_base": self.base,
                    "reason": "tested", "pull_request": 7, "tested_run": 4100, "tested_digests": tested, "landed_is_merge": True,
                    "last_passed": {"commit": newer if landed == head else head, "run": 5100}}), encoding="utf-8")
                outputs, _, _ = self.select("--lookup", str(lookup), "--language-step", "python", "--unit-decisions", str(decisions),
                                            "--shared-lookup", str(self.shared_lookup(self.DIGESTS)))
                self.assertEqual({"python": expected}, json.loads(outputs["language-steps"]))
                self.assertEqual(fallbacks, json.loads(decisions.read_text(encoding="utf-8"))["fallbacks"])

    def test_the_default_branch_record_gives_the_digests_without_an_api_call_however_old_its_commit_is(self) -> None:
        self.write_default_record(commit=self.base, digests=self.DIGESTS)
        for index in range(25):
            self.commit(f"commit {index}")
        tip = git(self.root, "rev-parse", "HEAD")
        found = self.looked_up(self.DIGESTS)
        self.assertEqual((found["run"], found["previous"], found["commit"], found["fallback"]), (self.RUN, self.DIGESTS, self.base, None))
        head = self.commit("head", {"README.md": "a change no suite reads\n"})
        outputs, _, _ = self.select("--base", tip, "--head", head, "--compare", "merge-base",
                                    "--shared-lookup", str(self.root.parent / "shared.json"))
        self.assertEqual(self.runs(outputs), [])

    def test_missing_evicted_or_unreadable_default_branch_record_or_digests_runs_every_suite_and_counts_fallback(self) -> None:
        head = self.commit("head", {"README.md": "a change no suite reads\n"})
        cases = [
            ("missing", None, "missing-default-branch-record"),
            ("corrupt json", "{not-json", "unreadable-default-branch-record"),
            ("wrong version", json.dumps({"version": 99, "run_id": 1, "commit": self.base, "tree": self.base, "passed": {}}),
             "unreadable-default-branch-record"),
            ("no digests", "NO_DIGESTS", "unreadable-default-branch-digests"),
        ]
        for label, payload, expected_fallback in cases:
            with self.subTest(label=label):
                if self.default_record.exists():
                    self.default_record.unlink()
                if payload == "NO_DIGESTS":
                    self.write_default_record(digests=None)
                elif payload is not None:
                    self.write_default_record(raw_text=payload)
                found = self.looked_up(self.DIGESTS)
                self.assertEqual((found["digests"], found["previous"], found["fallback"]), (self.DIGESTS, None, expected_fallback))
                self.assertIn(f"::notice title=ci-fallback::{expected_fallback}:", self.printed.getvalue())
                decisions = self.root.parent / "decisions.json"
                outputs, _, summary = self.select("--base", self.base, "--head", head, "--compare", "merge-base",
                                                  "--shared-lookup", str(self.root.parent / "shared.json"),
                                                  "--unit-decisions", str(decisions))
                self.assertEqual(self.runs(outputs), self.ALL)
                self.assertEqual(json.loads(decisions.read_text(encoding="utf-8"))["fallbacks"], {expected_fallback: 1})
                self.assertIn(f"Fallbacks: `{expected_fallback}` (1).", summary)

    def test_a_digest_present_on_either_side_and_missing_on_the_other_counts_as_moved(self) -> None:
        # Missing from current digests (present in previous) counts as moved and reports "differ from".
        self.write_default_record(digests=self.DIGESTS)
        without_linux = {k: v for k, v in self.DIGESTS.items() if k != "platform:linux"}
        found = self.looked_up(without_linux)
        self.assertIn("differ from", found["reason"])
        head = self.commit("head", {"README.md": "unrelated\n"})
        outputs, printed, summary = self.select("--base", self.base, "--head", head, "--compare", "merge-base",
                                                "--shared-lookup", str(self.root.parent / "shared.json"))
        self.assertEqual(self.runs(outputs), ["both", "main-only", "per-entry", "pr-only"])
        self.assertIn("`platform:linux`", summary)
        self.assertIn("`platform:linux` digest moved", printed)

        # Present in the current digests and missing from the previous ones counts as moved too.
        self.write_default_record(digests=without_linux)
        outputs, _, summary = self.select("--base", self.base, "--head", head, "--compare", "merge-base",
                                          "--shared-lookup", str(self.shared_lookup(self.DIGESTS)))
        self.assertEqual(self.runs(outputs), ["both", "main-only", "per-entry", "pr-only"])
        self.assertIn("differ from", summary)

    def test_the_reuse_key_holds_the_digest(self) -> None:
        self.write_default_record(digests=self.DIGESTS)
        first = self.commit("first", {"src/feature.py": "feature v2\n"})
        arguments = ("--base", self.base, "--compare", "merge-base", "--results", str(self.record), "--runner-label", "linux=ubuntu-26.04")
        outputs, _, _ = self.select("--head", first, *arguments, "--shared-lookup", str(self.shared_lookup(self.DIGESTS)))
        units = json.loads(outputs["units"])
        self.write_pull_request_record(units)
        outputs, _, _ = self.select("--head", first, *arguments, "--shared-lookup", str(self.shared_lookup(self.DIGESTS)))
        self.assertEqual((self.runs(outputs), sorted(set(json.loads(outputs["reused"]).values()))), ([], [9101]))
        self.write_default_record(digests=self.MOVED)
        outputs, _, _ = self.select("--head", first, *arguments, "--shared-lookup", str(self.shared_lookup(self.MOVED)))
        self.assertEqual((json.loads(outputs["reused"]), self.runs(outputs)), ({}, ["both", "per-entry", "pr-only", "windows"]),
                         "the same reads under other platform digests reuse no pass")


class OffDefaultBaseLookupTests(SharedLookupFixture):
    """A pull request onto a non-default base branch still uses only the default-branch record for shared digests and
    passed-unit takeover (never trusting another pull request's run)."""

    def test_pull_request_onto_integration_branch_uses_only_the_default_branch_record(self) -> None:
        self.write_default_record(commit=self.base, digests=self.DIGESTS)
        git(self.root, "checkout", "-q", "-b", "integration")
        tip = self.commit("integration commit", {"src/other.py": "integration\n"})
        git(self.root, "checkout", "-q", "-b", "next", tip)
        head = self.commit("head", {"README.md": "a change no suite reads\n"})

        found = self.looked_up(self.DIGESTS)
        self.assertEqual((found["previous"], found["run"], found["fallback"]), (self.DIGESTS, self.RUN, None))
        outputs, _, summary = self.select("--base", tip, "--head", head, "--compare", "merge-base",
                                          "--shared-lookup", str(self.root.parent / "shared.json"))
        self.assertEqual(self.runs(outputs), [])
        self.assertIn(f"the shared CI digests equal those of run {self.RUN}", summary)

        # When the default-branch record is absent, every suite runs instead of looking up another PR's run.
        self.default_record.unlink()
        found = self.looked_up(self.DIGESTS)
        self.assertEqual((found["previous"], found["fallback"]), (None, "missing-default-branch-record"))
        outputs, _, _ = self.select("--base", tip, "--head", head, "--compare", "merge-base",
                                    "--shared-lookup", str(self.root.parent / "shared.json"))
        self.assertEqual(self.runs(outputs), self.ALL)


if __name__ == "__main__":
    unittest.main()
