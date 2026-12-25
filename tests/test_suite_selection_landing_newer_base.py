"""The passes of checks without a reuse key on a landing whose pull request was tested on an older base."""

from __future__ import annotations

import unittest

from tests.suite_selection_landing_support import LanguageStepLanding


class NewerBaseLandingTests(LanguageStepLanding):
    """The Python language step on a landing on a newer base than the one that its pull request was tested on."""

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


if __name__ == "__main__":
    unittest.main()
