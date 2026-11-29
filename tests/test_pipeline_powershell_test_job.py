"""Run the shared PowerShell batch runner with real PowerShell scripts in a fixture checkout."""

from __future__ import annotations

import json
import runpy
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from tests import temporary_support
from tests.workflow_commands import script_invocations

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
RUNNER = REPOSITORY_ROOT / "actions" / "powershell-test" / "run.py"
FIXTURES = Path("tests/fixtures/powershell_test")


class PowerShellJobInvocationTests(unittest.TestCase):
    def test_the_job_invokes_the_runner_with_the_checkout_and_selected_scripts(self) -> None:
        workflow = REPOSITORY_ROOT / ".github" / "workflows" / "pipeline.yml"
        [arguments] = script_invocations(workflow, RUNNER.name)
        self.assertEqual(["--root", "x", "--scripts", "x"], arguments)
        arguments[-1] = '["checks/one.ps1","checks/two.ps1"]'
        parser = runpy.run_path(str(RUNNER))["build_parser"]()
        options = parser.parse_args(arguments)
        self.assertEqual(Path("x"), options.root)
        self.assertEqual(["checks/one.ps1", "checks/two.ps1"], options.scripts)


@unittest.skipUnless(shutil.which("pwsh"), "the batch runner needs PowerShell")
class PowerShellBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = temporary_support.make_directory(self.addCleanup, prefix="powershell-test-").resolve()
        self.checkout = self.directory / "consumer checkout"
        shutil.copytree(REPOSITORY_ROOT / FIXTURES, self.checkout / FIXTURES)

    def run_paths(self, *scripts: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(RUNNER), "--root", str(self.checkout), "--scripts", json.dumps(scripts)],
            cwd=self.directory, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )

    def run_scripts(self, *scripts: str) -> subprocess.CompletedProcess[str]:
        return self.run_paths(*(f"{FIXTURES.as_posix()}/{script}" for script in scripts))

    def test_a_script_runs_in_powershell_from_the_checkout_root(self) -> None:
        completed = self.run_scripts("pass.ps1")
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn("PowerShell fixture passed.", completed.stdout)

    def test_ps1_can_be_the_whole_file_name(self) -> None:
        (self.checkout / ".ps1").write_text("Write-Output 'The .ps1 script ran.'\n", encoding="utf-8")
        completed = self.run_paths(".ps1")
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn("The .ps1 script ran.", completed.stdout)

    def test_a_failed_script_and_a_terminating_error_leave_the_remaining_script_eligible(self) -> None:
        completed = self.run_scripts("exit 7.ps1", "throw.ps1", "pass.ps1")
        self.assertNotEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn("'tests/fixtures/powershell_test/exit 7.ps1' failed with exit code 7", completed.stderr)
        self.assertIn("'tests/fixtures/powershell_test/throw.ps1' failed with exit code 1", completed.stderr)
        self.assertIn("PowerShell fixture terminating error.", completed.stderr)
        self.assertEqual(
            ["PowerShell fixture exiting with 7.", "PowerShell fixture reached its terminating error.", "PowerShell fixture passed."],
            [line for line in completed.stdout.splitlines() if line.startswith("PowerShell fixture ")],
        )

    def test_a_missing_script_fails_before_invocation_and_the_next_script_runs(self) -> None:
        completed = self.run_scripts("missing.ps1", "pass.ps1")
        self.assertNotEqual(0, completed.returncode)
        self.assertIn("'tests/fixtures/powershell_test/missing.ps1' is not a script file in the checkout", completed.stderr)
        self.assertNotIn("Running PowerShell script 'tests/fixtures/powershell_test/missing.ps1'", completed.stdout)
        self.assertIn("PowerShell fixture passed.", completed.stdout)

    def test_absolute_and_parent_paths_do_not_run(self) -> None:
        outside = self.directory / "outside.ps1"
        outside.write_text("Write-Output 'The outside script ran.'\n", encoding="utf-8")
        absolute_inside = (self.checkout / FIXTURES / "pass.ps1").as_posix()
        for path in (outside.as_posix(), "../outside.ps1", absolute_inside):
            with self.subTest(path=path):
                completed = self.run_paths(path)
                self.assertNotEqual(0, completed.returncode)
                self.assertIn(f"{path!r} is not a script file in the checkout", completed.stderr)
                self.assertEqual("", completed.stdout)

    @unittest.skipIf(sys.platform == "win32", "creating a symbolic link requires extra privileges on Windows")
    def test_a_symlink_to_a_script_outside_the_checkout_does_not_run(self) -> None:
        outside = self.directory / "outside.ps1"
        outside.write_text("Write-Output 'The outside script ran.'\n", encoding="utf-8")
        (self.checkout / FIXTURES / "link.ps1").symlink_to(outside)
        completed = self.run_scripts("link.ps1", "pass.ps1")
        self.assertNotEqual(0, completed.returncode)
        self.assertIn("'tests/fixtures/powershell_test/link.ps1' is not a script file in the checkout", completed.stderr)
        self.assertNotIn("The outside script ran.", completed.stdout)
        self.assertIn("PowerShell fixture passed.", completed.stdout)
