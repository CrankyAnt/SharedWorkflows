"""Fixture repositories whose suite list states setups, and the steps of the suite jobs around them."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

from tests.ci_policy_support import read_workflow
from tests.isolated_imports import isolated_imports
from tests.recording_fixtures import RECORDING, RecordingFixture, suite

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SUITE_JOBS = REPOSITORY_ROOT / ".github" / "workflows" / "suite-jobs.yml"
BEFORE_STEP = "Run the setups that start before the recording"

# Each script appends its name and what it got to the file that ORDER names, and states what it provides.
SCRIPT = """\
import os
import sys
from pathlib import Path

name = os.environ["SETUP_NAME"]
directory = Path(os.environ["SETUP_DIRECTORY"])
with open(os.environ["ORDER"], "a", encoding="utf-8") as order:
    order.write(f"{name} tool={os.environ.get('SETUP_TOOL', '')} directory={directory.is_dir()} seen={os.environ.get('SEEN', '')}\\n")
(directory / "marker.txt").write_text(name, encoding="utf-8")
with open(os.environ["SETUP_PROVIDES"], "a", encoding="utf-8") as provides:
    provides.write(f"path={directory}\\n")
    provides.write(f"variable=FROM_{name.upper()}={name}\\n")
sys.exit(int(os.environ.get("FAIL_" + name.upper(), "0")))
"""
ENTRY = """\
import os

names = [os.path.basename(path) for path in os.environ["PATH"].split(os.pathsep)[:3]]
print("ENTRY", names, os.environ.get("FROM_FIRST"), os.environ.get("FROM_TRACED"), os.environ.get("FROM_LAST"), os.environ.get("FROM_OTHER"))
"""
SETUPS = {
    "traced": {"script": "ci/setup.py"},
    "first": {"script": "ci/setup.py", "recorded": False, "tool": "python", "version": "3.13"},
    "other": {"script": "ci/setup.py"},
    "last": {"script": "ci/setup.py", "recorded": False},
}


class SetupFixture(RecordingFixture):
    """A fixture repository whose suite list states four setups, two before the recording and two under it, in an order
    that mixes them; the entry file states three of them."""

    def __init__(self, cleanup, setups: dict | None = None) -> None:
        super().__init__(cleanup, {"ci/setup.py": SCRIPT, "ci/setup.sh": "echo \"path=$SETUP_DIRECTORY\" >> \"$SETUP_PROVIDES\"\n",
                                   "ci/setup.ps1": "Add-Content -Path $env:SETUP_PROVIDES -Value \"variable=FROM_PWSH=pwsh\"\n",
                                   "checks/entry.py": ENTRY},
                         [suite("unit", ["checks/entry.py"], command=[Path(sys.executable).name], setups=["last", "traced", "first"])])
        document = self.suites()
        (self.root / "suites.json").write_text(json.dumps({"always": [], "setups": setups or SETUPS, "suites": document["suites"]}, indent=2) + "\n",
                                               encoding="utf-8")
        self.work = self.base / "setups"
        self.order = self.base / "order.txt"

    def environment(self, path: str | None = None) -> dict[str, str]:
        return super().environment(path) | {"ORDER": str(self.order), **self.extra}

    extra: dict[str, str] = {}

    def setups(self, phase: str, *names: str, tools: tuple[str, ...] = ("python=/tools/python3",), pinned: tuple[str, ...] = ()):
        options = [option for name in names or ("first", "traced", "last") for option in ("--setup", name)]
        options += [option for tool in tools for option in ("--tool", tool)]
        options += [option for tool in pinned for option in ("--pinned", tool)]
        return self.run("setups", "--output", str(self.output), "--suites", "suites.json", "--work", str(self.work), "--phase", phase, *options)

    def ordered(self) -> list[str]:
        return self.order.read_text(encoding="utf-8").splitlines() if self.order.is_file() else []

    def run_all(self) -> None:
        for step in (lambda: self.setups("before"), self.start, lambda: self.setups("recorded")):
            done = step()
            assert done.returncode == 0, done.stdout + done.stderr


WHICH_NODE = """\
import shutil

print("NODE", shutil.which("node"))
"""


class PinnedNodeFixture(RecordingFixture):
    """A fixture repository whose suite list defines no setup: one entry file states the pinned tool node and one states
    nothing. ``installed`` stands for the directory of the programs of the Node.js that the job's action installed."""

    def __init__(self, cleanup, program: str, content: str) -> None:
        command = [Path(sys.executable).name]
        super().__init__(cleanup, {"checks/node.py": WHICH_NODE, "checks/plain.py": WHICH_NODE},
                         [suite("unit", ["checks/node.py"], command=command, setups=["node"]), suite("plain", ["checks/plain.py"], command=command, setups=[])])
        document = self.suites()
        (self.root / "suites.json").write_text(json.dumps({"always": [], "setups": {}, "suites": document["suites"]}, indent=2) + "\n", encoding="utf-8")
        self.installed = self.base / "toolcache" / "node" / "bin"
        self.installed.mkdir(parents=True)
        (self.installed / program).write_text(content, encoding="utf-8")
        (self.installed / program).chmod(0o755)

    def job_environment(self, **step: str) -> dict[str, str]:
        """The environment of a step of the suite job: the runner's temporary directory holds the recording and the setups."""
        return self.environment() | {"RUNNER_TEMP": str(self.base), "RECORDING": str(REPOSITORY_ROOT / "actions" / "recording"), "SUITES": "suites.json"} | step

    def options(self) -> list[str]:
        return (self.base / "setup-options.txt").read_text(encoding="utf-8-sig").splitlines()


def job_step(job: str, name: str) -> str:
    """The commands of one step of a suite job, as the shared workflow states them."""
    (step,) = [step for step in read_workflow(SUITE_JOBS)[1]["jobs"][job]["steps"] if step.get("name") == name]
    return step["run"]


# Runs the recording step, named by its first argument, and writes the shared CI modules that it loaded to the second.
MODULE_PROBE = """\
import json
import runpy
import sys
from pathlib import Path

script, report, *arguments = sys.argv[1:]
sys.argv = [script, *arguments]
code = 0
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as stopped:
    code = stopped.code if isinstance(stopped.code, int) else (0 if stopped.code is None else 1)
shared = Path(script).resolve().parents[1]
files = {Path(module.__file__).resolve() for module in list(sys.modules.values()) if getattr(module, "__file__", None)}
Path(report).write_text(json.dumps(sorted(path.as_posix() for path in files if path.is_relative_to(shared))), encoding="utf-8")
sys.exit(code)
"""


class ProbedSetupFixture(SetupFixture):
    """The fixture of the four setups, whose commands each write the shared CI modules that they loaded."""

    def command(self, *arguments: str) -> list[str]:
        return [sys.executable, "-c", MODULE_PROBE, str(RECORDING), str(self.base / "loaded.json"), *arguments]

    def loaded(self) -> set[str]:
        return set(json.loads((self.base / "loaded.json").read_text(encoding="utf-8")))


class LoadedModulesCases:
    """Every module of the shared CI that a suite job loads while it runs or checks entry files on ``PLATFORM`` is part
    of the digest of that platform, so that a later import on a recording path cannot leave it."""

    PLATFORM: str

    def test_each_command_of_a_suite_job_loads_only_modules_that_the_platform_s_digest_covers(self) -> None:
        case: unittest.TestCase = self  # type: ignore[assignment]
        with isolated_imports((RECORDING.parent, RECORDING.parents[1] / "suite-selection")) as load:
            entries = load(RECORDING.parent / "digests.py", "digests").platform_entries()[f"platform:{self.PLATFORM}"]
        covered = {(RECORDING.parents[1] / name).resolve().as_posix() for name in entries}
        fixture = ProbedSetupFixture(case.addCleanup)
        run_entry = (sys.executable, "checks/entry.py")
        for name, status, command in (
            ("base", 0, lambda: fixture.run("base", "--file", str(fixture.base / "environment.json"))),
            ("setups before", 0, lambda: fixture.setups("before")),
            ("start", 0, fixture.start),
            ("setups recorded", 0, lambda: fixture.setups("recorded")),
            ("provide", 0, lambda: fixture.provide("other")),
            ("exec", 0, lambda: fixture.exec_entry("checks/entry.py", *run_entry)),
            ("check", None, fixture.check),
            ("keep", 0, self.keep(fixture)),
        ):
            with case.subTest(command=name):
                ran = command()
                if status is not None:
                    case.assertEqual(status, ran.returncode, ran.stdout + ran.stderr)
                loaded = fixture.loaded()
                case.assertIn(RECORDING.parents[1].resolve().as_posix() + "/suite-selection/suite_list.py", loaded)
                case.assertEqual(set(), loaded - covered, f"modules outside the digest platform:{self.PLATFORM}")

    @staticmethod
    def keep(fixture: ProbedSetupFixture):
        passed, additions = fixture.base / "passed.json", fixture.base / "kept-additions.json"
        passed.write_text("[]\n", encoding="utf-8")
        additions.write_text('{"kind": "additions", "suite_list": "suites.json", "suites": []}\n', encoding="utf-8")
        return lambda: fixture.run("keep", "--additions", str(additions), str(passed))
