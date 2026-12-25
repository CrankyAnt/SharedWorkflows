"""The records and the plan that a landing reads: missing, late, unreadable, of another commit, or with the passes of a full recording."""

from __future__ import annotations

import json
import unittest
from collections.abc import Collection

from tests.suite_selection_fixtures import git
from tests.suite_selection_landing_support import UNLISTED_SUITES, LandingFixture, PullRequest
from tests.suite_selection_reuse_support import SUITES


class LandingRecordTests(LandingFixture):
    """What a landing runs when a record or the plan with the digests is missing, late, unreadable or of another commit."""

    def test_a_landing_whose_pull_request_record_cannot_be_read_runs_what_it_would_have_taken_over(self) -> None:
        def missing(change: PullRequest) -> None:
            self.api.json(f"actions/runs/{change.run}/artifacts?name=pull-request-record", {"total_count": 0, "artifacts": []})

        def serve(change: PullRequest, content: dict | bytes) -> None:
            self.api.artifact(change.run, 10 * change.run + 1, "pull-request-record",
                              content if isinstance(content, bytes) else {"record.json": json.dumps(content).encode()})

        def record(change: PullRequest) -> dict:
            return json.loads(self.record_of(change.run).read_text(encoding="utf-8"))

        for label, damage, fallback in (
                ("missing", missing, "missing-pr-results"),
                ("no archive", lambda change: serve(change, b"no archive"), "missing-pr-results"),
                ("a record of an older version", lambda change: serve(change, {"passed": record(change)["passed"]}), "unreadable-pr-results"),
                ("a record of another run", lambda change: serve(change, record(change) | {"run_id": 1}), "unreadable-pr-results")):
            with self.subTest(record=label):
                self.setUp()
                first = self.passed_base()
                change = self.pull_request(first.commit, self.FEATURE)
                damage(change)
                landing = self.land(first.commit, change)
                self.assertEqual((self.READ_FEATURE, {fallback: 1}), (landing.ran, landing.fallbacks))

    def test_a_late_or_failed_answer_for_the_record_or_the_plan_is_asked_again(self) -> None:
        for artifact in ("pull-request-record", "ci-plan"):
            for label, answer in (("empty", {"total_count": 0, "artifacts": []}), ("failed", None)):
                with self.subTest(artifact=artifact, answer=label):
                    self.setUp()
                    first = self.passed_base()
                    change = self.pull_request(first.commit, self.FEATURE)
                    if artifact == "ci-plan":
                        self.default_record.unlink()
                    run = change.run if artifact == "pull-request-record" else first.run
                    self.api.first_answer(f"actions/runs/{run}/artifacts?name={artifact}", answer)
                    landing = self.land(first.commit, change)
                    self.assertEqual(([], {} if artifact == "pull-request-record" else {"missing-default-branch-record": 1}), (landing.ran, landing.fallbacks))

    def test_without_the_default_branch_record_the_plan_of_the_last_passed_commit_gives_the_digests(self) -> None:
        gone = {"missing-default-branch-record": 1}
        for label, landed_under, plan, expected in (
                ("the same digests", self.DIGESTS, True, []),
                ("a moved digest", self.DIGESTS | {"tool:node": "f" * 64}, True, ["tests/test_two.py"]),
                ("an expired plan", self.DIGESTS, False, [self.FAILED, "tests/test_two.py"])):
            with self.subTest(plan=label):
                self.setUp()
                first = self.passed_base()
                change = self.pull_request(first.commit, self.FEATURE)
                self.default_record.unlink()
                if not plan:
                    self.expire_plan(first.run)
                landing = self.land(first.commit, change, landed_under)
                self.assertEqual((expected, gone), (landing.ran, landing.fallbacks))

    def test_the_digests_of_a_record_of_another_commit_do_not_stand_for_the_last_passed_commit(self) -> None:
        first = self.land(self.base, {"README.md": "first\n"}, self.LINUX_MOVED)
        kept = self.default_record.read_text(encoding="utf-8")
        second = self.land(first.commit, self.MOVED)
        self.default_record.write_text(kept, encoding="utf-8")
        landing = self.land(second.commit, {"README.md": "third\n"}, self.LINUX_MOVED)
        self.assertEqual(["tests/test_both.py", self.FAILED], landing.ran, "no run passed the second landing's change under these digests")
        self.assertEqual({first.run}, set(landing.reused.values()) - {second.run})


class FullRecordingTests(LandingFixture):
    """What the runs after a full recording take over from it. The suite ``pair`` is selected as a whole."""

    PAIR = ["tests/test_pair_one.py", "tests/test_pair_two.py"]
    ADDED = "tests/test_two.py"

    def setUp(self) -> None:
        super().setUp()
        pair = {"name": "pair", "entries": self.PAIR, "paths": self.PAIR, "command": ["python3", "-m", "unittest"], "setups": ["python"]}
        self.base = self.commit("a suite of two entry files", {"suites.json": json.dumps(SUITES | {"suites": [*SUITES["suites"], pair]}, indent=2) + "\n",
                                                               **{entry: entry + "\n" for entry in self.PAIR}})

    def full_recording(self, commit: str, digests: dict[str, str], failing: Collection[str] = (), with_additions: Collection[str] = (),
                       incomplete: Collection[str] = ()) -> tuple[int, bool]:
        """Store what a full recording of ``commit`` passed: its run and whether it wrote a record."""
        run = next(self.run_ids)
        git(self.root, "checkout", "-q", "--detach", commit)
        results, output = self.root.parent / f"recording-{run}", self.root.parent / f"recording-{run}.txt"
        suites = json.loads((self.root / "suites.json").read_text(encoding="utf-8"))["suites"]
        for system in ("linux", "windows"):
            entries = [{"suite": suite["name"], "entry": entry, "exit_code": 1 if entry in failing else 0, "additions": entry in with_additions,
                        "incomplete_recording": "a reason" if entry in incomplete else None}
                       for suite in suites if suite.get("os", "linux") == system for entry in suite["entries"]]
            (results / system).mkdir(parents=True)
            (results / system / "full-recording.json").write_text(json.dumps({"kind": "full-recording", "suite_list": "suites.json", "entries": entries}),
                                                                  encoding="utf-8")
        self.command("store-recording", "--root", str(self.root), "--suites", str(self.root / "suites.json"), "--digests", json.dumps(digests),
                     "--recording", str(results), "--run-id", str(run), "--record", str(self.default_record), "--github-output", str(output))
        return run, output.read_text(encoding="utf-8") == "stored=true\n"

    def test_a_later_run_repeats_only_what_failed_or_had_additions_in_the_recording(self) -> None:
        first = self.passed_base()
        before = self.default_passes() | {"passed_on_tree": {"hygiene:markdown": first.run, "language:python": first.run}}
        self.default_record.write_text(json.dumps(before), encoding="utf-8")
        run, stored = self.full_recording(first.commit, self.LINUX_MOVED, failing=[self.FAILED, self.PAIR[1]], with_additions=[self.ADDED])
        after = self.default_passes()
        self.assertTrue(stored)
        self.assertEqual({**before, "passed": None, "ignore_rules": None}, {**after, "passed": None, "ignore_rules": None}, "the commit, tree, digests and passes by name stay those of the landing")
        self.assertLessEqual(before["passed"].items(), after["passed"].items())
        repeated = sorted([self.FAILED, self.ADDED, *self.PAIR])
        change = self.pull_request(first.commit, {"README.md": "read by no suite\n"}, self.LINUX_MOVED)
        self.assertEqual(repeated, change.ran, "the digest that moved before the recording still selects every Linux unit")
        landing = self.land(first.commit, {"README.md": "read by no suite either\n"}, self.LINUX_MOVED)
        self.assertEqual(repeated, landing.ran)
        self.assertIn(run, landing.reused.values())

    def test_an_incomplete_recording_stores_no_pass_of_a_unit_with_that_entry_file(self) -> None:
        first = self.passed_base()
        run, stored = self.full_recording(first.commit, self.LINUX_MOVED, incomplete=[self.ADDED, self.PAIR[1]])
        self.assertTrue(stored)
        landing = self.land(first.commit, {"README.md": "read by no suite\n"}, self.LINUX_MOVED)
        self.assertEqual(sorted([self.ADDED, *self.PAIR]), landing.ran)
        self.assertIn(run, landing.reused.values())

    def test_a_recording_that_finishes_after_a_newer_landing_adds_to_the_record_of_that_landing(self) -> None:
        first = self.passed_base()
        newer = self.land(first.commit, {"src/moved.py": "moved v2\n"})
        before = self.default_passes()
        run, _ = self.full_recording(first.commit, self.LINUX_MOVED)
        after = self.default_passes()
        self.assertEqual((newer.commit, newer.run, before["tree"], before["digests"]), tuple(after[name] for name in ("commit", "run_id", "tree", "digests")))
        self.assertLessEqual(before["passed"].items(), after["passed"].items(), "a pass that the landing holds keeps its run, and so its ignore rules")
        landing = self.land(newer.commit, {"README.md": "read by no suite\n"}, self.LINUX_MOVED)
        self.assertEqual(["tests/test_both.py", self.FAILED], landing.ran, "the recording did not run them on the newer landing's change")
        self.assertIn(run, landing.reused.values())

    def test_the_passes_of_a_recording_ran_under_the_ignore_rules_of_the_recorded_tree(self) -> None:
        self.base = self.commit("ignore rules", {".gitignore": "build/\ndist/\n"})
        first = self.passed_base()
        newer = self.land(first.commit, {".gitignore": "build/\n"})
        self.full_recording(first.commit, self.LINUX_MOVED)
        landing = self.land(newer.commit, {"README.md": "read by no suite\n"}, self.LINUX_MOVED)
        self.assertEqual(sorted({*self.EVERY, *self.PAIR} - {"tests/test_win.py"}), landing.ran)

    def test_without_a_readable_default_branch_record_a_recording_stores_nothing(self) -> None:
        first = self.passed_base()
        for label, content in (("missing", None), ("an older version", json.dumps(self.default_passes() | {"version": 1}))):
            with self.subTest(record=label):
                self.default_record.unlink(missing_ok=True)
                if content is not None:
                    self.default_record.write_text(content, encoding="utf-8")
                self.assertFalse(self.full_recording(first.commit, self.DIGESTS)[1])
                self.assertEqual(content, self.default_record.read_text(encoding="utf-8") if self.default_record.exists() else None)

    def test_a_recording_stores_no_pass_of_a_unit_without_a_stored_list(self) -> None:
        self.base = self.commit("units without a stored list", {"suites.json": json.dumps(UNLISTED_SUITES, indent=2) + "\n",
                                                                "tests/test_new.py": "new\n", "tests/test_no_list.py": "no list\n"})
        first = self.passed_base()
        self.full_recording(first.commit, self.DIGESTS)
        self.assertEqual({first.run}, set(self.default_passes()["passed_on_tree"].values()))


if __name__ == "__main__":
    unittest.main()
