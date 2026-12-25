"""Fixture repositories whose suite list states setups, and the steps of the suite jobs around them."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from tests.ci_policy_support import read_workflow
from tests.recording_fixtures import RecordingFixture, suite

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
