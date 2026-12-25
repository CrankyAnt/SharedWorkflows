"""Suite selection on the unrecorded inputs in the workflow of the suite jobs and in the recording step's files, in a
repository laid out as this one and in a consumer."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tests.suite_selection_fixtures import git, write
from tests.suite_selection_unrecorded_support import LINUX_UNITS, RECORDED_VALIDATE, UnrecordedFixture, suite_selection


class UnrecordedWorkflowTests(UnrecordedFixture):
    """What a change to the workflow that holds the suite jobs or to the recording step's files selects."""

    def test_a_changed_step_whose_condition_names_setups_runs_the_entry_files_that_state_them_in_both_jobs(self) -> None:
        python = self.workflow_after('python-version: "3.13"', 'python-version: "3.14"')
        printed = self.assertRuns(python, {"checks/test_a.py", "checks/test_b.py", "checks/test_selection.py"})
        self.assertIn("lib: run (`checks/test_a.py`: `.github/workflows/validate.yml` changed its step in `.github/workflows/validate.yml`", printed)
        self.assertRuns(self.workflow_after("lua5.4", "lua5.4 luarocks"), {"checks/test_b.py"})
        self.assertRuns(self.workflow_after("exec --setup tools -- true", "exec --setup tools -- true --quiet"), {"checks/test_docs.py"})
        self.assertRuns(self.workflow_after('dotnet-version: "10.0"', 'dotnet-version: "10.0.1"'), {"checks/test_win.py"})

    def test_a_changed_step_whose_condition_requires_a_tool_runs_the_entry_files_whose_setups_name_it(self) -> None:
        before = "      - if: contains(matrix.shard.setups, 'python')\n"
        step = "      - if: %s\n        run: install one\n"
        for condition, runs in (("matrix.shard.tools.lua", {"checks/test_b.py"}), ("matrix.shard.tools.lua || github.actor == 'bot'", LINUX_UNITS)):
            with self.subTest(condition=condition):
                texts = [RECORDED_VALIDATE.replace(before, step % condition + before, 1).replace("install one", run) for run in ("install one", "install two")]
                base = self.head_after({self.WORKFLOW: texts[0]})
                self.assertRuns(self.commit_on(base, {self.WORKFLOW: texts[1]}), runs, base=base)

    def test_a_changed_step_whose_condition_names_the_python_language_step_starts_it_and_no_unit(self) -> None:
        head = self.workflow_after("uses: $/actions/python-language-step\n",
                                   "uses: $/actions/python-language-step\n        with:\n          strict: \"true\"\n")
        self.assertRuns(head, set(), language="run")
        changed_action = self.head_after({"actions/python-language-step/action.yml":
                                          "runs:\n  using: composite\n  steps:\n    - shell: bash\n      run: ruff check --fix\n"})
        self.assertRuns(changed_action, set(), language="run")

    def test_a_changed_part_of_a_suite_job_runs_every_entry_file_of_that_job(self) -> None:
        changes = {
            "runner": ("runs-on: ubuntu-latest", "runs-on: ubuntu-24.04"),
            "checkout": ("fetch-depth: 0", "fetch-depth: 1"),
            "job condition": ("if: needs.select.outputs.shards != '[]'", "if: needs.select.outputs.shards != '[]' && github.actor != 'bot'"),
            "time limit": ("    strategy:\n      matrix:\n        shard:", "    timeout-minutes: 20\n    strategy:\n      matrix:\n        shard:"),
            "entry-file step": ("xargs -P 2", "xargs -P 4"),
            "start": ('recording.py" start', 'recording.py" start --verbose'),
            "check step": ("        with:\n          check: \"true\"\n      - name: Run the Python", "        with:\n          check: \"true\"\n          suites: x\n      - name: Run the Python"),
        }
        for label, (old, new) in changes.items():
            with self.subTest(change=label):
                printed = self.assertRuns(self.workflow_after(old, new), LINUX_UNITS)
                self.assertNotIn("win: run", printed)
        self.assertRuns(self.workflow_after("runs-on: windows-latest", "runs-on: windows-2025"), {"checks/test_win.py"})
        self.assertRuns(self.workflow_after("SETUPS: ${{", "LEVEL: one\n      SETUPS: ${{"), {"checks/test_win.py"})

    def test_a_changed_permissions_env_or_defaults_of_the_workflow_runs_every_entry_file_of_its_suite_jobs(self) -> None:
        everything = LINUX_UNITS | {"checks/test_win.py"}
        self.assertRuns(self.workflow_after("permissions: {}\n", "permissions:\n  contents: read\n"), everything)
        self.assertRuns(self.workflow_after("permissions: {}\n", "permissions: {}\n\nenv:\n  LEVEL: one\n"), everything)
        self.assertRuns(self.workflow_after("permissions: {}\n", "permissions: {}\n\ndefaults:\n  run:\n    shell: bash\n"), everything)

    def test_a_changed_recording_step_or_a_module_it_loads_runs_every_entry_file_of_the_jobs_that_use_it(self) -> None:
        everything = LINUX_UNITS | {"checks/test_win.py"}
        for path in ("actions/recording/recording.py", "actions/recording/action.yml",
                     "actions/suite-selection/suite_selection.py", "actions/suite-selection/ci_definition.py",
                     "actions/suite-selection/apply_rules.py"):
            with self.subTest(file=path):
                text = (self.root / path).read_text(encoding="utf-8")
                printed = self.assertRuns(self.head_after({path: text + "# changed\n"}), everything)
                self.assertIn(f"`{path}` changed the recording step's file", printed)
        for path, runs in (("actions/recording/etw-consumer/build/EtwConsumer.dll", {"checks/test_win.py"}),
                           ("actions/recording/etw_recording.py", {"checks/test_win.py"}), ("actions/recording/strace_recording.py", LINUX_UNITS),
                           ("actions/recording/etw-consumer/Program.cs", set()), ("actions/recording/digests.py", set())):
            with self.subTest(file=path):
                self.assertRuns(self.head_after({path: "changed\n"}), runs)

    def test_a_language_step_names_every_changed_file_of_its_step(self) -> None:
        step, action = "uses: $/actions/python-language-step\n", "actions/python-language-step/action.yml"
        head = self.head_after({self.WORKFLOW: RECORDED_VALIDATE.replace(step, step + "        with:\n          strict: \"true\"\n"),
                                action: "runs:\n  using: composite\n  steps:\n    - shell: bash\n      run: ruff check --fix\n"})
        decisions = self.root.parent / "decisions.json"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(0, suite_selection.main([
                "select", "--root", str(self.root), "--suites", str(self.root / self.SUITES), "--base", self.base, "--head", head, "--compare", "direct",
                "--workflow", self.WORKFLOW, "--language-step", "python", "--unit-decisions", str(decisions)]))
        causes = json.loads(decisions.read_text(encoding="utf-8"))["language-steps"]["python"]["causes"]
        self.assertEqual([self.WORKFLOW, action], sorted(cause["file"] for cause in causes))

    def test_on_concurrency_names_and_comments_select_nothing(self) -> None:
        changes = {
            "on": ("on:\n  pull_request:\n", "on:\n  pull_request:\n  push:\n    branches: [main]\n"),
            "concurrency": ("cancel-in-progress: true", "cancel-in-progress: false"),
            "workflow name": ("name: Validate\n", "name: Validation\n"),
            "job name": ("name: shard ${{ matrix.shard.shard }}", "name: linux ${{ matrix.shard.shard }}"),
            "step name": ("name: Install Lua", "name: Install the Lua interpreter"),
            "comment in a script": ("# two at a time", "# two entry files at a time"),
            "comment in the workflow": ("  linux:\n", "  # The Linux shards.\n  linux:\n"),
        }
        for label, (old, new) in changes.items():
            with self.subTest(change=label):
                self.assertRuns(self.workflow_after(old, new), set())

    def test_the_selection_and_verdict_machinery_selects_only_the_entry_files_that_read_it(self) -> None:
        changes = {
            "a module the recording step does not load": {"actions/suite-selection/report.py": "import os\n"},
            "a module the suite selection imports inside a function the recording step does not call": {"actions/suite-selection/reuse.py": "import os\n"},
            "the suite-selection workflow": {".github/workflows/suite-selection.yml": (self.root / ".github/workflows/suite-selection.yml").read_text(encoding="utf-8") + "# changed\n"},
            "the select job": {self.WORKFLOW: RECORDED_VALIDATE.replace("language-steps: python", "language-steps: python lua")},
            "the validation job": {self.WORKFLOW: RECORDED_VALIDATE.replace("needs: [select, linux, windows]", "needs: [select, windows, linux]")},
            "a step that stores results": {self.WORKFLOW: RECORDED_VALIDATE.replace("echo passed >", "echo passed >>")},
        }
        readers = {"a module the recording step does not load": {"checks/test_selection.py"}, "the suite-selection workflow": {"checks/test_selection.py"},
                   "a module the suite selection imports inside a function the recording step does not call": {"checks/test_selection.py"}}
        for label, files in changes.items():
            with self.subTest(change=label):
                self.assertRuns(self.head_after(files), readers.get(label, set()))

    def test_a_list_of_changed_files_compares_the_working_tree_with_head(self) -> None:
        git(self.root, "checkout", "-q", "main")
        write(self.root, self.WORKFLOW, RECORDED_VALIDATE.replace("lua5.4", "lua5.4 luarocks"))
        printed = io.StringIO()
        with redirect_stdout(printed):
            code = suite_selection.main(["select", "--root", str(self.root), "--suites", str(self.root / self.SUITES),
                                         "--changed-file", self.WORKFLOW, "--workflow", self.WORKFLOW])
        self.assertEqual(code, 0)
        self.assertIn("lib: run (`checks/test_b.py`: `.github/workflows/validate.yml` changed its step in `.github/workflows/validate.yml`; entries: `checks/test_b.py`)", printed.getvalue())


CONSUMER_CALLER = """\
name: Validation

on:
  pull_request:

permissions: {}

concurrency:
  group: validation-${{ github.ref }}

jobs:
  select:
    permissions:
      contents: read
    uses: CrankyAnt/SharedWorkflows/.github/workflows/suite-selection.yml@v1
    with:
      suites: .github/suites.json
  tests:
    needs: select
    permissions:
      contents: read
    uses: $/.github/workflows/tests.yml
    with:
      suites: ${{ needs.select.outputs.suites }}
  validation:
    needs: [select, tests]
    if: always()
    uses: CrankyAnt/SharedWorkflows/.github/workflows/suite-verdict.yml@v1
    with:
      needs: ${{ toJSON(needs) }}
"""

CONSUMER_TESTS = """\
name: Tests

on:
  workflow_call:
    inputs:
      suites:
        type: string
        required: true

permissions: {}

jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo build
  unit:
    needs: build
    if: fromJSON(inputs.suites).unit == 'run' || fromJSON(inputs.suites).lint == 'run'
    runs-on: ubuntu-latest
    steps:
      - id: recording
        uses: CrankyAnt/SharedWorkflows/actions/recording@v1
      - name: Run the entry files of unit
        if: fromJSON(inputs.suites).unit == 'run'
        run: python3 "$RECORDING/recording.py" exec --entry checks/test_unit.py --suite unit -- python3 checks/test_unit.py
      - name: Run the entry files of lint
        if: fromJSON(inputs.suites).lint == 'run'
        run: python3 "$RECORDING/recording.py" exec --entry checks/test_lint.py --suite lint -- python3 checks/test_lint.py
      - name: Check the recording
        if: ${{ !cancelled() }}
        uses: CrankyAnt/SharedWorkflows/actions/recording@v1
        with:
          check: "true"
  other:
    if: fromJSON(inputs.suites).other == 'run'
    runs-on: ubuntu-latest
    steps:
      - id: recording
        uses: CrankyAnt/SharedWorkflows/actions/recording@v1
      - name: Run the entry files of other
        run: python3 "$RECORDING/recording.py" exec --entry checks/test_other.py --suite other -- python3 checks/test_other.py
"""

CONSUMER_SUITES = {"always": [], "suites": [
    {"name": name, "entries": [f"checks/test_{name}.py"], "command": ["python3"], "setups": ["python"], "paths": [f"checks/test_{name}.py"]}
    for name in ("unit", "lint", "other")]}


class ConsumerUnrecordedInputTests(UnrecordedFixture):
    """The same rules in a consumer: the validation caller, a job above the suite jobs, and suite jobs gated on suites."""

    WORKFLOW = ".github/workflows/validation.yml"
    SUITES = ".github/suites.json"

    @classmethod
    def layout(cls, root: Path) -> None:
        write(root, cls.WORKFLOW, CONSUMER_CALLER)
        write(root, ".github/workflows/tests.yml", CONSUMER_TESTS)
        write(root, cls.SUITES, json.dumps(CONSUMER_SUITES, indent=2) + "\n")
        for name in ("unit", "lint", "other"):
            write(root, f"checks/test_{name}.py", name + "\n")

    def running(self, head: str, base: str | None = None) -> tuple[set[str], dict[str, str], str]:
        entries, _, printed = super().running(head, base)
        return entries, {"python": "skip"}, printed

    def caller_after(self, old: str, new: str) -> str:
        self.assertIn(old, CONSUMER_CALLER)
        return self.head_after({self.WORKFLOW: CONSUMER_CALLER.replace(old, new, 1)})

    def called_after(self, old: str, new: str) -> str:
        self.assertIn(old, CONSUMER_TESTS)
        return self.head_after({".github/workflows/tests.yml": CONSUMER_TESTS.replace(old, new, 1)})

    EVERY = {"checks/test_unit.py", "checks/test_lint.py", "checks/test_other.py"}
    GATED = {"checks/test_unit.py", "checks/test_lint.py"}

    def test_a_changed_part_of_a_suite_job_runs_every_unit_its_gate_names(self) -> None:
        printed = self.assertRuns(self.called_after("    runs-on: ubuntu-latest\n    steps:\n      - id: recording",
                                                   "    runs-on: ubuntu-24.04\n    steps:\n      - id: recording"), self.GATED)
        self.assertIn("unit: run (`.github/workflows/tests.yml` changed the job `unit` of `.github/workflows/tests.yml`)", printed)
        self.assertRuns(self.called_after("if: ${{ !cancelled() }}", "if: ${{ always() }}"), self.GATED)
        self.assertRuns(self.called_after("--suite unit -- python3 checks/test_unit.py", "--suite unit -- python3 -X dev checks/test_unit.py"),
                        {"checks/test_unit.py"})

    def test_a_changed_job_above_a_suite_job_or_permissions_runs_every_unit_below_it(self) -> None:
        self.assertRuns(self.called_after("run: echo build", "run: echo build --release"), self.GATED)
        self.assertRuns(self.caller_after("suites: ${{ needs.select.outputs.suites }}",
                                          "suites: ${{ needs.select.outputs.suites }}\n      entries: ${{ needs.select.outputs.entries }}"), self.EVERY)
        self.assertRuns(self.caller_after("    permissions:\n      contents: read\n    uses: $/",
                                          "    permissions:\n      contents: read\n      actions: read\n    uses: $/"), self.EVERY)
        self.assertRuns(self.caller_after("permissions: {}\n", "permissions:\n  contents: read\n"), self.EVERY)
        self.assertRuns(self.called_after("permissions: {}\n", "permissions: {}\n\nenv:\n  LEVEL: one\n"), self.EVERY)

    def test_on_concurrency_and_the_select_and_validation_jobs_of_the_caller_select_nothing(self) -> None:
        self.assertRuns(self.caller_after("group: validation-${{ github.ref }}", "group: validation-${{ github.head_ref }}"), set())
        self.assertRuns(self.caller_after("on:\n  pull_request:\n", "on:\n  pull_request:\n  push:\n"), set())
        self.assertRuns(self.caller_after("suites: .github/suites.json", "suites: .github/suites.json\n      language-steps: python"), set())
        self.assertRuns(self.caller_after("    if: always()\n", "    if: ${{ always() }}\n"), set())
        self.assertRuns(self.called_after("required: true", "required: true\n        description: The selection."), set())

    def test_a_job_that_runs_select_in_a_step_or_through_a_local_workflow_is_no_job_above(self) -> None:
        local = CONSUMER_CALLER.replace("uses: CrankyAnt/SharedWorkflows/.github/workflows/suite-selection.yml@v1", "uses: $/.github/workflows/select.yml")
        layouts = {
            "a local workflow that runs select": ({self.WORKFLOW: local, ".github/workflows/select.yml": (
                "on:\n  workflow_call:\njobs:\n  select:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - run: python3 actions/suite-selection/suite_selection.py select --root .\n")},
                ("suites: .github/suites.json", "suites: .github/suites.json\n      language-steps: python")),
            "a step that runs select": ({self.WORKFLOW: CONSUMER_CALLER.replace(
                "    uses: CrankyAnt/SharedWorkflows/.github/workflows/suite-selection.yml@v1\n    with:\n      suites: .github/suites.json\n",
                "    runs-on: ubuntu-latest\n    steps:\n      - run: python3 \"$RESOURCE_PATH/suite_selection.py\" select --root .\n")},
                ("runs-on: ubuntu-latest", "runs-on: ubuntu-24.04")),
        }
        for label, (files, (old, new)) in layouts.items():
            with self.subTest(layout=label):
                laid_out = self.head_after(files)
                changed = self.commit_on(laid_out, {self.WORKFLOW: files[self.WORKFLOW].replace(old, new, 1)})
                self.assertRuns(changed, set(), base=laid_out)


if __name__ == "__main__":
    unittest.main()
