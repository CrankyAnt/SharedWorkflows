"""What select reuses and store keeps for the later heads of a pull request, on fixture repositories."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from tests.suite_selection_fixtures import force_add, git, write
from tests.suite_selection_heads_support import HeadsFixture
from tests.suite_selection_reuse_support import SUITES, suite_selection


class ReuseTests(HeadsFixture):
    """Later heads of a pull request reuse passed results whose exact key did not change."""

    def first_head_passes(self) -> str:
        first = self.head({"src/feature.py": "feature v2\n"})
        outputs = self.select_head(first)
        self.assertEqual(json.loads(outputs["reused"]), {})
        self.assertEqual(sorted(unit["suite"] for unit in json.loads(outputs["units"]).values()), ["both", "per-entry", "pr-only", "windows"])
        self.assertTrue(self.store(outputs, self.ALL, 9001))
        return first

    def test_a_later_head_reuses_the_passed_results_whose_key_matches_exactly(self) -> None:
        self.first_head_passes()
        later = self.head({"README.md": "a change no suite reads\n"})
        outputs = self.select_head(later)
        self.assertEqual(json.loads(outputs["suites"]), {name: "skip" for name in ("pr-only", "both", "main-only", "per-entry", "windows")})
        self.assertEqual(sorted(json.loads(outputs["reused"]).values()), [9001] * 4)
        self.assertEqual((outputs["shards"], outputs["windows"], json.loads(outputs["units"])), ("[]", "[]", {}))
        _, printed, _ = self.select("--base", self.base, "--head", later, "--compare", "merge-base", "--results", str(self.record), *self.LABELS)
        self.assertIn("pr-only: skip (takes over the passes of 1 entry file from run 9001)", printed)

    def test_a_change_to_any_single_part_of_the_key_makes_the_unit_run(self) -> None:
        first = self.first_head_passes()
        runs = lambda outputs: sorted(name for name, result in json.loads(outputs["suites"]).items() if result == "run")
        git(self.root, "checkout", "-q", first)
        self.assertEqual(runs(self.select_head(self.head({"tests/test_pr.py": "a changed read\n"}))), ["pr-only"], "the content of a read")
        git(self.root, "checkout", "-q", first)
        changed_command = json.loads(json.dumps(SUITES))
        changed_command["suites"][1]["command"] = ["python3", "-m", "unittest", "-v"]
        self.assertEqual(runs(self.select_head(self.head({"suites.json": json.dumps(changed_command)}))), ["both"], "the command")
        git(self.root, "checkout", "-q", first)
        self.assertEqual(runs(self.select_head(first, labels=self.LABELS[:4] + ("--setup-version", "python=3.14"))),
                         ["both", "per-entry", "pr-only", "windows"], "the version a setup pins")
        self.assertEqual(runs(self.select_head(first, labels=self.LABELS[:3] + ("windows=windows-2026",) + self.LABELS[4:])),
                         ["windows"], "the runner label")

    def test_a_moved_pin_of_a_pinned_tool_makes_only_the_units_that_state_it_run(self) -> None:
        pins = self.root.parent / "pins.json"

        def select_pinned(head: str, version: str) -> dict[str, str]:
            pins.write_text(json.dumps({"node": {"version": version}}), encoding="utf-8")
            return self.select_head(head, "--pinned-tool", "node", "--pins", str(pins))

        first = self.head({"src/feature.py": "feature v2\n", "src/other.py": "other v2\n"})
        outputs = select_pinned(first, "24.9.0")
        self.assertTrue(self.store(outputs, self.ALL + [("per-entry", "tests/test_two.py")], 9001))
        later = self.head({"README.md": "a change no suite reads\n"})
        same = select_pinned(later, "24.9.0")
        self.assertEqual((same["shards"], same["windows"]), ("[]", "[]"), "the same pin reuses every passed result")
        moved = select_pinned(later, "24.10.0")
        self.assertEqual([unit["entries"] for unit in json.loads(moved["units"]).values()], [["tests/test_two.py"]],
                         "only the entry file that states node runs again")
        self.assertEqual(sorted(json.loads(moved["reused"]).values()), [9001] * 4)
        self.assertEqual(json.loads(moved["shards"])[0]["tools"], {"node": "24.10.0"})

    def test_an_entry_file_of_a_suite_selected_per_entry_file_is_a_unit_of_its_own(self) -> None:
        self.first_head_passes()
        later = self.head({"src/other.py": "other v2\n"})
        outputs = self.select_head(later)
        self.assertEqual(json.loads(outputs["entries"])["per-entry"], ["tests/test_two.py"])
        self.assertEqual([unit["entries"] for unit in json.loads(outputs["units"]).values()], [["tests/test_two.py"]])

    def test_a_changed_step_of_the_calling_workflow_counts_as_a_read_of_its_suite(self) -> None:
        workflow = ("name: Validate\non: [pull_request]\njobs:\n  select:\n    runs-on: ubuntu-latest\n    steps:\n"
                    "      - run: python suites.py\n        id: select\n"
                    "      - run: python -m unittest tests/test_main.py\n        if: steps.select.outputs.main-only == 'run'\n")
        write(self.root, ".github/workflows/validate.yml", workflow)
        self.base = self.commit("the workflow")
        arguments = ("--workflow", ".github/workflows/validate.yml")
        first = self.head({".github/workflows/validate.yml": workflow.replace("unittest tests", "unittest -v tests")})
        outputs = self.select_head(first, *arguments)
        self.assertEqual(json.loads(outputs["suites"])["main-only"], "run")
        self.assertTrue(self.store(outputs, [("main-only", "tests/test_main.py")], 9002))
        self.assertEqual(json.loads(self.select_head(self.head({"README.md": "unread\n"}), *arguments)["suites"])["main-only"], "skip")
        second = self.head({".github/workflows/validate.yml": workflow.replace("unittest tests", "unittest -v -b tests")})
        self.assertEqual(json.loads(self.select_head(second, *arguments)["suites"])["main-only"], "run")

    IGNORES = {".gitignore": "*.log\n!keep.log\nbuild/\ndist/\n", "docs/.gitignore": "draft-*\n", "docs/page.md": "page\n", "gone.txt": "gone\n",
               "old.log": "tracked although ignored\n", "keep.log": "kept\n"}
    # Each change of the ignore files above, None for a file that it deletes, and whether it can reveal or hide a file.
    IGNORE_CHANGES = {
        "a pattern added at the end": ({".gitignore": "*.log\n!keep.log\nbuild/\ndist/\nout/\n"}, False),
        "a pattern added before the others": ({".gitignore": "out/\n*.log\n!keep.log\nbuild/\ndist/\n"}, False),
        "a comment and an empty line": ({".gitignore": "# logs\n*.log\n!keep.log\n\nbuild/\ndist/\n"}, False),
        "a new nested file": ({"src/.gitignore": "*.tmp\n"}, False),
        "a nested pattern that matches a name of another folder": ({"docs/.gitignore": "draft-*\nfeature.py\n"}, False),
        "a pattern removed": ({".gitignore": "*.log\n!keep.log\nbuild/\n"}, True),
        "a pattern replaced": ({".gitignore": "*.log\n!keep.log\nbuild/\nout/\n"}, True),
        "an ignore file removed": ({"docs/.gitignore": None}, True),
        "a negation removed": ({".gitignore": "*.log\nbuild/\ndist/\n"}, True),
        "a negation added": ({".gitignore": "*.log\n!keep.log\nbuild/\ndist/\n!dist/\n"}, True),
        "patterns in another order": ({".gitignore": "!keep.log\n*.log\nbuild/\ndist/\n"}, True),
        "a pattern after a negation that hides its file again": ({".gitignore": "*.log\n!keep.log\nbuild/\ndist/\nkeep.*\n"}, True),
        "a pattern that matches a tracked file": ({".gitignore": "*.log\n!keep.log\nbuild/\ndist/\nother.py\n"}, True),
        "a pattern that matches a tracked folder": ({".gitignore": "*.log\n!keep.log\nbuild/\ndist/\ndocs/\n"}, True),
        "a pattern that matches a tracked folder in another case": ({".gitignore": "*.log\n!keep.log\nbuild/\ndist/\nDOCS/\n"}, True),
        "a nested pattern that matches a tracked file": ({"src/.gitignore": "/other.py\n"}, True),
        "a pattern that matches a file which the change deletes": ({".gitignore": "*.log\n!keep.log\nbuild/\ndist/\ngone.txt\n", "gone.txt": None}, True),
        "a tracked file added that the rules match": ({"new.log": "forced\n"}, True),
        "a tracked file deleted that the rules match": ({"old.log": None}, False),
    }

    def ignoring_base(self) -> None:
        """Start from the ignore files and tracked files of ``IGNORES``."""
        git(self.root, "checkout", "-q", self.base)
        force_add(self.root, self.IGNORES)
        self.base = self.head({})

    def ignore_change(self, files: dict[str, str | None]) -> str:
        force_add(self.root, {path: text for path, text in files.items() if text is not None})
        for path in (path for path, text in files.items() if text is None):
            git(self.root, "rm", "-q", path)
        return self.head({})

    def test_the_selection_and_the_takeover_of_a_pass_judge_every_change_of_the_ignore_rules_alike(self) -> None:
        self.ignoring_base()
        every = ["both", "main-only", "per-entry", "pr-only", "windows"]
        first = self.first_head_passes()
        for label, (change, affects) in self.IGNORE_CHANGES.items():
            with self.subTest(change=label):
                git(self.root, "checkout", "-q", first)
                later = self.ignore_change(change)
                alone, _, _ = self.select("--base", first, "--head", later, "--compare", "direct", *self.LABELS)
                self.assertEqual(every if affects else [], self.runs(alone), "what the change selects")
                since_base = self.select_head(later)
                self.assertEqual(every if affects else [], self.runs(since_base), "what runs after the takeover")
                self.assertEqual([] if affects else [9001] * 4, list(json.loads(since_base["reused"]).values()), "what it takes over")

    def test_the_passes_under_a_changed_ignore_file_are_taken_over_while_that_file_stays(self) -> None:
        self.ignoring_base()
        everything = [*self.ALL, ("main-only", "tests/test_main.py"), ("per-entry", "tests/test_two.py")]
        for label in ("a pattern removed", "a tracked file added that the rules match"):
            with self.subTest(change=label):
                self.record.unlink(missing_ok=True)
                git(self.root, "checkout", "-q", self.base)
                self.assertTrue(self.store(self.select_head(self.ignore_change(self.IGNORE_CHANGES[label][0])), everything, 9050))
                outputs = self.select_head(self.head({"README.md": "a change no suite reads\n"}))
                self.assertEqual([], self.runs(outputs))
                self.assertEqual([9050] * 6, list(json.loads(outputs["reused"]).values()))

    def test_the_key_holds_the_names_that_carry_a_module_lookup_in_each_lookup_directory(self) -> None:
        suites = json.loads(json.dumps(SUITES))
        suites["suites"][0]["lookup_directories"] = ["src"]
        suites["module_lookups"] = {"src": ["helper"]}
        git(self.root, "checkout", "-q", self.base)
        self.base = self.commit("module lookups", {"suites.json": json.dumps(suites)})
        self.first_head_passes()
        first = git(self.root, "rev-parse", "HEAD")
        reused = lambda outputs: sorted(unit for unit in json.loads(outputs["suites"]) if json.loads(outputs["suites"])[unit] == "skip")
        self.assertIn("pr-only", reused(self.select_head(self.head({"src/notes.txt": "no module name\n"}))))
        git(self.root, "checkout", "-q", first)
        outputs = self.select_head(self.head({"src/helper.py": "a module that the suite looks up\n"}))
        self.assertEqual("run", json.loads(outputs["suites"])["pr-only"], "a new module under a lookup name reuses no result")

    def test_a_re_run_reuses_no_earlier_result(self) -> None:
        self.first_head_passes()
        later = self.head({"README.md": "unread\n"})
        outputs = self.select_head(later, "--run-attempt", "2")
        self.assertEqual(json.loads(outputs["reused"]), {})
        self.assertEqual(sorted(name for name, result in json.loads(outputs["suites"]).items() if result == "run"),
                         ["both", "per-entry", "pr-only", "windows"])

    def test_the_store_reads_the_selection_from_the_job_that_the_caller_names(self) -> None:
        outputs = self.select_head(self.head({"src/feature.py": "feature v2\n"}))
        self.assertTrue(self.store(outputs, self.ALL, 9020, job="suite-selection"), "the pipeline's selection job carries the part's name")
        self.assertEqual(len(json.loads(self.record.read_text(encoding="utf-8"))["passed"]), 4)
        self.record.unlink()
        needs = self.root.parent / "needs.json"
        needs.write_text(json.dumps({"select": {"result": "success", "outputs": outputs}}), encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            suite_selection.main(["store", "--needs", str(needs), "--selection-job", "suite-selection", "--passed", str(self.root.parent / "passed-9020"),
                                  "--run-id", "9021", "--commit", self.base, "--tree", self.base, "--output", str(self.record)])
        self.assertFalse(self.record.exists(), "a needs context without the named job stores nothing")

    def test_only_passed_units_are_stored_and_a_failed_selection_stores_nothing(self) -> None:
        first = self.head({"src/feature.py": "feature v2\n"})
        outputs = self.select_head(first)
        self.assertTrue(self.store(outputs, [("pr-only", "tests/test_pr.py"), ("per-entry", "tests/test_one.py")], 9003))
        stored = json.loads(self.record.read_text(encoding="utf-8"))["passed"]
        units = json.loads(outputs["units"])
        self.assertEqual(sorted(units[key]["suite"] for key in stored), ["per-entry", "pr-only"])
        later = self.select_head(self.head({"README.md": "unread\n"}))
        self.assertEqual(sorted(name for name, result in json.loads(later["suites"]).items() if result == "run"), ["both", "windows"])
        self.assertTrue(self.store(later, [("both", "tests/test_both.py")], 9004))
        carried = json.loads(self.record.read_text(encoding="utf-8"))["passed"]
        self.assertEqual(sorted(carried.values()), [9003, 9003, 9004], "the reused results stay with the run they passed in")
        self.record.unlink()
        self.assertFalse(self.store(outputs, self.ALL, 9005, result="failure"))
        self.assertFalse(self.record.exists())

    def test_a_failed_plan_job_with_a_written_plan_and_passed_selection_stores_pull_request_results(self) -> None:
        first = self.head({"src/feature.py": "feature v2\n"})
        outputs = self.select_head(first)
        self.assertTrue(self.store(outputs, [("pr-only", "tests/test_pr.py")], 9070))
        later = self.select_head(self.head({"README.md": "unread\n"}))
        with_plan = {**later, "plan": '{"parts":{}}', "selection": "success"}
        self.record.unlink()
        self.assertTrue(self.store(with_plan, [("both", "tests/test_both.py")], 9071, result="failure", job="plan"))
        carried = json.loads(self.record.read_text(encoding="utf-8"))["passed"]
        self.assertEqual([9070, 9071], sorted(carried.values()), "keeps both reused and newly passed units after a failed light check")
        for bad_outputs, label in (
            ({**later, "plan": "", "selection": "success"}, "an empty plan output stores nothing"),
            ({**later, "plan": '{"parts":{}}', "selection": "failure"}, "a failed selection stores nothing"),
            ({**later, "plan": '{"parts":{}}'}, "a missing selection outcome stores nothing"),
        ):
            with self.subTest(case=label):
                self.record.unlink(missing_ok=True)
                self.assertFalse(self.store(bad_outputs, [("both", "tests/test_both.py")], 9072, result="failure", job="plan"), label)
                self.assertFalse(self.record.exists(), label)

    def test_a_pass_with_neither_a_key_nor_the_name_of_a_check_without_one_stores_nothing_and_fails(self) -> None:
        needs, passed = self.root.parent / "needs.json", self.root.parent / "passed"
        (passed / "job").mkdir(parents=True)
        (passed / "job" / "passed.json").write_text(json.dumps([{"suite": "both", "entry": "tests/test_both.py"}]), encoding="utf-8")
        unit = {"suite": "both", "entries": ["tests/test_both.py"]}
        for case, outputs in {"a pass taken over": {"units": "{}", "reused": json.dumps({"unknown": 9001})},
                              "a unit that ran": {"units": json.dumps({"unknown": unit}), "reused": "{}"}}.items():
            for extra in ((), ("--default-branch",)):
                with self.subTest(case=case, extra=extra):
                    needs.write_text(json.dumps({"select": {"result": "success", "outputs": outputs}}), encoding="utf-8")
                    errors = io.StringIO()
                    with redirect_stdout(io.StringIO()), redirect_stderr(errors):
                        code = suite_selection.main(["store", "--needs", str(needs), "--passed", str(passed), "--run-id", "9080", "--commit", "1" * 40,
                                                     "--tree", "2" * 40, "--selection-job", "select", "--output", str(self.record), *extra])
                    self.assertEqual(2, code)
                    self.assertIn("'unknown'", errors.getvalue())
                    self.assertFalse(self.record.exists())

    def test_a_suite_split_over_jobs_is_stored_only_when_every_entry_file_passed(self) -> None:
        both = json.loads(json.dumps(SUITES))
        both["suites"][0]["entries"] = ["tests/test_pr.py", "tests/test_main.py"]
        first = self.head({"suites.json": json.dumps(both), "src/feature.py": "feature v2\n"})
        outputs = self.select_head(first)
        self.assertTrue(self.store(outputs, [("pr-only", "tests/test_pr.py")], 9006))
        units = json.loads(outputs["units"])
        self.assertNotIn("pr-only", [units[key]["suite"] for key in json.loads(self.record.read_text(encoding="utf-8"))["passed"]])

    def test_adding_a_module_lookup_name_leaves_the_keys_of_units_that_did_not_look_it_up_unchanged(self) -> None:
        suites = json.loads(json.dumps(SUITES))
        suites["suites"][0]["lookup_directories"] = ["src"]
        suites["suites"][0]["module_lookups"] = {"src": ["alpha"]}
        suites["suites"][3]["lookup_directories"] = ["src"]
        suites["suites"][3]["entry_lookup_directories"] = {"tests/test_one.py": ["src"], "tests/test_two.py": ["src"]}
        suites["suites"][3]["module_lookups"] = {"src": ["alpha"]}
        suites["suites"][3]["entry_module_lookups"] = {"tests/test_one.py": {"src": ["alpha"]}, "tests/test_two.py": {}}
        suites["module_lookups"] = {"src": ["alpha"]}
        git(self.root, "checkout", "-q", self.base)
        self.base = self.commit("per-unit module lookups", {"suites.json": json.dumps(suites, indent=2) + "\n"})

        first = self.head({"src/feature.py": "feature v2\n", "src/other.py": "other v2\n"})
        first_outputs = self.select_head(first)
        self.assertTrue(self.store(first_outputs, self.ALL + [("per-entry", "tests/test_two.py")], 9060))

        # Add "beta" to top-level module_lookups["src"] and only to tests/test_two.py's entry_module_lookups.
        updated = json.loads(json.dumps(suites))
        updated["module_lookups"]["src"] = ["alpha", "beta"]
        updated["suites"][3]["module_lookups"]["src"] = ["alpha", "beta"]
        updated["suites"][3]["entry_module_lookups"]["tests/test_two.py"] = {"src": ["beta"]}
        later = self.head({"suites.json": json.dumps(updated, indent=2) + "\n"})
        later_outputs = self.select_head(later)
        self.assertEqual(["per-entry"], self.runs(later_outputs), "units that did not look up beta keep their reuse keys")
        self.assertEqual(["tests/test_two.py"], json.loads(later_outputs["entries"])["per-entry"])
        self.assertEqual([9060] * 4, sorted(json.loads(later_outputs["reused"]).values()))

        # Adding src/beta.py affects only tests/test_two.py, not pr-only or tests/test_one.py.
        with_beta = self.head({"src/beta.py": "beta module\n"})
        beta_outputs = self.select_head(with_beta)
        self.assertEqual(["per-entry"], self.runs(beta_outputs))
        self.assertEqual(["tests/test_two.py"], json.loads(beta_outputs["entries"])["per-entry"])


if __name__ == "__main__":
    unittest.main()
