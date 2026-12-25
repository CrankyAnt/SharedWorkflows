"""What a later head runs after a run with recorded additions, whether or not it applies them."""

from __future__ import annotations

import json
import unittest

from tests.suite_selection_fixtures import git
from tests.suite_selection_heads_support import AdditionsFixture


class AdditionsHeadTests(AdditionsFixture):
    def test_a_later_head_that_does_not_apply_the_additions_reuses_the_unmarked_passes_and_runs_the_entry_files_with_additions(self) -> None:
        self.first_run_with_additions(9007)
        later = self.select_head(self.head({"README.md": "a change no suite reads\n"}))
        self.assertEqual(["per-entry", "pr-only"], self.runs(later))
        self.assertEqual([9007, 9007], sorted(json.loads(later["reused"]).values()))
        self.assertEqual([["tests/test_one.py"], ["tests/test_pr.py"]], self.running(later), "a pass with additions counts only under the applied lists")

    def test_a_later_head_that_only_applies_the_additions_reuses_the_passes_of_the_units_with_additions(self) -> None:
        self.make_both_read_the_suite_list()
        _, additions = self.first_run_with_additions(9008)
        app = self.app_commit(*additions.rglob("additions.json"))
        later = self.select_head(app)
        self.assertEqual(["both"], self.runs(later), "only the reader of the suite list runs")
        self.assertEqual([["tests/test_both.py"]], self.running(later))
        self.assertEqual([9008] * 3, sorted(json.loads(later["reused"]).values()))
        _, printed, _ = self.select("--base", self.base, "--head", app, "--compare", "merge-base", "--results", str(self.record), *self.LABELS)
        for line in ("pr-only: skip (takes over the passes of 1 entry file from run 9008)", "per-entry: skip (takes over the passes of 1 entry file from run 9008)",
                     "windows: skip (takes over the passes of 1 entry file from run 9008)"):
            self.assertIn(line, printed)

    def test_a_head_that_applies_the_additions_and_changes_a_file_a_unit_read_runs_that_unit(self) -> None:
        _, additions = self.first_run_with_additions(9009)
        self.app_commit(*additions.rglob("additions.json"))
        later = self.select_head(self.head({"README.md": "a changed read of the entry files with additions\n"}))
        self.assertEqual(["per-entry", "pr-only"], self.runs(later))
        self.assertEqual([["tests/test_one.py"], ["tests/test_pr.py"]], self.running(later))

    def test_a_head_whose_stored_list_differs_from_the_list_with_the_additions_applied_runs_the_unit(self) -> None:
        first, _ = self.first_run_with_additions(9011)
        reads = self.NO_READS | {"paths": ["README.md"]}
        for label, changes, expected in (
                ("only part of the additions", [{"suite": "per-entry", "create": False, "recorded_entries": ["tests/test_one.py"],
                                                 "entries": {"tests/test_one.py": reads}}], [["tests/test_pr.py"]]),
                ("a read beyond the additions", [{"suite": "per-entry", "create": False, "recorded_entries": ["tests/test_one.py"],
                                                  "entries": {"tests/test_one.py": self.NO_READS | {"paths": ["README.md", "src/moved.py"]}}},
                                                 {"suite": "pr-only", "create": False, "recorded_entries": ["tests/test_pr.py"], "reads": reads}],
                 [["tests/test_one.py"]])):
            with self.subTest(head=label):
                other = self.root.parent / f"other-{len(changes)}.json"
                other.write_text(json.dumps({"kind": "additions", "suite_list": "suites.json", "suites": changes}), encoding="utf-8")
                later = self.select_head(self.app_commit(other))
                self.assertEqual(expected, self.running(later))
                git(self.root, "checkout", "-q", first)

    def test_a_unit_whose_stored_patterns_match_the_suite_list_runs_on_the_head_that_applies_the_additions(self) -> None:
        self.make_both_read_the_suite_list()
        _, additions = self.first_run_with_additions(9012)
        later = self.select_head(self.app_commit(*additions.rglob("additions.json")))
        self.assertEqual(["both"], self.runs(later))
        self.assertEqual(["both"], [unit["suite"] for unit in json.loads(later["units"]).values()], "its pass under the old list is not reused")

    def test_a_re_run_of_the_head_that_applies_the_additions_reuses_nothing(self) -> None:
        _, additions = self.first_run_with_additions(9015)
        app = self.app_commit(*additions.rglob("additions.json"))
        later = self.select_head(app, "--run-attempt", "2")
        self.assertEqual({}, json.loads(later["reused"]))
        self.assertEqual(["both", "per-entry", "pr-only", "windows"], self.runs(later))


if __name__ == "__main__":
    unittest.main()
