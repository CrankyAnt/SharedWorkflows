"""The script of the part dotnet-verify, started as a process with a stand-in for the ``dotnet`` command: it validates
``<working-directory>/.config/dotnet-tools.json``, restores the local tool manifest, and runs ``dotnet csharpier check .``
without modifying checkout files."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path

from tests import temporary_support
from tests.workflow_commands import script_invocations

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PART_FOLDER = REPOSITORY_ROOT / "actions" / "dotnet-verify"
SCRIPT = PART_FOLDER / "dotnet_verify.py"
ACTION = PART_FOLDER / "action.yml"

VALID_MANIFEST = json.dumps({
    "version": 1,
    "isRoot": True,
    "tools": {
        "csharpier": {
            "version": "1.4.2",
            "commands": ["csharpier"],
            "rollForward": False,
        }
    },
}, indent=2) + "\n"

STAND_IN = """\
import os, sys

arguments = sys.argv[1:]
with open(os.environ["STAND_IN_LOG"], "a", encoding="utf-8") as log:
    log.write(os.getcwd() + "|" + " ".join(arguments) + "|" + os.environ.get("DOTNET_NOLOGO", "") + os.environ.get("DOTNET_CLI_TELEMETRY_OPTOUT", "") + "\\n")
print("stand-in output of dotnet " + (arguments[0] if arguments else ""))
key = "STAND_IN_" + (arguments[0].upper() if arguments else "EMPTY")
sys.exit(int(os.environ.get(key, "0")))
"""

RESTORE = "tool restore --tool-manifest .config/dotnet-tools.json|11"
CHECK = "csharpier check .|11"


class DotnetVerifyFixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = temporary_support.Directory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.repository = self.directory / "consumer"
        self.repository.mkdir()
        self.write_manifest(self.repository, VALID_MANIFEST)
        self.source_file = self.repository / "Program.cs"
        self.source_file.write_text("public class Program {}\n", encoding="utf-8")
        self.tools = self.directory / "tools"
        self.tools.mkdir()
        self.log = self.directory / "dotnet.log"
        (self.tools / "stand_in.py").write_text(STAND_IN, encoding="utf-8")
        if os.name == "nt":
            (self.tools / "dotnet.cmd").write_text(f'@"{sys.executable}" "%~dp0stand_in.py" %*\n', encoding="utf-8")
        else:
            command = self.tools / "dotnet"
            command.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.tools}/stand_in.py" "$@"\n', encoding="utf-8")
            command.chmod(command.stat().st_mode | stat.S_IXUSR)

    def write_manifest(self, base: Path, text: str) -> Path:
        manifest = base / ".config" / "dotnet-tools.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(text, encoding="utf-8")
        return manifest

    def run_script(self, *arguments: str, path: str | None = None, **exit_codes: int) -> subprocess.CompletedProcess[str]:
        environment = {
            **os.environ,
            "PATH": str(self.tools) + os.pathsep + os.environ["PATH"] if path is None else path,
            "STAND_IN_LOG": str(self.log),
        }
        for name in ("DOTNET_NOLOGO", "DOTNET_CLI_TELEMETRY_OPTOUT", "STAND_IN_TOOL", "STAND_IN_CSHARPIER"):
            environment.pop(name, None)
        environment.update({f"STAND_IN_{name.upper()}": str(code) for name, code in exit_codes.items()})
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.repository), *arguments],
            capture_output=True, text=True, encoding="utf-8", env=environment, check=False,
        )

    def commands(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []


class DotnetVerifyTests(DotnetVerifyFixture):
    def test_it_restores_the_tool_manifest_and_runs_csharpier_check_without_modifying_checkout_files(self) -> None:
        before = self.source_file.read_bytes()
        completed = self.run_script()
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertEqual([f"{self.repository}|{RESTORE}", f"{self.repository}|{CHECK}"], self.commands())
        self.assertEqual(before, self.source_file.read_bytes())

    def test_it_runs_from_the_configured_working_directory(self) -> None:
        nested = self.repository / "services" / "api"
        self.write_manifest(nested, VALID_MANIFEST)
        (nested / "Service.cs").write_text("public class Service {}\n", encoding="utf-8")
        completed = self.run_script("--working-directory", "services/api")
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertEqual([f"{nested}|{RESTORE}", f"{nested}|{CHECK}"], self.commands())

    def test_csharpier_failure_exits_nonzero_without_modifying_checkout_files(self) -> None:
        before = self.source_file.read_bytes()
        completed = self.run_script(csharpier=1)
        self.assertEqual(1, completed.returncode)
        self.assertEqual([f"{self.repository}|{RESTORE}", f"{self.repository}|{CHECK}"], self.commands())
        self.assertIn("::error title=dotnet-verify::", completed.stderr)
        self.assertEqual(before, self.source_file.read_bytes())

    def test_tool_restore_failure_exits_nonzero_before_invoking_csharpier(self) -> None:
        completed = self.run_script(tool=1)
        self.assertEqual(1, completed.returncode)
        self.assertEqual([f"{self.repository}|{RESTORE}"], self.commands())
        self.assertIn(".config/dotnet-tools.json", completed.stderr)

    def test_missing_unreadable_invalid_or_incomplete_manifest_fails_naming_the_manifest_before_dotnet(self) -> None:
        nested = self.repository / "services" / "api"
        nested.mkdir(parents=True)
        # Missing manifest in nested directory (even though repository root has a valid manifest).
        completed = self.run_script("--working-directory", "services/api")
        self.assertEqual(2, completed.returncode)
        self.assertEqual([], self.commands())
        self.assertIn("services/api/.config/dotnet-tools.json", completed.stderr)

        manifest = nested / ".config" / "dotnet-tools.json"
        manifest.parent.mkdir(parents=True)
        # Invalid UTF-8 (unreadable)
        manifest.write_bytes(b"\xff\xfe\x00")
        completed = self.run_script("--working-directory", "services/api")
        self.assertEqual(2, completed.returncode)
        self.assertEqual([], self.commands())
        self.assertIn("services/api/.config/dotnet-tools.json", completed.stderr)

        # Invalid JSON, non-object JSON, missing tools mapping, and tool without csharpier command.
        for label, content in (
            ("invalid json", "{not json"),
            ("json list", "[]"),
            ("missing tools", json.dumps({"version": 1, "isRoot": True})),
            ("other tool", json.dumps({"version": 1, "tools": {"dotnet-outdated": {"version": "4.0.0", "commands": ["dotnet-outdated"]}}})),
            ("empty commands", json.dumps({"version": 1, "tools": {"csharpier": {"version": "1.4.2", "commands": []}}})),
        ):
            with self.subTest(case=label):
                manifest.write_text(content, encoding="utf-8")
                completed = self.run_script("--working-directory", "services/api")
                self.assertEqual(2, completed.returncode, completed.stdout + completed.stderr)
                self.assertEqual([], self.commands())
                self.assertIn("services/api/.config/dotnet-tools.json", completed.stderr)

    def test_unsafe_or_missing_working_directory_fails_before_dotnet(self) -> None:
        outside = self.directory / "outside"
        self.write_manifest(outside, VALID_MANIFEST)
        for directory in ("", "../outside", "/tmp", "-flag", "missing/dir", "Program.cs", r"a\b"):
            with self.subTest(directory=directory):
                completed = self.run_script(f"--working-directory={directory}")
                self.assertEqual(2, completed.returncode)
                self.assertEqual([], self.commands())
                self.assertIn("::error title=dotnet-verify::", completed.stderr)

    def test_missing_dotnet_on_path_fails_with_a_diagnostic(self) -> None:
        completed = self.run_script(path=str(self.directory / "empty"))
        self.assertEqual(2, completed.returncode)
        self.assertIn("::error title=dotnet-verify::", completed.stderr)
        self.assertIn("dotnet", completed.stderr)

    def test_the_composite_action_invokes_the_script_with_supported_options(self) -> None:
        spec = importlib.util.spec_from_file_location("dotnet_verify_module", SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        parser = module.build_parser()
        invocations = script_invocations(ACTION, "dotnet_verify.py")
        self.assertEqual(1, len(invocations))
        parsed = parser.parse_args(invocations[0])
        self.assertTrue(parsed.working_directory)


if __name__ == "__main__":
    unittest.main()
