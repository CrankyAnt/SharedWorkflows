"""Suite selection on the unrecorded inputs of the suite list, and the reuse key over every unrecorded input."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tests.suite_selection_fixtures import git, write
from tests.suite_selection_unrecorded_support import RECORDED_SUITES, RECORDED_VALIDATE, UnrecordedFixture, suite_selection


class UnrecordedInputTests(UnrecordedFixture):
    """What a change to the suite list's own fields selects, and that the reuse key holds every unrecorded input."""

    def test_a_changed_command_setups_operating_system_or_selection_runs_every_entry_file_of_the_suite(self) -> None:
        changes = {
            "command": lambda suites, _: suites["lib"].update(command=["python3", "-m", "unittest"]),
            "setups": lambda suites, _: suites["lib"].update(setups=["python", "ruff"]),
            "selection per entry file": lambda suites, _: [suites["lib"].pop(key) for key in ("entry_selection", "entry_paths", "entry_setups", "entry_extra_paths")],
        }
        for label, change in changes.items():
            with self.subTest(change=label):
                printed = self.assertRuns(self.suites_after(change), {"checks/test_a.py", "checks/test_b.py"})
                self.assertIn("`checks/suites.json` changes the command, setups, operating system or selection per entry file of the suite", printed)
        self.assertRuns(self.suites_after(lambda suites, _: suites["docs"].update(os="windows")), {"checks/test_docs.py"})

    def test_a_changed_entry_list_or_entry_setups_runs_only_the_entry_files_it_names(self) -> None:
        def add_entry(suites, _):
            suites["lib"]["entries"].append("checks/test_c.py")
            suites["lib"]["entry_paths"]["checks/test_c.py"] = ["checks/test_c.py"]
        printed = self.assertRuns(self.suites_after(add_entry), {"checks/test_c.py"})
        self.assertIn("`checks/test_c.py`: `checks/suites.json` adds the entry file", printed)
        self.assertRuns(self.suites_after(lambda suites, _: suites["lib"]["entry_setups"].update({"checks/test_b.py": ["lua", "node"]})),
                        {"checks/test_b.py"})

    def test_a_removed_read_or_extra_read_runs_the_entry_file_it_is_removed_from(self) -> None:
        printed = self.assertRuns(self.suites_after(lambda suites, _: suites["lib"]["entry_paths"]["checks/test_a.py"].remove("src/a.py")),
                                  {"checks/test_a.py"})
        self.assertIn("`checks/test_a.py`: `checks/suites.json` removes reads from the lists of the entry file", printed)
        self.assertRuns(self.suites_after(lambda suites, _: suites["lib"].pop("entry_extra_paths")), {"checks/test_a.py"})
        self.assertRuns(self.suites_after(lambda suites, _: suites["docs"]["paths"].remove("docs/**")), {"checks/test_docs.py"})

    def test_a_removed_lookup_directory_or_module_lookup_runs_the_entry_files_that_looked_up_there(self) -> None:
        def with_lookups(suites, document):
            suites["lib"]["lookup_directories"] = ["checks", "src"]
            suites["lib"]["entry_lookup_directories"] = {"checks/test_a.py": ["checks"], "checks/test_b.py": ["src"]}
            document["module_lookups"] = {"checks": ["helper"], "src": ["other"]}
        stored = json.loads(json.dumps(RECORDED_SUITES))
        with_lookups({suite["name"]: suite for suite in stored["suites"]}, stored)
        base = self.commit_on(self.base, {self.SUITES: json.dumps(stored, indent=2) + "\n"})

        def removing(change) -> str:
            suites = json.loads(json.dumps(stored))
            change({suite["name"]: suite for suite in suites["suites"]}, suites)
            return self.commit_on(base, {self.SUITES: json.dumps(suites, indent=2) + "\n"})

        printed = self.assertRuns(removing(lambda suites, document: document["module_lookups"].pop("checks")), {"checks/test_a.py"}, base=base)
        self.assertIn("`checks/test_a.py`: `checks/suites.json` removes reads from the lists of the entry file", printed)
        self.assertRuns(removing(lambda suites, _: suites["lib"]["entry_lookup_directories"].pop("checks/test_b.py")), {"checks/test_b.py"}, base=base)
        self.assertRuns(removing(lambda suites, document: document["module_lookups"]["src"].append("added")), set(), base=base)

    def test_estimates_additions_and_the_every_suite_patterns_select_nothing_by_themselves(self) -> None:
        changes = {
            "estimate": lambda suites, _: suites["lib"]["entry_durations"].update({"checks/test_a.py": 9.0}),
            "addition to a path list": lambda suites, _: suites["lib"]["entry_paths"]["checks/test_a.py"].append("src/new.py"),
            "addition to the extra reads": lambda suites, _: suites["docs"].update(extra_paths=["guides/**"]),
            "addition to the every-suite patterns": lambda suites, document: document["always"].append("config/other.txt"),
        }
        for label, change in changes.items():
            with self.subTest(change=label):
                printed = self.assertRuns(self.suites_after(change), set())
                self.assertIn("Read by no suite: checks/suites.json", printed)

    def read_suite_list(self) -> tuple[dict, str]:
        """A suite list whose stored lists read the suite list itself, as this repository's do, committed on the
        fixture's first commit."""
        stored = json.loads(json.dumps(RECORDED_SUITES))
        suites = {suite["name"]: suite for suite in stored["suites"]}
        suites["lib"]["paths"].append(self.SUITES)
        suites["lib"]["entry_paths"]["checks/test_a.py"].append(self.SUITES)
        suites["docs"]["paths"].append(self.SUITES)
        return stored, self.commit_on(self.base, {self.SUITES: json.dumps(stored, indent=2) + "\n"})

    def test_a_change_of_estimates_alone_selects_no_entry_file_that_reads_the_suite_list(self) -> None:
        stored, base = self.read_suite_list()
        changes = {
            "one estimate": lambda suites, _: suites["lib"]["entry_durations"].update({"checks/test_a.py": 1.5}),
            "every estimate": lambda suites, _: suites["lib"].update(entry_durations={"checks/test_a.py": 3.0, "checks/test_b.py": 0.4}),
            "an added entry file key": lambda suites, _: suites["docs"].update(entry_durations={"checks/test_docs.py": 2.0}),
            "a removed entry file key": lambda suites, _: suites["lib"]["entry_durations"].pop("checks/test_b.py"),
            "every key removed": lambda suites, _: suites["lib"].pop("entry_durations"),
        }
        for label, change in changes.items():
            with self.subTest(change=label):
                printed = self.assertRuns(self.suites_after(change, stored, base), set(), base=base)
                self.assertNotIn(f"matches `{self.SUITES}`", printed)
                self.assertIn(f"Read by no suite: {self.SUITES}", printed)
        reformatted = self.suites_after(lambda suites, _: suites["lib"]["entry_durations"].update({"checks/test_a.py": 7.0}), stored, base,
                                       indent=None)
        self.assertRuns(reformatted, set(), base=base)

    def test_a_change_of_estimates_with_another_field_selects_the_entry_files_that_read_the_suite_list(self) -> None:
        stored, base = self.read_suite_list()
        readers = {"checks/test_a.py", "checks/test_docs.py"}

        def estimate(suites) -> None:
            suites["lib"]["entry_durations"]["checks/test_a.py"] = 1.5

        changes = {
            "an addition to a path list": (lambda suites, _: suites["lib"]["entry_paths"]["checks/test_b.py"].append("src/new.py"), readers),
            "addition to the every-suite patterns": (lambda suites, document: document["always"].append("config/other.txt"), readers),
            "a command": (lambda suites, _: suites["win"].update(command=["python", "-m", "pytest"]), readers | {"checks/test_win.py"}),
        }
        for label, (change, expected) in changes.items():
            with self.subTest(change=label, estimate=False):
                printed = self.assertRuns(self.suites_after(change, stored, base), expected, base=base)
                self.assertIn(f"docs: run (`{self.SUITES}` matches `{self.SUITES}`", printed)
                self.assertIn(f"`checks/test_a.py`: `{self.SUITES}` matches `{self.SUITES}`", printed)
            with self.subTest(change=label, estimate=True):
                head = self.suites_after(lambda suites, document: (change(suites, document), estimate(suites)), stored, base)
                printed = self.assertRuns(head, expected, base=base)
                self.assertIn(f"docs: run (`{self.SUITES}` matches `{self.SUITES}`", printed)

    def test_a_suite_list_that_is_absent_or_unreadable_at_the_base_counts_as_changed(self) -> None:
        stored, _ = self.read_suite_list()
        for label, before in {"absent": None, "not valid JSON": "{\n", "not a suite list": "{\"suites\": []}\n"}.items():
            with self.subTest(base=label):
                git(self.root, "checkout", "-q", "--detach", self.base)
                if before is None:
                    git(self.root, "rm", "-q", self.SUITES)
                    git(self.root, "commit", "-q", "-m", "remove")
                    base = git(self.root, "rev-parse", "HEAD")
                else:
                    base = self.commit_on(self.base, {self.SUITES: before})
                head = self.commit_on(base, {self.SUITES: json.dumps(stored, indent=2) + "\n"})
                entries, _, printed = self.running(head, base)
                self.assertLessEqual({"checks/test_a.py", "checks/test_docs.py"}, entries, printed)
                self.assertIn(f"docs: run (`{self.SUITES}` matches `{self.SUITES}`", printed)

    def test_two_suite_list_texts_differ_only_in_estimates_when_both_parse_and_differ_in_nothing_else(self) -> None:
        before = json.dumps(RECORDED_SUITES, indent=2) + "\n"
        estimate = json.loads(before)
        estimate["entry_durations_version"] = suite_selection.ENTRY_DURATIONS_VERSION
        estimate["suites"][0]["entry_durations"]["checks/test_a.py"] = 2.0
        after = json.dumps(estimate) + "\n"
        self.assertTrue(suite_selection.differs_in_estimates_only(before, after))
        for label, other in {"indentation": json.dumps(RECORDED_SUITES) + "\n", "line endings": before.replace("\n", "\r\n")}.items():
            with self.subTest(formatting=label):
                self.assertTrue(suite_selection.differs_in_estimates_only(before, other))
        for label, other in {"absent": None, "not valid JSON": "{", "the same text": before}.items():
            with self.subTest(after=label):
                self.assertFalse(suite_selection.differs_in_estimates_only(before, other))
                self.assertFalse(suite_selection.differs_in_estimates_only(other, before))
        estimate["suites"][1]["setups"] = ["node", "lua"]
        self.assertFalse(suite_selection.differs_in_estimates_only(before, json.dumps(estimate)))

    def test_a_change_of_estimates_alone_in_the_working_tree_selects_no_entry_file(self) -> None:
        stored, base = self.read_suite_list()
        git(self.root, "checkout", "-q", "--detach", base)

        def selected() -> str:
            printed = io.StringIO()
            with redirect_stdout(printed):
                code = suite_selection.main(["select", "--root", str(self.root), "--suites", str(self.root / self.SUITES),
                                             "--changed-file", self.SUITES])
            self.assertEqual(code, 0, printed.getvalue())
            return printed.getvalue()

        changed = json.loads(json.dumps(stored))
        changed["suites"][0]["entry_durations"]["checks/test_a.py"] = 4.0
        write(self.root, self.SUITES, json.dumps(changed) + "\n")
        printed = selected()
        self.assertNotIn(f"matches `{self.SUITES}`", printed)
        self.assertIn("docs: skip", printed)
        changed["suites"][1]["command"] = ["node", "--test"]
        write(self.root, self.SUITES, json.dumps(changed) + "\n")
        self.assertIn(f"docs: run (`{self.SUITES}` matches `{self.SUITES}`", selected())
        # A checkout that already holds the change, its line endings converted: the comparison sees no difference.
        committed = (json.dumps(changed, indent=2) + "\n").encode()
        (self.root / self.SUITES).write_bytes(committed)
        git(self.root, "commit", "-q", "-am", "the change")
        (self.root / self.SUITES).write_bytes(committed.replace(b"\n", b"\r\n"))
        self.assertIn(f"docs: run (`{self.SUITES}` matches `{self.SUITES}`", selected())

    def reusing(self, head: str, record: Path) -> tuple[dict, dict]:
        """The running units and the reused units of a pull-request selection of ``head`` with the record."""
        git(self.root, "checkout", "-q", head)
        output = self.root.parent / "outputs.txt"
        output.unlink(missing_ok=True)
        with redirect_stdout(io.StringIO()):
            code = suite_selection.main(["select", "--root", str(self.root), "--suites", str(self.root / self.SUITES), "--base", self.base,
                                         "--head", head, "--compare", "merge-base", "--workflow", self.WORKFLOW, "--results", str(record),
                                         "--runner-label", "linux=ubuntu-latest", "--runner-label", "windows=windows-latest",
                                         "--json-output", str(output)])
        self.assertEqual(code, 0)
        values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
        self.ignore_rules = values["ignore-rules"]
        return json.loads(values["units"]), json.loads(values["reused"])

    def store_all(self, units: dict, record: Path, run: int) -> None:
        needs = self.root.parent / "needs.json"
        needs.write_text(json.dumps({"select": {"result": "success", "outputs": {"units": json.dumps(units), "reused": "{}",
                                                                                   "ignore-rules": self.ignore_rules}}}), encoding="utf-8")
        passed = self.root.parent / f"passed-{run}"
        passed.mkdir()
        (passed / "passed.json").write_text(json.dumps([{"suite": unit["suite"], "entry": entry} for unit in units.values()
                                                        for entry in unit["entries"]]), encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(suite_selection.main(["store", "--needs", str(needs), "--passed", str(passed), "--run-id", str(run),
                                                   "--commit", self.base, "--tree", self.base,
                                                   "--output", str(record)]), 0)

    def test_the_reuse_key_holds_each_unrecorded_input_so_a_later_head_that_changes_one_reuses_no_earlier_pass(self) -> None:
        recording = (self.root / "actions/recording/recording.py").read_text(encoding="utf-8")
        inputs = {
            "the recording step": lambda version: {"actions/recording/recording.py": recording + f"# {version}\n"},
            "a module the recording step loads": lambda version: {"actions/suite-selection/ci_definition.py": f"import json  # {version}\n"},
            "a step with a setup condition": lambda version: {self.WORKFLOW: RECORDED_VALIDATE.replace('"3.13"', f'"3.13.{version}"')},
            "a part of a suite job": lambda version: {self.WORKFLOW: RECORDED_VALIDATE.replace("fetch-depth: 0", f"fetch-depth: {version}")},
            "the workflow's environment": lambda version: {self.WORKFLOW: RECORDED_VALIDATE.replace("permissions: {}\n", f"permissions: {{}}\n\nenv:\n  LEVEL: {version}\n", 1)},
            "the setups of an entry file": lambda version: {self.SUITES: json.dumps(dict(RECORDED_SUITES, suites=[
                dict(suite, entry_setups={"checks/test_b.py": ["lua", f"tool{version}"]}) if suite["name"] == "lib" else suite
                for suite in RECORDED_SUITES["suites"]]), indent=2) + "\n"},
        }
        for number, (label, change) in enumerate(inputs.items(), start=1):
            with self.subTest(input=label):
                record = self.root.parent / f"record-{number}.json"
                first = self.head_after(change(1))
                units, reused = self.reusing(first, record)
                self.assertTrue(units)
                self.assertEqual(reused, {})
                self.store_all(units, record, 100 + number)
                unchanged = self.commit_on(first, {"README.md": f"unread {number}\n"})
                again, reused = self.reusing(unchanged, record)
                self.assertEqual((again, sorted(reused)), ({}, sorted(units)), "a head that changes no input reuses every pass")
                changed = self.commit_on(unchanged, change(2))
                running, reused = self.reusing(changed, record)
                self.assertEqual(reused, {}, f"a later change to {label} reuses no earlier pass")
                self.assertEqual(sorted(entry for unit in running.values() for entry in unit["entries"]),
                                 sorted(entry for unit in units.values() for entry in unit["entries"]))


if __name__ == "__main__":
    unittest.main()
