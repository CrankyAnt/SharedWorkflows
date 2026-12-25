"""Under which key store keeps the passes of a run with recorded additions, and which of them it leaves out."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from tests import temporary_support
from tests.suite_selection_fixtures import git
from tests.suite_selection_heads_support import AdditionsFixture
from tests.suite_selection_reuse_support import SUITES


class AdditionsStoreTests(AdditionsFixture):
    def test_a_pooled_suite_split_over_jobs_with_additions_in_each_reuses_its_pass_on_the_head_that_applies_them(self) -> None:
        pooled = json.loads(json.dumps(SUITES))
        pooled["suites"][0]["entries"] = ["tests/test_pr.py", "tests/test_main.py"]
        git(self.root, "checkout", "-q", self.base)
        self.base = self.commit("a pooled suite of two entry files", {"suites.json": json.dumps(pooled, indent=2) + "\n"})

        def run(number: int, shard_2_kept: bool) -> tuple[str, list[Path]]:
            git(self.root, "checkout", "-q", self.base)
            self.record.unlink(missing_ok=True)
            first = self.head({"src/feature.py": f"feature v{number}\n"})
            outputs = self.select_head(first)
            one, additions = self.job_with_additions(number, "shard-1", [("pr-only", "tests/test_pr.py")], [
                {"suite": "pr-only", "create": False, "recorded_entries": ["tests/test_pr.py"], "reads": self.NO_READS | {"paths": ["README.md"]}}])
            two, _ = self.job_with_additions(number, "shard-2", [("pr-only", "tests/test_main.py")], [
                {"suite": "pr-only", "create": False, "recorded_entries": ["tests/test_main.py"], "reads": self.NO_READS | {"paths": ["src/other.py"]}}])
            lists = {"suite-results-shard-1": one} | ({"suite-results-shard-2": two} if shard_2_kept else {})
            self.assertTrue(self.store(outputs, lists, number, additions=additions))
            return first, sorted(additions.rglob("additions.json"))

        _, documents = run(9030, shard_2_kept=True)
        later = self.select_head(self.app_commit(*documents))
        self.assertNotIn("pr-only", self.runs(later), "the pooled suite reuses its pass under the additions of both jobs")
        self.assertIn(9030, json.loads(later["reused"]).values())
        _, documents = run(9031, shard_2_kept=False)
        later = self.select_head(self.app_commit(*documents))
        self.assertIn(["tests/test_main.py", "tests/test_pr.py"], self.running(later), "a job that uploaded no passed list stores no pass of the suite")

    def test_a_job_with_a_recording_error_or_a_failed_keep_stores_none_of_its_passes(self) -> None:
        first = self.head({"src/feature.py": "feature v2\n"})
        outputs = self.select_head(first)
        reads = self.NO_READS | {"paths": ["README.md"]}
        _, additions = self.job_with_additions(9013, "shard-1", self.ALL, [
            {"suite": "per-entry", "create": False, "recorded_entries": ["tests/test_one.py"], "entries": {"tests/test_one.py": reads}}])
        # The job uploaded no passed list: its check failed without additions, or its keep failed.
        self.assertTrue(self.store(outputs, {}, 9013, additions=additions))
        self.assertEqual({}, json.loads(self.record.read_text(encoding="utf-8"))["passed"])
        later = self.select_head(self.app_commit(*additions.rglob("additions.json")))
        self.assertEqual({}, json.loads(later["reused"]))
        self.assertEqual(["both", "per-entry", "pr-only", "windows"], self.runs(later))

    def test_a_marked_pass_whose_additions_artifact_is_missing_is_not_stored_under_the_applied_lists(self) -> None:
        first = self.head({"src/feature.py": "feature v2\n"})
        outputs = self.select_head(first)
        reads = self.NO_READS | {"paths": ["README.md"]}
        # Shard 1 marked tests/test_one.py, but the upload of its additions artifact failed: only shard 2's document is there.
        kept, lost = self.job_with_additions(9016, "shard-1", self.ALL, [
            {"suite": "per-entry", "create": False, "recorded_entries": ["tests/test_one.py"], "entries": {"tests/test_one.py": reads}}])
        temporary_support.remove_tree(lost / "recording-additions-shard-1")
        _, additions = self.job_with_additions(9016, "shard-2", [("main-only", "tests/test_main.py")], [
            {"suite": "pr-only", "create": False, "recorded_entries": ["tests/test_pr.py"], "reads": reads}])
        self.assertTrue(self.store(outputs, {"suite-results-shard-1": kept}, 9016, additions=additions))
        units = json.loads(outputs["units"])
        stored = json.loads(self.record.read_text(encoding="utf-8"))["passed"]
        self.assertEqual(4, len(stored), "the unmarked passes, and pr-only also under the applied lists")
        self.assertNotIn(["tests/test_one.py"], [units[key]["entries"] for key in stored if key in units])
        self.assertEqual(9016, stored.get(next(key for key, unit in units.items() if unit["suite"] == "pr-only")))

    def test_a_pass_with_additions_is_never_stored_under_the_key_of_the_lists_without_them(self) -> None:
        first = self.head({"src/feature.py": "feature v2\n"})
        outputs = self.select_head(first)
        kept, _ = self.job_with_additions(9014, "shard-1", self.ALL, [
            {"suite": "pr-only", "create": False, "recorded_entries": ["tests/test_pr.py"], "reads": self.NO_READS | {"paths": ["README.md"]}}])
        self.assertTrue(self.store(outputs, {"suite-results-shard-1": kept}, 9014))
        units = json.loads(outputs["units"])
        self.assertEqual(["both", "per-entry", "windows"], sorted(units[key]["suite"] for key in json.loads(self.record.read_text(encoding="utf-8"))["passed"]),
                         "without the additions folder the marked pass is not stored")

    def test_a_pass_of_a_new_suite_is_stored_under_its_applied_key_and_reused_after_additions(self) -> None:
        with_new = json.loads(json.dumps(SUITES))
        with_new["suites"].append({
            "name": "brand-new",
            "entries": ["tests/test_new.py"],
            "command": ["python3", "-m", "unittest"],
            "setups": ["python"],
        })
        first = self.head({"suites.json": json.dumps(with_new, indent=2) + "\n", "tests/test_new.py": "new test\n"})
        outputs = self.select_head(first)
        self.assertIn("brand-new", self.runs(outputs))
        self.assertIn("brand-new", [unit["suite"] for unit in json.loads(outputs["units"]).values()],
                      "a new suite without paths is emitted in units so store --additions can key it")
        # Without additions, a pass of an unlisted suite has no key: it holds for the tested tree alone.
        self.assertTrue(self.store(outputs, [("brand-new", "tests/test_new.py")], 9040))
        stored = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(({}, {"unlisted:brand-new": 9040}), (stored["passed"], stored["passed_on_tree"]))
        self.record.unlink()

        reads = self.NO_READS | {"paths": ["tests/test_new.py", "src/feature.py"]}
        kept, additions = self.job_with_additions(9041, "shard-1", [("brand-new", "tests/test_new.py")], [
            {"suite": "brand-new", "create": True, "recorded_entries": ["tests/test_new.py"], "reads": reads}])
        self.assertTrue(self.store(outputs, {"suite-results-shard-1": kept}, 9041, additions=additions))

        # Before additions are applied, a later head still runs the new suite.
        unapplied = self.select_head(self.head({"README.md": "unread\n"}))
        self.assertIn("brand-new", self.runs(unapplied))
        git(self.root, "checkout", "-q", first)

        # Once additions are applied, the next run takes over the pass from run 9041.
        app = self.app_commit(*additions.rglob("additions.json"))
        later = self.select_head(app)
        self.assertNotIn("brand-new", self.runs(later))
        self.assertIn(9041, json.loads(later["reused"]).values())

        # Changing one of its recorded reads makes it run again.
        changed = self.select_head(self.head({"src/feature.py": "feature changed\n"}))
        self.assertIn("brand-new", self.runs(changed))

    def test_a_pass_of_a_new_entry_file_is_stored_under_its_applied_key_and_reused_after_additions(self) -> None:
        with_entry = json.loads(json.dumps(SUITES))
        with_entry["suites"][3]["entries"].append("tests/test_three.py")
        first = self.head({"suites.json": json.dumps(with_entry, indent=2) + "\n", "tests/test_three.py": "third test\n"})
        outputs = self.select_head(first)
        self.assertEqual(["tests/test_three.py"], json.loads(outputs["entries"])["per-entry"])
        self.assertIn(["tests/test_three.py"], self.running(outputs),
                      "a new entry file without a stored list is emitted in units so store --additions can key it")

        reads = self.NO_READS | {"paths": ["tests/test_three.py", "src/other.py"]}
        kept, additions = self.job_with_additions(9042, "shard-1", [("per-entry", "tests/test_three.py")], [
            {"suite": "per-entry", "create": False, "recorded_entries": ["tests/test_three.py"],
             "entries": {"tests/test_three.py": reads}}])
        self.assertTrue(self.store(outputs, {"suite-results-shard-1": kept}, 9042, additions=additions))

        # Before additions are applied, a later head still runs the new entry file.
        unapplied = self.select_head(self.head({"README.md": "unread\n"}))
        self.assertEqual(["tests/test_three.py"], json.loads(unapplied["entries"])["per-entry"])
        git(self.root, "checkout", "-q", first)

        # Once additions are applied, the next run takes over the pass from run 9042.
        app = self.app_commit(*additions.rglob("additions.json"))
        later = self.select_head(app)
        self.assertNotIn("per-entry", self.runs(later))
        self.assertIn(9042, json.loads(later["reused"]).values())

        # Changing one of its recorded reads makes it run again.
        changed = self.select_head(self.head({"src/other.py": "other changed\n"}))
        self.assertIn("tests/test_three.py", json.loads(changed["entries"])["per-entry"])

    def test_a_unit_reused_in_an_additions_run_is_rekeyed_under_the_applied_lists(self) -> None:
        suites = json.loads(json.dumps(SUITES))
        suites["suites"][0]["lookup_directories"] = ["src"]
        suites["module_lookups"] = {"src": ["alpha"]}
        git(self.root, "checkout", "-q", self.base)
        self.base = self.commit("legacy module lookup", {"suites.json": json.dumps(suites, indent=2) + "\n"})

        # Run 9050 passes pr-only (and the other suites touched by src/feature.py).
        first = self.head({"src/feature.py": "feature v2\n"})
        first_outputs = self.select_head(first)
        self.assertTrue(self.store(first_outputs, self.ALL, 9050))

        # Run 9051 touches src/other.py: pr-only is reused from 9050, while test_two.py runs and reports
        # a new module lookup in src/, which changes pr-only's key under the applied suite list.
        second = self.head({"src/other.py": "other v2\n"})
        second_outputs = self.select_head(second)
        self.assertNotIn("pr-only", self.runs(second_outputs))
        self.assertIn(9050, json.loads(second_outputs["reused"]).values())
        reads = self.NO_READS | {"lookup_directories": ["src"], "module_lookups": {"src": ["beta"]}}
        kept, additions = self.job_with_additions(9051, "shard-1", [("per-entry", "tests/test_two.py")], [
            {"suite": "per-entry", "create": False, "recorded_entries": ["tests/test_two.py"],
             "entries": {"tests/test_two.py": reads}}])
        self.assertTrue(self.store(second_outputs, {"suite-results-shard-1": kept}, 9051, additions=additions))

        # After applying additions, pr-only must still be reused from run 9050 (re-keyed under applied lists).
        app = self.app_commit(*additions.rglob("additions.json"))
        later = self.select_head(app)
        self.assertEqual([], self.runs(later), "both the running unit with additions and the reused unit take over their passes")
        self.assertEqual([9050, 9050, 9050, 9050, 9051], sorted(json.loads(later["reused"]).values()))


if __name__ == "__main__":
    unittest.main()
