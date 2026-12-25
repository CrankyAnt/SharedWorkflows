"""The passes of checks without a reuse key on a landing: units without a stored list, language steps and hygiene checks."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from tests.suite_selection_fixtures import git
from tests.suite_selection_landing_support import UNLISTED_SUITES, Landing, LandingFixture
from tests.suite_selection_reuse_support import suite_selection


class UnlistedLandingTests(LandingFixture):
    """Units without a stored list, whose inputs are unknown: a suite without paths and an entry file without a list."""

    UNLISTED = ["tests/test_new.py", "tests/test_no_list.py"]
    NAMES = ["unlisted:no-list", "unlisted:part-listed:tests/test_new.py"]

    def setUp(self) -> None:
        super().setUp()
        self.base = self.commit("units without a stored list", {
            "suites.json": json.dumps(UNLISTED_SUITES, indent=2) + "\n", **{entry: entry + "\n" for entry in self.UNLISTED}})

    def test_only_a_landing_with_exactly_the_tested_tree_and_digests_takes_over_a_unit_without_a_stored_list(self) -> None:
        for label, newer_files, landed_under, expected in (
                ("the tested tree and digests", None, self.DIGESTS, []),
                ("another tree", {"docs.md": "read by no listed suite\n"}, self.DIGESTS, self.UNLISTED),
                ("a moved digest", None, self.DIGESTS | {"tool:node": "f" * 64}, [*self.UNLISTED, "tests/test_two.py"])):
            with self.subTest(lands=label):
                self.setUp()
                onto = self.passed_base()
                change = self.pull_request(onto.commit, {"README.md": "read by no listed suite\n"})
                self.assertEqual(self.UNLISTED, change.ran)
                if newer_files is not None:
                    onto = self.land(onto.commit, newer_files)
                landing = self.land(onto.commit, change, landed_under)
                self.assertEqual(expected, landing.ran)
                stored = self.default_passes()["passed_on_tree"]
                self.assertEqual(dict.fromkeys(self.NAMES, landing.run if expected else change.run), stored)
                self.assertLessEqual(set(stored.items()), self.earned)

    def test_a_later_push_of_the_pull_request_runs_a_unit_without_a_stored_list_again(self) -> None:
        first = self.passed_base()
        pushed = self.pull_request(first.commit, {"README.md": "read by no listed suite\n"})
        again = self.pull_request(first.commit, {"README.md": "read by no listed suite\n"}, cached=self.record_of(pushed.run))
        self.assertEqual(self.UNLISTED, again.ran)

    def test_on_a_newer_base_that_has_not_passed_the_tested_tree_does_not_spare_a_unit_without_a_stored_list(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {"README.md": "read by no listed suite\n", "docs.md": "docs\n"})
        newer = self.land(first.commit, {"docs.md": "docs\n"}, failing=["tests/test_no_list.py"])
        self.assertEqual(self.UNLISTED, self.land(newer.commit, change).ran)


class LanguageStepLandingTests(LandingFixture):
    """The Python language step, which has no reuse key: its pass holds for exactly the tested tree and digests."""

    STEP = "language:python"
    LANGUAGE_STEPS = ("--language-step", "python")
    CODE, OTHER = {"src/feature.py": "feature v2\n"}, {"README.md": "read by no language step\n"}

    def step(self, landing: Landing) -> str:
        return json.loads(landing.outputs["language-steps"])["python"]

    def test_the_landings_after_a_red_language_step_run_it_until_a_run_passes_it(self) -> None:
        for between in ("red", "unfinished"):
            with self.subTest(landing_in_between=between):
                self.setUp()
                first = self.passed_base()
                broken = self.land(first.commit, self.CODE, failing=[self.STEP])
                second = self.land(broken.commit, self.pull_request(broken.commit, self.OTHER), failing=[self.STEP], finished=between == "red")
                third = self.land(second.commit, self.OTHER | {"docs.md": "docs\n"})
                self.assertEqual(["run", "run", "run"], [self.step(landing) for landing in (broken, second, third)])
                self.assertEqual("skip", self.step(self.land(third.commit, {"docs.md": "after the green run\n"})))

    def test_a_landing_takes_over_the_language_step_that_its_pull_request_passed_on_the_landed_tree_and_digests(self) -> None:
        moved = self.DIGESTS | {self.STEP: "f" * 64}
        for base in ("passed", "red"):
            for label, digests, expected in (("unmoved", self.DIGESTS, "skip"), ("moved", moved, "run")):
                with self.subTest(landing_base=base, digests=label):
                    self.setUp()
                    onto = self.passed_base()
                    if base == "red":
                        onto = self.land(onto.commit, {"src/moved.py": "moved v2\n"}, failing=[self.STEP])
                    change = self.pull_request(onto.commit, self.CODE)
                    landing = self.land(onto.commit, change, digests)
                    self.assertEqual(expected, self.step(landing))
                    self.assertEqual({self.STEP: change.run if expected == "skip" else landing.run}, self.default_passes()["passed_on_tree"])

    def test_a_landing_on_a_newer_base_runs_the_language_step_when_that_base_can_affect_it(self) -> None:
        for label, files, newer_files, passed, expected in (
                ("both can affect it", self.CODE, {"src/moved.py": "moved v2\n"}, True, "run"),
                ("only the pull request can", self.CODE, self.OTHER, True, "skip"),
                ("only the pull request can, and the base has not passed", self.CODE, self.OTHER, False, "skip"),
                ("only the newer base can, and it passed", {"docs.md": "docs\n"}, self.CODE, True, "skip"),
                ("only the newer base can, and it has not passed", {"docs.md": "docs\n"}, self.CODE, False, "run")):
            with self.subTest(label):
                self.setUp()
                first = self.passed_base()
                change = self.pull_request(first.commit, files)
                newer = self.land(first.commit, newer_files, finished=passed)
                self.assertEqual(expected, self.step(self.land(newer.commit, change)))

    def test_a_landing_on_a_newer_base_that_is_not_the_merge_of_its_tested_head_runs_what_its_own_changes_can_affect(self) -> None:
        beside, fallback = {"src/moved.py": "changed at the merge\n"}, {"landing-merge-differs": 1}
        for label, files, extra, expected, fallbacks in (
                ("exactly the merge", self.CODE, None, "skip", {}),
                ("an extra file that the step reads", self.CODE, beside, "run", fallback),
                ("an extra file that the step reads, beside a change that it does not read", self.OTHER, beside, "run", fallback),
                ("an extra file that the step does not read, beside a change that it does not read", self.OTHER, {"docs.md": "changed\n"}, "skip", fallback)):
            with self.subTest(label):
                self.setUp()
                first = self.passed_base()
                change = self.pull_request(first.commit, files)
                newer = self.land(first.commit, {"docs.md": "docs\n"})
                landing = self.land(newer.commit, change, extra=extra)
                self.assertEqual((expected, fallbacks), (self.step(landing), landing.fallbacks))

    def test_a_landing_whose_tested_head_is_gone_runs_the_language_step_unless_it_can_be_fetched(self) -> None:
        for label, available, expected, fallbacks in (("fetched", True, "skip", {}), ("gone", False, "run", {"landing-merge-unknown": 1})):
            with self.subTest(label):
                self.setUp()
                first = self.passed_base()
                change = self.pull_request(first.commit, self.CODE)
                newer = self.land(first.commit, {"docs.md": "docs\n"})
                landing = self.land(newer.commit, change, prepare=lambda: self.leave_only_main(available))
                self.assertEqual((expected, fallbacks), (self.step(landing), landing.fallbacks))

    def test_a_re_run_and_a_landing_without_a_last_passed_commit_run_the_language_step(self) -> None:
        self.assertEqual("run", self.step(self.land(self.base, self.pull_request(self.base, self.OTHER))))
        first = self.passed_base()
        self.assertEqual("run", self.step(self.land(first.commit, self.pull_request(first.commit, self.CODE), attempt=2)))


class NamedCheckRecordTests(LandingFixture):
    """The passes of checks without a reuse key that a consumer without suites hands over in ``--checks``."""

    CHECKS = {"hygiene:markdown": 5001, "hygiene:zizmor": 4000, "language:python": 5001}

    def store(self, checks: object, plan: dict, *extra: str) -> tuple[int, dict | None]:
        needs, passes, record, passed = (self.root.parent / name for name in ("needs.json", "checks.json", "record.json", "passed"))
        needs.write_text(json.dumps({"plan": plan}), encoding="utf-8")
        passes.write_text(json.dumps(checks), encoding="utf-8")
        record.unlink(missing_ok=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = suite_selection.main(["store", "--needs", str(needs), "--selection-job", "plan", "--passed", str(passed), "--checks", str(passes),
                                         "--run-id", "5001", "--commit", self.base, "--tree", git(self.root, "rev-parse", "HEAD^{tree}"),
                                         "--digests", json.dumps(self.DIGESTS), "--output", str(record), *extra])
        return code, json.loads(record.read_text(encoding="utf-8")) if record.exists() else None

    def test_a_run_without_suites_stores_the_checks_that_passed(self) -> None:
        outputs = {"plan": "written", "units": "", "reused": "", "selection": "skipped"}
        for label, plan, extra in (("a green pull request", {"result": "success", "outputs": outputs}, ()),
                                   ("a pull request with a failed light check", {"result": "failure", "outputs": outputs}, ()),
                                   ("a green landing", {"result": "success", "outputs": outputs}, ("--default-branch",))):
            with self.subTest(label):
                code, record = self.store(self.CHECKS, plan, *extra)
                self.assertEqual((0, {}, self.CHECKS), (code, record["passed"], record["passed_on_tree"]))
        self.assertEqual((0, None), self.store(self.CHECKS, {"result": "failure", "outputs": outputs}, "--default-branch"))

    def test_a_check_under_an_unknown_name_or_without_its_run_is_refused(self) -> None:
        for checks in ({"zizmor": 5001}, {"hygiene:zizmor": "5001"}, ["hygiene:zizmor"]):
            with self.subTest(checks=checks):
                self.assertEqual((2, None), self.store(checks, {"result": "success", "outputs": {"plan": "written"}}))

    def test_the_shared_lookup_hands_on_the_named_passes_only_for_the_tested_tree_and_digests(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {"src/feature.py": "feature v2\n"})
        record = json.loads(self.record_of(change.run).read_text(encoding="utf-8")) | {"passed_on_tree": self.CHECKS}
        self.api.artifact(change.run, 10 * change.run + 1, "pull-request-record", {"record.json": json.dumps(record).encode()})
        for label, onto, digests, expected in (("the tested tree and digests", first.commit, self.DIGESTS, self.CHECKS),
                                               ("a moved digest", first.commit, self.LINUX_MOVED, {}),
                                               ("another tree", self.land(first.commit, {"README.md": "newer\n"}).commit, self.DIGESTS, {})):
            with self.subTest(label):
                self.land(onto, change, digests)
                shared = json.loads((self.root.parent / "shared.json").read_text(encoding="utf-8"))
                self.assertEqual((expected, None), (shared["passed_on_tree"], shared["record_fallback"]))


if __name__ == "__main__":
    unittest.main()
