"""The causes that the selection gives each unit, and the causes, keys and passes that it hands to the plan document."""

from __future__ import annotations

import json
import unittest

from tests.suite_selection_landing_support import Landing, LandingFixture
from tests.suite_selection_reuse_support import suite_selection


class ReadCauseTests(unittest.TestCase):
    """The causes of a unit whose stored reads other than its path list see several changed files."""

    def test_a_unit_names_every_changed_file_that_alters_one_of_its_reads(self) -> None:
        listing, glob, nested = {"directory_memberships": ["data"]}, {"directory_memberships": ["data/*.txt"]}, ["data/new/one.txt", "data/new/two.txt"]
        required = {"existence_reads": [{"path": "data/new", "kind": "directory"}]}
        lookup = {"lookup_directories": ["lib"], "module_lookups": {"lib": ["helper"]}}
        for case, reads, removed, added, edited, named in (
            ("directory membership", listing, ["data/old.txt"], ["data/one.txt", *nested], ["data/kept.txt"], ["data/old.txt", "data/one.txt", *nested]),
            ("glob membership", glob, ["data/old.txt"], ["data/one.txt", *nested], ["data/kept.txt"], ["data/old.txt", "data/one.txt"]),
            ("existence", required, [], nested, ["data/kept.txt"], nested),
            ("module lookup", lookup, [], ["lib/helper.py", "lib/json/a.py", "lib/json/b.py", "lib/notes.py"], ["lib/kept.py"], ["lib/helper.py", "lib/json/a.py", "lib/json/b.py"]),
        ):
            with self.subTest(read=case):
                suites = {"always": [], "suites": [{"name": "unit", "entries": ["checks/one.py"], "paths": ["checks/one.py"]} | reads]}
                before = frozenset({"checks/one.py", *removed, *edited})
                changed = sorted([*removed, *added, *edited])
                selected = suite_selection.select(suite_selection.parse_suite_list(json.dumps(suites)), changed, previous_tracked=before,
                                                  current_tracked=before - set(removed) | set(added))
                self.assertEqual(sorted(named), [cause.subject for cause in selected.decisions[0].causes["checks/one.py"]])
                self.assertEqual(set(changed) - set(named), set(selected.unread))


class UnitCauseTests(LandingFixture):
    """The causes, keys and passes that a landing hands to the plan document for each unit."""

    LANGUAGE_STEPS = ("--language-step", "python")

    def causes(self, landing: Landing) -> dict[str, list[tuple[str, str]]]:
        return {name: [(cause["kind"], cause.get("file") or cause.get("digest", "")) for cause in row["causes"]]
                for name, row in landing.decisions["units"].items() if "causes" in row}

    def test_each_entry_file_names_the_files_and_digests_that_select_it_and_no_other_one_of_its_suite(self) -> None:
        first = self.passed_base()
        landing = self.land(first.commit, {"src/feature.py": "2\n", "src/other.py": "2\n", "src/moved.py": "2\n"}, self.DIGESTS | {"tool:node": "f" * 64})
        feature, moved = ("changed-file", "src/feature.py"), ("changed-file", "src/moved.py")
        self.assertEqual({"pr-only": [feature], "both": [feature, moved], "main-only": [moved], "windows": [feature], "per-entry:tests/test_one.py": [feature],
                          "per-entry:tests/test_two.py": [("changed-file", "src/other.py"), ("moved-digest", "tool:node")]}, self.causes(landing))
        rows = landing.decisions["units"]
        self.assertEqual(set(json.loads(landing.outputs["units"])), {row["key"] for row in rows.values()})
        python = landing.decisions["language-steps"]["python"]
        self.assertEqual((True, ["src/feature.py", "src/moved.py", "src/other.py"]), (python["run"], sorted(cause["file"] for cause in python["causes"])))
        shards = {name: sorted(item["entry"] for shard in landing.decisions[name] for item in shard["entries"]) for name in ("shards", "windows")}
        self.assertEqual({"shards": [entry for entry in self.EVERY if entry != "tests/test_win.py"], "windows": ["tests/test_win.py"]}, shards)

    def test_a_unit_has_the_sum_of_the_stored_durations_of_its_entry_files_as_estimate(self) -> None:
        def suite(name: str, durations: dict[str, float], **fields) -> dict:
            return {"name": name, "entries": ["tests/test_one.py", "tests/test_two.py"], "paths": ["src/**"], "command": ["python3", "-m", "unittest"],
                    "setups": ["python"], "entry_durations": durations} | fields

        durations = {"tests/test_one.py": 2.5, "tests/test_two.py": 4.0}
        per_entry = {"entry_selection": True, "entry_paths": {"tests/test_one.py": ["src/**"], "tests/test_two.py": ["src/**"]}}
        suites = {"always": [], "suites": [suite("whole", durations), suite("unmeasured", {"tests/test_one.py": 2.5}), suite("each", durations, **per_entry)]}
        landing = self.land(self.base, {"suites.json": json.dumps(suites, indent=2) + "\n"})
        self.assertEqual({"whole": 6.5, "unmeasured": None, "each:tests/test_one.py": 2.5, "each:tests/test_two.py": 4.0},
                         {name: row["estimate"] for name, row in landing.decisions["units"].items()})

    def test_a_pass_that_a_landing_takes_over_names_its_run_beside_the_causes(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {"src/feature.py": "2\n"})
        landing = self.land(first.commit, change)
        rows = landing.decisions["units"]
        self.assertEqual(["both", "per-entry:tests/test_one.py", "pr-only", "windows"], sorted(self.causes(landing)))
        self.assertEqual({(False, True, change.run)}, {(row["run"], row["reused"], row["reused-run"]) for row in rows.values() if "causes" in row})
        self.assertFalse(rows["main-only"]["run"])

    def test_a_unit_names_a_pass_that_only_a_moved_digest_keeps_it_from_taking_over(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {"src/feature.py": "2\n"})
        landing = self.land(first.commit, change, self.LINUX_MOVED)
        self.assertEqual({"pr-only": change.run, "both": change.run, "per-entry:tests/test_one.py": change.run, "main-only": first.run, "per-entry:tests/test_two.py": first.run},
                         {name: row["passed-under-other-digests"]["run"] for name, row in landing.decisions["units"].items() if row["run"]})
        self.assertEqual({("platform:linux",)}, {tuple(row["passed-under-other-digests"]["digests"]) for row in landing.decisions["units"].values() if row["run"]})
        changed = self.land(landing.commit, {"src/feature.py": "3\n"}, self.DIGESTS)
        self.assertEqual(["main-only", "per-entry:tests/test_two.py"],
                         sorted(name for name, row in changed.decisions["units"].items() if "passed-under-other-digests" in row),
                         "a unit whose own inputs changed since has no such pass")


if __name__ == "__main__":
    unittest.main()
