"""What a landing runs and what it takes over by reuse key, on fixture repositories with recorded runs."""

from __future__ import annotations

import json
import unittest

from tests.suite_selection_landing_support import LandingFixture
from tests.suite_selection_reuse_support import SUITES


class LandingTests(LandingFixture):
    def test_a_landing_without_a_last_passed_commit_runs_every_unit(self) -> None:
        change = self.pull_request(self.base, self.FEATURE)
        self.assertEqual(self.EVERY, change.ran, "the first pull request passes every unit")
        self.assertEqual(self.EVERY, self.land(self.base, change).ran)

    def test_a_landing_on_a_base_that_has_not_passed_runs_what_its_pull_request_did_not(self) -> None:
        for base in ("red", "unfinished"):
            with self.subTest(landing_base=base):
                self.setUp()
                first = self.passed_base()
                broken = self.land(first.commit, self.MOVED, failing=[self.FAILED], finished=base == "red")
                change = self.pull_request(broken.commit, self.FEATURE)
                self.assertEqual(self.READ_FEATURE, change.ran)
                landing = self.land(broken.commit, change)
                self.assertEqual([self.FAILED], landing.ran, "its tree equals the tested tree, but its pull request did not run what failed")

    def test_the_landings_after_a_red_one_run_what_failed_until_a_run_passes_it(self) -> None:
        for between in ("red", "unfinished"):
            with self.subTest(landing_in_between=between):
                self.setUp()
                first = self.passed_base()
                broken = self.land(first.commit, self.MOVED, failing=[self.FAILED])
                second = self.land(broken.commit, {"README.md": "second\n"}, failing=[self.FAILED], finished=between == "red")
                third = self.land(second.commit, {"README.md": "third\n"})
                self.assertIn(self.FAILED, third.ran)
                self.assertEqual([], self.land(third.commit, {"README.md": "after the green run\n"}).ran)

    def test_a_landing_takes_over_what_its_own_pull_request_passed_on_a_red_base(self) -> None:
        first = self.passed_base()
        broken = self.land(first.commit, self.MOVED, failing=[self.FAILED])
        repair = self.pull_request(broken.commit, {"src/moved.py": "moved v3\n"})
        self.assertIn(self.FAILED, repair.ran)
        self.assertEqual([], self.land(broken.commit, repair).ran)

    def test_a_unit_that_the_newer_base_can_affect_takes_over_no_pass_of_the_pull_request_until_that_base_passed(self) -> None:
        both, moved = "tests/test_both.py", ["tests/test_both.py", self.FAILED]
        for tree, files, passed, unpassed in (("the tested tree", self.FEATURE | self.MOVED, [], moved), ("another tree", self.FEATURE, [both], moved)):
            for base, expected in (("passed", passed), ("red", unpassed), ("unfinished", unpassed)):
                with self.subTest(landing_base=base, lands=tree):
                    self.setUp()
                    first = self.passed_base()
                    change = self.pull_request(first.commit, files)
                    newer = self.land(first.commit, self.MOVED, failing=[self.FAILED] if base == "red" else (), finished=base != "unfinished")
                    self.assertEqual(expected, self.land(newer.commit, change).ran)

    def test_a_landing_on_a_passed_base_with_the_tested_tree_runs_a_unit_only_after_a_digest_moved(self) -> None:
        linux = [entry for entry in self.EVERY if entry != "tests/test_win.py"]
        for label, landed_under, expected in (("unmoved", self.DIGESTS, []), ("moved", self.LINUX_MOVED, linux)):
            with self.subTest(digests=label):
                self.setUp()
                first = self.passed_base()
                landing = self.land(first.commit, self.pull_request(first.commit, self.FEATURE), landed_under)
                self.assertEqual((expected, {}), (landing.ran, landing.fallbacks))

    def test_a_pull_request_that_ran_under_the_moved_digests_spares_the_landing_that_run(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, self.FEATURE, self.LINUX_MOVED)
        self.assertEqual(self.EVERY, change.ran)
        self.assertEqual([], self.land(first.commit, change, self.LINUX_MOVED).ran)

    def test_a_landing_uses_what_the_newer_base_passed_after_the_pull_request_ran(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, self.FEATURE)
        newer = self.land(first.commit, {"README.md": "under the moved digest\n"}, self.LINUX_MOVED)
        landing = self.land(newer.commit, change, self.LINUX_MOVED)
        self.assertEqual([entry for entry in self.READ_FEATURE if entry != "tests/test_win.py"], landing.ran,
                         "the other units passed under the moved digest on the newer base")
        self.assertEqual({newer.run, change.run, landing.run}, set(self.default_passes()["passed"].values()))

    def test_of_two_passes_with_the_same_inputs_a_landing_takes_over_the_newest(self) -> None:
        change = self.pull_request(self.base, {"README.md": "read by no suite\n"})
        newer = self.land(self.base, {"src/other.py": "other v2\n"})
        self.without_digests(newer.run)
        self.assertEqual(self.EVERY, change.ran)
        landing = self.land(newer.commit, change)
        self.assertEqual(([], {newer.run}), (landing.ran, set(landing.reused.values())))

    def test_every_pass_in_the_default_branch_record_names_a_run_that_executed_the_unit(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, self.FEATURE)
        landing = self.land(first.commit, change)
        passes = self.default_passes()["passed"]
        self.assertEqual([], landing.ran)
        self.assertEqual({first.run: 2, change.run: 4}, {run: list(passes.values()).count(run) for run in set(passes.values())},
                         "a pass that is taken over stays with the run that earned it")
        self.assertLessEqual(set(passes.items()), self.earned)

        # With the record gone, the units that no run proves again are absent, whatever tree passed.
        change = self.pull_request(landing.commit, {"src/other.py": "other v2\n"})
        self.default_record.unlink()
        landing = self.land(landing.commit, change)
        self.assertEqual([], landing.ran)
        self.assertEqual([change.run], list(self.default_passes()["passed"].values()))

    def test_a_re_run_takes_over_nothing_and_selects_since_the_last_passed_commit(self) -> None:
        first = self.passed_base()
        broken = self.land(first.commit, self.MOVED, failing=[self.FAILED])
        landing = self.land(broken.commit, self.pull_request(broken.commit, self.FEATURE), attempt=2)
        self.assertEqual(sorted([self.FAILED, *self.READ_FEATURE]), landing.ran)
        self.without_digests(landing.run)
        self.assertEqual(self.EVERY, self.land(landing.commit, {"README.md": "again\n"}, attempt=2).ran)


class ToolDigestLandingTests(LandingFixture):
    """Landings under a suite list that defines its setups, one of them with another name than its tool."""

    DIGESTS = LandingFixture.DIGESTS | {"tool:python": "4" * 64}
    NODE_MOVED = DIGESTS | {"tool:node": "f" * 64}
    # A run from before Python had a digest, as its record and its plan hold them.
    BEFORE_PYTHON = LandingFixture.DIGESTS
    CHANGE = {"src/feature.py": "feature v2\n"}

    def setUp(self) -> None:
        super().setUp()
        suites = json.loads(json.dumps(SUITES).replace('"node"', '"commit-rules"')) | {"setups": {
            "python": {"script": "ci/setup.sh", "tool": "python", "version": "3.13"},
            "commit-rules": {"script": "ci/setup.sh", "tool": "node", "version": "24.0.0"}}}
        self.base = self.commit("define the setups", {"suites.json": json.dumps(suites, indent=2) + "\n", "ci/setup.sh": "exit 0\n"})

    def test_a_landing_runs_the_units_whose_setups_name_a_tool_with_a_moved_or_a_new_digest(self) -> None:
        for label, before, landed_under, expected in (
                ("another digest of the tool", self.DIGESTS, self.NODE_MOVED, ["tests/test_two.py"]),
                ("no digest of the tool yet", self.BEFORE_PYTHON, self.DIGESTS, self.EVERY)):
            for source in ("record", "plan"):
                with self.subTest(before=label, source=source):
                    self.setUp()
                    first = self.land(self.base, {"README.md": "first\n"}, before)
                    change = self.pull_request(first.commit, self.CHANGE, before)
                    if source == "plan":
                        self.default_record.unlink()
                    landing = self.land(first.commit, change, landed_under)
                    self.assertEqual(expected, landing.ran, "no pass from before the move counts")
                    self.assertEqual({} if source == "record" else {"missing-default-branch-record": 1}, landing.fallbacks)

    def test_a_pull_request_that_ran_under_the_moved_tool_digest_spares_the_landing_that_run(self) -> None:
        first = self.land(self.base, {"README.md": "first\n"}, self.DIGESTS)
        change = self.pull_request(first.commit, self.CHANGE, self.NODE_MOVED)
        self.assertEqual(sorted([*self.READ_FEATURE, "tests/test_two.py"]), change.ran)
        self.assertEqual([], self.land(first.commit, change, self.NODE_MOVED).ran)


class IgnoreRuleLandingTests(LandingFixture):
    """What a landing takes over when the ignore rules changed since the pass."""

    RULES, FEWER, MORE = "build/\ndist/\n", "build/\n", "build/\ndist/\nout/\n"

    def setUp(self) -> None:
        super().setUp()
        self.base = self.commit("ignore rules", {".gitignore": self.RULES})

    def test_a_landing_carries_each_pass_with_the_rules_it_ran_under(self) -> None:
        first = self.passed_base()
        added = self.land(first.commit, {".gitignore": self.MORE})
        self.assertEqual([], added.ran)
        self.assertEqual([], self.land(added.commit, {".gitignore": self.RULES}).ran, "the passes ran under exactly these rules")
        self.assertEqual({first.run}, set(self.default_passes()["passed"].values()))

    def test_a_removed_pattern_lets_no_pass_under_the_former_rules_stand(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {".gitignore": self.FEWER})
        self.assertEqual(self.EVERY, change.ran)
        landing = self.land(first.commit, change)
        self.assertEqual(([], {change.run}), (landing.ran, set(landing.reused.values())))


if __name__ == "__main__":
    unittest.main()
