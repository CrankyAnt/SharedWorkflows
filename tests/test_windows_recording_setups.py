"""The setups that a suite list states as data, in the Windows suite job: its step that names them, run in PowerShell, and
their order under the live ETW session."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest

from tests.recording_fixtures import requires_etw
from tests.recording_setups_support import BEFORE_STEP, LoadedModulesCases, PinnedNodeFixture, SetupFixture, job_step


@unittest.skipUnless(sys.platform == "win32" and shutil.which("pwsh"), "the step of the Windows suite job runs in PowerShell on Windows")
class PinnedNodeWindowsJobTests(unittest.TestCase):
    """The step of the Windows suite job that names its setups, run in PowerShell as Actions runs it, for a job whose entry
    file states the pinned tool node. The step starts no recording."""

    def before(self, fixture: PinnedNodeFixture, job: dict) -> subprocess.CompletedProcess[str]:
        path = str(fixture.installed) + os.pathsep + os.environ["PATH"]
        environment = fixture.job_environment(PATH=path, WINDOWS=json.dumps(job), TOOLS=json.dumps(job.get("tools", {})), PYTHON_PATH="")
        return subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", job_step("windows", BEFORE_STEP)], cwd=fixture.root,
                              capture_output=True, text=True, env=environment)

    def test_the_job_gives_the_directory_of_the_node_that_its_action_installed_as_the_pinned_tool(self) -> None:
        fixture = PinnedNodeFixture(self.addCleanup, "node.cmd", "@echo v24.9.0\r\n")
        ran = self.before(fixture, {"setups": ["node"], "pinned": ["node"], "tools": {"node": "24.9.0"}, "entries": []})
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(["--setup", "node", "--tool", f"node={fixture.installed}", "--pinned", f"node={fixture.installed}"], fixture.options())

    def test_a_job_without_a_pinned_tool_writes_no_pinned_option(self) -> None:
        fixture = PinnedNodeFixture(self.addCleanup, "node.cmd", "@echo v24.9.0\r\n")
        ran = self.before(fixture, {"setups": [], "tools": {}, "entries": []})
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual([], fixture.options())


@requires_etw
class WindowsSetupOrderTests(unittest.TestCase):
    """The same order under the live ETW session of the Windows job."""

    def test_the_setups_run_in_order_and_the_entry_file_gets_what_they_provide(self) -> None:
        fixture = SetupFixture(self.addCleanup)
        fixture.run_all()
        self.assertEqual([line.split()[0] for line in fixture.ordered()], ["first", "last", "traced"])
        units = [json.loads(path.read_text(encoding="utf-8")) for path in sorted((fixture.output / "units").glob("*.json"))]
        self.assertEqual([(unit["kind"], unit["name"]) for unit in units], [("setup", "traced")])
        ran = fixture.exec_entry("checks/entry.py", sys.executable, "checks/entry.py")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("ENTRY ['last', 'traced', 'first'] first traced last None", ran.stdout)
        fixture.check()  # stops the session


@requires_etw
class WindowsLoadedModulesTests(LoadedModulesCases, unittest.TestCase):
    PLATFORM = "windows"


if __name__ == "__main__":
    unittest.main()
