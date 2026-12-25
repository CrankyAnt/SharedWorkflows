"""The fixture repository of the tests that select on unrecorded inputs."""

from __future__ import annotations

import io
import json
import shutil
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tests import temporary_support
from tests.suite_selection_fixtures import git, write

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "actions" / "suite-selection"))

import suite_selection  # noqa: E402

RECORDED_VALIDATE = """\
name: Validate

on:
  pull_request:

permissions: {}

concurrency:
  group: validate-${{ github.ref }}
  cancel-in-progress: true

jobs:
  select:
    permissions:
      contents: read
    uses: $/.github/workflows/suite-selection.yml
    with:
      suites: checks/suites.json
      language-steps: python

  linux:
    needs: select
    if: needs.select.outputs.shards != '[]'
    name: shard ${{ matrix.shard.shard }}
    runs-on: ubuntu-latest
    permissions:
      contents: read
    strategy:
      matrix:
        shard: ${{ fromJSON(needs.select.outputs.shards) }}
    steps:
      - uses: actions/checkout@0000000000000000000000000000000000000000 # v1.0.0
        with:
          fetch-depth: 0
      - if: contains(matrix.shard.setups, 'python')
        uses: actions/setup-python@0000000000000000000000000000000000000000 # v1.0.0
        with:
          python-version: "3.13"
      - name: Install Lua
        if: contains(matrix.shard.setups, 'lua')
        run: sudo apt-get install -y lua5.4
      - id: recording
        uses: $/actions/recording
      - name: Start the recording
        id: start
        run: python3 "$RECORDING/recording.py" start
      - name: Install the pinned tools
        if: contains(matrix.shard.setups, 'actionlint') || contains(matrix.shard.setups, 'node')
        run: python3 "$RECORDING/recording.py" exec --setup tools -- true
      - name: Run the entry files
        run: |
          # two at a time
          jq -c '.entries[]' <<<"$SHARD" | xargs -P 2 -n 1 python3 "$RECORDING/recording.py" exec --entry
      - name: Check the recording
        id: check
        if: ${{ !cancelled() && steps.start.outcome == 'success' }}
        uses: $/actions/recording
        with:
          check: "true"
      - name: Run the Python language step
        if: ${{ !cancelled() && fromJSON(needs.select.outputs.language-steps).python == 'run' }}
        uses: $/actions/python-language-step
      - name: List the entry files that passed
        if: ${{ !cancelled() && steps.check.outcome == 'success' }}
        run: echo passed > "$RUNNER_TEMP/passed.json"

  windows:
    needs: select
    if: needs.select.outputs.windows != ''
    runs-on: windows-latest
    permissions:
      contents: read
    env:
      SETUPS: ${{ toJSON(fromJSON(needs.select.outputs.windows).setups) }}
    steps:
      - uses: actions/checkout@0000000000000000000000000000000000000000 # v1.0.0
      - if: contains(fromJSON(env.SETUPS), 'dotnet')
        uses: actions/setup-dotnet@0000000000000000000000000000000000000000 # v1.0.0
        with:
          dotnet-version: "10.0"
      - id: recording
        uses: $/actions/recording
      - name: Run the entry files
        shell: pwsh
        run: python "$env:RECORDING\\recording.py" exec --entry checks/test_win.py
      - name: Check the recording
        if: ${{ !cancelled() }}
        uses: $/actions/recording
        with:
          check: "true"

  validation:
    needs: [select, linux, windows]
    if: always()
    permissions:
      contents: read
    uses: $/.github/workflows/suite-verdict.yml
    with:
      needs: ${{ toJSON(needs) }}
"""

RECORDED_SUITES = {
    "always": ["config/everything.txt"],
    "suites": [
        {"name": "lib", "entries": ["checks/test_a.py", "checks/test_b.py"], "command": ["python3", "-m", "unittest", "-v"],
         "setups": ["python"], "entry_setups": {"checks/test_b.py": ["lua"]}, "entry_durations": {"checks/test_a.py": 1.0, "checks/test_b.py": 1.0},
         "entry_selection": True, "paths": ["checks/test_a.py", "checks/test_b.py", "src/a.py", "src/b.py"],
         "entry_paths": {"checks/test_a.py": ["checks/test_a.py", "src/a.py"], "checks/test_b.py": ["checks/test_b.py", "src/b.py"]},
         "entry_extra_paths": {"checks/test_a.py": ["data/a.txt"]}},
        {"name": "docs", "entries": ["checks/test_docs.py"], "command": ["node"], "setups": ["node"], "paths": ["checks/test_docs.py", "docs/**"]},
        {"name": "selection", "entries": ["checks/test_selection.py"], "command": ["python3", "-m", "unittest", "-v"], "setups": ["python"],
         "paths": ["checks/test_selection.py", ".github/workflows/suite-selection.yml", "actions/suite-selection/report.py",
                   "actions/suite-selection/reuse.py"]},
        {"name": "win", "os": "windows", "entries": ["checks/test_win.py"], "command": ["python", "-m", "unittest", "-v"],
         "setups": ["python", "dotnet"], "paths": ["checks/test_win.py"]},
    ],
}

LINUX_UNITS = {"checks/test_a.py", "checks/test_b.py", "checks/test_docs.py", "checks/test_selection.py"}


class UnrecordedFixture(unittest.TestCase):
    """A fixture repository laid out as this one: the shards and the Windows job in the calling workflow, with the
    recording step and the suite selection in the tree."""

    WORKFLOW = ".github/workflows/validate.yml"
    SUITES = "checks/suites.json"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if cls is UnrecordedFixture:
            return
        template_dir = temporary_support.make_directory(cls.addClassCleanup, prefix="unrecorded-template-")
        cls._template = template_dir / "repo"
        cls._template.mkdir()
        cls.layout(cls._template)
        git(cls._template, "init", "-q", "-b", "main")
        git(cls._template, "config", "core.autocrlf", "false")
        git(cls._template, "add", "-A")
        git(cls._template, "commit", "-q", "-m", "base")
        cls._base_sha = git(cls._template, "rev-parse", "HEAD")

    def setUp(self) -> None:
        self.temporary = temporary_support.Directory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        shutil.copytree(self._template, self.root)
        self.base = self._base_sha

    @classmethod
    def layout(cls, root: Path) -> None:
        write(root, cls.WORKFLOW, RECORDED_VALIDATE)
        write(root, cls.SUITES, json.dumps(RECORDED_SUITES, indent=2) + "\n")
        write(root, ".github/workflows/suite-selection.yml", "on:\n  workflow_call:\njobs:\n  select:\n    runs-on: ubuntu-latest\n"
              "    steps:\n      - run: python3 actions/suite-selection/suite_selection.py select --root .\n")
        write(root, ".github/workflows/suite-verdict.yml", "on:\n  workflow_call:\njobs:\n  validation:\n    runs-on: ubuntu-latest\n"
              "    steps:\n      - run: python3 actions/suite-selection/suite_selection.py verdict\n")
        write(root, "actions/recording/action.yml", "runs:\n  using: composite\n  steps:\n    - shell: bash\n"
              "      env:\n        RESOURCE_PATH: ${{ github.action_path }}\n      run: python3 \"$RESOURCE_PATH/recording.py\" check\n")
        write(root, "actions/recording/recording.py", "import sys\n\nsys.path.insert(0, 'suite-selection')\n\nimport suite_selection\n\n\n"
              "def apply():\n    import apply_rules\n")
        write(root, "actions/suite-selection/apply_rules.py", "import json\n")
        write(root, "actions/recording/etw-consumer/Program.cs", "class Program {}\n")
        write(root, "actions/recording/etw_consumer_build.py", "print('build')\n")
        write(root, "actions/suite-selection/suite_selection.py", "import ci_definition\n\n\ndef reuse_units():\n    import reuse\n")
        write(root, "actions/suite-selection/ci_definition.py", "import json\n")
        write(root, "actions/suite-selection/reuse.py", "import json\n")
        write(root, "actions/suite-selection/report.py", "import json\n")
        write(root, "actions/python-language-step/action.yml", "runs:\n  using: composite\n  steps:\n    - shell: bash\n      run: ruff check\n")
        for entry in ("checks/test_a.py", "checks/test_b.py", "checks/test_c.py", "checks/test_docs.py", "checks/test_selection.py",
                      "checks/test_win.py", "src/a.py", "src/b.py", "data/a.txt", "docs/guide.md", "README.md"):
            write(root, entry, entry + "\n")

    def head_after(self, files: dict[str, str]) -> str:
        return self.commit_on(self.base, files)

    def workflow_after(self, old: str, new: str, path: str | None = None) -> str:
        path = path or self.WORKFLOW
        text = (self.root / path).read_text(encoding="utf-8") if path != self.WORKFLOW else RECORDED_VALIDATE
        self.assertIn(old, text)
        return self.head_after({path: text.replace(old, new, 1)})

    def suites_after(self, change, stored: dict | None = None, base: str | None = None, indent: int | None = 2) -> str:
        suites = json.loads(json.dumps(stored or RECORDED_SUITES))
        change({suite["name"]: suite for suite in suites["suites"]}, suites)
        return self.commit_on(base or self.base, {self.SUITES: json.dumps(suites, indent=indent) + "\n"})

    def commit_on(self, parent: str, files: dict[str, str]) -> str:
        git(self.root, "checkout", "-q", "--detach", parent)
        for relative, text in files.items():
            write(self.root, relative, text)
        if files:
            git(self.root, "add", "--", *files)
        git(self.root, "commit", "-q", "-m", "change")
        return (self.root / ".git" / "HEAD").read_text(encoding="utf-8").strip()

    def running(self, head: str, base: str | None = None) -> tuple[set[str], dict[str, str], str]:
        """The entry files the selection runs from ``base`` (the fixture's first commit) to ``head``, the language steps it
        starts, and its report."""
        output = self.root.parent / "outputs.txt"
        output.unlink(missing_ok=True)
        printed = io.StringIO()
        with redirect_stdout(printed):
            code = suite_selection.main(["select", "--root", str(self.root), "--suites", str(self.root / self.SUITES), "--base", base or self.base,
                                         "--head", head, "--compare", "direct", "--workflow", self.WORKFLOW, "--language-step", "python",
                                         "--json-output", str(output)])
        self.assertEqual(code, 0, printed.getvalue())
        values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
        entries = {item["entry"] for shard in json.loads(values["shards"]) for item in shard["entries"]}
        if values["windows"]:
            entries |= {item["entry"] for item in json.loads(values["windows"])["entries"]}
        return entries, json.loads(values["language-steps"]), printed.getvalue()

    def assertRuns(self, head: str, expected: set[str], language: str | None = None, base: str | None = None) -> str:
        entries, steps, printed = self.running(head, base)
        self.assertEqual(entries, expected, printed)
        if language is not None:
            self.assertEqual(steps["python"], language, printed)
        return printed
