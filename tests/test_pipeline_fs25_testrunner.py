"""Prepare FS25 compatibility statements through the local commands."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

from tests import temporary_support
from tests.pipeline_fixtures import PART_FOLDER  # noqa: F401 (adds the part folder to the module path)


def listing(*versions: str) -> str:
    rows = "".join(
        f"<tr><td><a href='download.php?downloadId={index}'>Farming Simulator 25 Test Runner v{version}</a></td>"
        "<td>FS25 1.25.1+</td><td>Windows</td><td>11.27 MB</td><td>03.11.2026</td></tr>"
        for index, version in enumerate(versions, 1)
    )
    unrelated = "<tr><td><a href='download.php?downloadId=200'>Farming Simulator 22 Test Runner v9.9.99</a></td><td>FS22</td></tr>"
    return f"<h2>Modding</h2><table>{rows}{unrelated}</table>"


class TestRunnerFixture:
    def __init__(self, root: Path, package: Path) -> None:
        self.root = root.resolve()
        self.package = package.resolve()
        self.game = self.root / "Game installation"
        (self.game / "x64").mkdir(parents=True)
        (self.game / "VERSION").write_text("1.25.1.0\n", encoding="utf-8")
        (self.game / "FarmingSimulator2025.exe").touch()
        (self.game / "x64" / "FarmingSimulator2025Game.exe").touch()
        self.editor = self.root / "Editor installation" / "GIANTS_Editor.exe"
        self.editor.parent.mkdir()
        self.editor.touch()
        self.temp_root = self.root / "Test runs"
        self.temp_root.mkdir()
        self.runner = self.fixture_launcher()
        self.editor_version = Mock(return_value="10.0.14.0")
        self.fetch_gdn = Mock(return_value=listing("0.9.4", "0.9.24"))

    def fixture_launcher(self) -> Path:
        script = Path(__file__).resolve().with_name("fixtures") / "fs25_testrunner.py"
        if os.name == "nt":
            launcher = self.root / "Test Runner.cmd"
            launcher.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        else:
            launcher = self.root / "Test Runner"
            launcher.write_text(
                f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n', encoding="utf-8"
            )
            launcher.chmod(0o700)
        return launcher

    def command(self, *args: str) -> tuple[int, str, str]:
        from fs25_testrunner import main

        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(args, editor_version=self.editor_version, fetch_gdn=self.fetch_gdn)
        return status, stdout.getvalue(), stderr.getvalue()

    def run_test(self, *args: str, scenario: str = "pass") -> tuple[int, str, str]:
        with patch.dict(os.environ, {"FIXTURE_TESTRUNNER_SCENARIO": scenario, "FIXTURE_ZIP_PATH": str(self.package)}):
            return self.command(
                "test", "--zip", str(self.package), "--testrunner", str(self.runner), "--game", str(self.game),
                "--editor", str(self.editor), "--temp-root", str(self.temp_root), *args,
            )

    def prepare(self, receipt: Path) -> tuple[int, str, str]:
        return self.command("prepare", "--zip", str(self.package), "--receipt", str(receipt))


class TestRunnerCommandsTests(unittest.TestCase):
    def setUp(self) -> None:
        root = temporary_support.make_directory(self.addCleanup, prefix="fs25-testrunner-")
        package = root / "FS25_ReleaseFixture.zip"
        with ZipFile(package, "w") as archive:
            archive.writestr("modDesc.xml", "<modDesc/>")
        self.fixture = TestRunnerFixture(root, package)

    def passing_receipt(self) -> Path:
        status, stdout, stderr = self.fixture.run_test()
        self.assertEqual(0, status, stderr)
        receipt = Path(stdout.strip())
        self.assertTrue(receipt.is_file())
        return receipt

    def assert_rejected(self, result: tuple[int, str, str], diagnostic: str) -> None:
        status, stdout, stderr = result
        self.assertNotEqual(0, status, stdout + stderr)
        self.assertEqual("", stdout)
        self.assertRegex(stderr.lower(), diagnostic)

    def test_prepares_a_claim_for_the_zip_from_a_complete_run(self) -> None:
        fixture = self.fixture
        receipt = self.passing_receipt()
        self.assertEqual(fixture.temp_root, receipt.parent.parent)
        reports = [f"testResult_{fixture.package.stem}_tmp_123_PASS.{suffix}" for suffix in ("xml", "html")]
        record = json.loads(receipt.read_text(encoding="utf-8"))
        zip_digest = hashlib.sha256(fixture.package.read_bytes()).hexdigest()
        self.assertEqual({"name": fixture.package.name, "sha256": zip_digest}, record["zip"])
        self.assertEqual("full", record["mode"])
        self.assertEqual({"exit_code": 0, "timed_out": False}, record["process"])
        self.assertEqual({"game": "1.25.1.0", "editor": "10.0.14.0"}, record["versions"])
        self.assertEqual("0.9.24", record["testrunner"]["version"])
        self.assertEqual(fixture.runner.name, record["testrunner"]["name"])
        self.assertEqual(hashlib.sha256(fixture.runner.read_bytes()).hexdigest(), record["testrunner"]["sha256"])
        self.assertEqual({
            name: hashlib.sha256((receipt.parent / name).read_bytes()).hexdigest()
            for name in (*reports, "TestRunner.log", "process.log")
        }, record["files"])
        fixture.editor_version.assert_called_with(fixture.editor)
        fixture.fetch_gdn.assert_not_called()

        status, stdout, stderr = fixture.prepare(receipt)
        self.assertEqual(0, status, stderr)
        fixture.fetch_gdn.assert_called_once_with()
        self.assertEqual({
            "_type": "https://in-toto.io/Statement/v1",
            "subject": [{"name": fixture.package.name, "digest": {"sha256": zip_digest}}],
            "predicateType": "https://in-toto.io/attestation/scai/v0.3",
            "predicate": {"attributes": [{
                "attribute": "fs25-testrunner-pass",
                "conditions": {"result": "pass", "game": "1.25.1.0", "loader": "0.9.24", "dependencies": {"GIANTS Editor": "10.0.14.0"}},
            }]},
        }, json.loads(stdout))

    def test_run_failure_does_not_certify_the_zip_and_a_retry_uses_new_evidence(self) -> None:
        fixture = self.fixture
        for scenario, diagnostic in (
            ("nonzero", r"exit|status|process"),
            ("timeout", r"timed? out|timeout"),
            ("skipped-editor", r"skip|editor"),
            ("unfinished", r"complet|finish"),
            ("missing-report", r"report|xml"),
            ("extra-report", r"report|xml"),
            ("malformed-report", r"report|xml"),
            ("failed-report", r"pass|fail"),
            ("failed-module", r"module|test group|moddesccheck"),
            ("missing-module", r"module|test group|moddesccheck"),
            ("collector-count", r"collector"),
            ("wrong-editor", r"editor"),
            ("version-mismatch", r"version"),
        ):
            with self.subTest(scenario=scenario):
                previous = set(fixture.temp_root.iterdir())
                arguments = ("--timeout", "0.3") if scenario == "timeout" else ()
                self.assert_rejected(fixture.run_test(*arguments, scenario=scenario), diagnostic)
                fresh = set(fixture.temp_root.iterdir()) - previous
                self.assertEqual(1, len(fresh))
                receipt = fresh.pop() / "receipt.json"
                self.assertTrue(receipt.is_file())
                self.assert_rejected(fixture.prepare(receipt), diagnostic)

        fixture.fetch_gdn.assert_not_called()
        failed_runs = set(fixture.temp_root.iterdir())
        receipt = self.passing_receipt()
        self.assertNotIn(receipt.parent, failed_runs)
        self.assertEqual(failed_runs | {receipt.parent}, set(fixture.temp_root.iterdir()))
        status, stdout, stderr = fixture.prepare(receipt)
        self.assertEqual(0, status, stdout + stderr)
        fixture.fetch_gdn.assert_called_once_with()

    def test_a_zip_changed_while_testrunner_runs_requires_a_fresh_test(self) -> None:
        fixture = self.fixture
        original_zip = fixture.package.read_bytes()
        outcome = fixture.run_test(scenario="changed-zip")
        if os.name == "nt":
            status, stdout, stderr = outcome
            self.assertEqual(0, status, stderr)
            self.assertEqual(original_zip, fixture.package.read_bytes())
            receipt = Path(stdout.strip())
            self.assertIn("Fixture could not write the ZIP.", (receipt.parent / "process.log").read_text(encoding="utf-8"))
        else:
            self.assertNotEqual(original_zip, fixture.package.read_bytes())
            self.assert_rejected(outcome, r"zip")
            run = next(fixture.temp_root.iterdir())
            self.assert_rejected(fixture.prepare(run / "receipt.json"), r"zip")
        fixture.fetch_gdn.assert_not_called()

        receipt = self.passing_receipt()
        status, stdout, stderr = fixture.prepare(receipt)
        self.assertEqual(0, status, stderr)
        self.assertEqual(hashlib.sha256(fixture.package.read_bytes()).hexdigest(), json.loads(stdout)["subject"][0]["digest"]["sha256"])

    def test_preparation_rejects_missing_or_changed_local_evidence(self) -> None:
        fixture = self.fixture
        receipt = self.passing_receipt()
        self.assert_rejected(fixture.prepare(receipt.with_name("missing.json")), r"receipt")

        renamed = fixture.package.with_name("FS25_RenamedFixture.zip")
        fixture.package.rename(renamed)
        self.assert_rejected(fixture.command("prepare", "--zip", str(renamed), "--receipt", str(receipt)), r"zip|name")
        renamed.rename(fixture.package)

        xml, = receipt.parent.glob("*.xml")
        html, = receipt.parent.glob("*.html")
        for path, diagnostic in (
            (fixture.package, r"zip|digest"), (xml, r"report|xml"), (html, r"report|html"), (receipt.parent / "TestRunner.log", r"log"),
        ):
            with self.subTest(file=path.name):
                original = path.read_bytes()
                try:
                    path.write_bytes(original + b"\n")
                    self.assert_rejected(fixture.prepare(receipt), diagnostic)
                finally:
                    path.write_bytes(original)
        fixture.fetch_gdn.assert_not_called()

    def test_preparation_checks_the_report_even_when_its_digest_matches(self) -> None:
        fixture = self.fixture
        receipt = self.passing_receipt()
        xml, = receipt.parent.glob("*.xml")
        failing_report = xml.read_bytes().replace(b'testrunOutcome="PASS"', b'testrunOutcome="FAIL"')
        xml.write_bytes(failing_report)
        record = json.loads(receipt.read_text(encoding="utf-8"))
        record["files"][xml.name] = hashlib.sha256(failing_report).hexdigest()
        receipt.write_text(json.dumps(record), encoding="utf-8")
        self.assert_rejected(fixture.prepare(receipt), r"outcome|pass")
        fixture.fetch_gdn.assert_not_called()

    def test_refuses_to_store_evidence_in_a_git_worktree(self) -> None:
        fixture = self.fixture
        (fixture.root / ".git").write_text("gitdir: ../worktrees/fixture\n", encoding="utf-8")
        self.assert_rejected(fixture.run_test(), r"temporary directory|repository|repositories")
        self.assertEqual([], list(fixture.temp_root.iterdir()))

    def test_preparation_rechecks_gdn_once_on_each_attempt(self) -> None:
        fixture = self.fixture
        receipt = self.passing_receipt()
        fixture.fetch_gdn.side_effect = [OSError("Fixture cannot reach GDN"), listing("0.9.25", "0.9.24"),
                                         listing(), listing("0.9.24", "0.9.24"),
                                         listing("0.9.24").replace("</td></tr>", "</tr>"),
                                         listing("0.9.24")]
        for attempt, diagnostic in enumerate((r"gdn", r"0\.9\.25", r"gdn|listing", r"gdn|listing", r"gdn.*cell"), 1):
            with self.subTest(attempt=attempt):
                self.assert_rejected(fixture.prepare(receipt), diagnostic)
                self.assertEqual(attempt, fixture.fetch_gdn.call_count)

        status, stdout, stderr = fixture.prepare(receipt)
        self.assertEqual(0, status, stderr)
        self.assertTrue(json.loads(stdout)["subject"])
        self.assertEqual(6, fixture.fetch_gdn.call_count)


if __name__ == "__main__":
    unittest.main()
