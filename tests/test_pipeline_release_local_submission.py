"""The signed files a consumer submits for publication from a local build."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import stat
import struct
import subprocess
import unittest
import warnings
import zlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from tests import temporary_support
from tests.pipeline_fixtures import PART_FOLDER  # noqa: F401 (adds the part folder to the module path)
from tests.test_pipeline_fs25_testrunner import TestRunnerFixture

import local_submission  # noqa: E402 (tests.pipeline_fixtures puts the part folder on the module path)


class NonSeekableOutput(io.BytesIO):
    def seek(self, *_arguments: int) -> int:
        raise OSError("fixture stream does not support seeking")


@unittest.skipUnless(shutil.which("ssh-keygen"), "a signed submission needs ssh-keygen")
class LocalSubmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temporary_support.make_directory(self.addCleanup, prefix="local-submission")
        self.staged = self.root / "draft"
        self.staged.mkdir()
        self.key = self.root / "fixture-key"
        self.ssh("-q", "-t", "ed25519", "-N", "", "-f", str(self.key))
        self.allowed = self.root / "allowed_signers"
        public_key = self.key.with_suffix(".pub").read_text(encoding="utf-8").strip()
        self.allowed.write_text(f"release namespaces=\"git,shared-workflows/release-record,shared-workflows/compatibility\" {public_key}\n",
                                encoding="utf-8", newline="\n")
        self.fingerprint = self.ssh("-lf", str(self.key.with_suffix(".pub"))).split()[1]
        self.config = {"files": ["mod.zip", "Manual.txt"], "archives": {"mod.zip": ["Mod/runtime.dll"]}, "claims": ["mod-loads"]}
        self.identity = {"repository": "CrankyAnt/Fixture", "kind": "stable", "tag_object": "a" * 40, "commit": "b" * 40}
        self.package("Mod/runtime.dll")
        (self.staged / "Manual.txt").write_bytes(b"Sample player manual.\n")
        self.sign_submission()

    def ssh(self, *arguments: str) -> str:
        executable = shutil.which("ssh-keygen")
        self.assertIsNotNone(executable)
        result = subprocess.run([executable, *arguments], check=True, capture_output=True, text=True)
        return result.stdout

    def package(self, *members: str) -> None:
        with ZipFile(self.staged / "mod.zip", "w") as archive:
            for member in members:
                info = ZipInfo(member)
                # Windows normalizes backslashes when ZipInfo is constructed.
                info.filename = member
                archive.writestr(info, b"" if member.endswith("/") else b"fixture contents")

    def digest(self, name: str) -> str:
        return hashlib.sha256((self.staged / name).read_bytes()).hexdigest()

    def statement(self) -> dict:
        return {
            "_type": "https://in-toto.io/Statement/v1",
            "subject": [{"name": name, "digest": {"sha256": self.digest(name)}} for name in self.config["files"]],
            "predicateType": "https://in-toto.io/attestation/scai/v0.3",
            "predicate": {"attributes": [
                {"attribute": "mod-loads", "conditions": {"result": "pass", "game": "1.2.3", "loader": "2.5", "dependencies": {"API": "3.6"}}},
            ]},
        }

    def sign(self, name: str, document: dict, namespace: str, key: Path | None = None) -> None:
        path = self.staged / name
        path.write_bytes(json.dumps(document, indent=2).encode("utf-8") + b"\n")
        path.with_name(name + ".sig").unlink(missing_ok=True)
        self.ssh("-Y", "sign", "-f", str(key or self.key), "-n", namespace, str(path))

    def sign_submission(self, *, statement: dict | None = None, updates: dict | None = None, record_key: Path | None = None,
                        evidence_namespace: str = "shared-workflows/compatibility") -> None:
        self.sign("compatibility.intoto.json", self.statement() if statement is None else statement, evidence_namespace)
        record = {
            "repository": self.identity["repository"], "kind": self.identity["kind"], "tag-object": self.identity["tag_object"],
            "commit": self.identity["commit"], "redistribution": True,
            "player-files": {name: self.digest(name) for name in self.config["files"]},
            "evidence": {name: self.digest(name) for name in ("compatibility.intoto.json", "compatibility.intoto.json.sig")},
            **(updates or {}),
        }
        self.sign("release-record.json", record, "shared-workflows/release-record", record_key)

    def validate(self, *, revocation_file: Path | None = None) -> dict[str, str]:
        return local_submission.validate_submission(self.staged, self.config, **self.identity, tag_fingerprint=self.fingerprint,
                                                    allowed_signers=self.allowed, revocation_file=revocation_file)

    def test_the_approved_set_contains_every_signed_submission_file_and_player_file(self) -> None:
        self.assertEqual({
            name: self.digest(name) for name in ("mod.zip", "Manual.txt", "release-record.json", "release-record.json.sig",
                                                "compatibility.intoto.json", "compatibility.intoto.json.sig")
        }, self.validate())

    def test_unsafe_zip_paths_fail_even_when_they_are_declared(self) -> None:
        for member in ("../runtime.dll", "/runtime.dll", "Mod\\runtime.dll", "C:/runtime.dll", "Mod/runtime.dll:stream",
                       "Mod/../runtime.dll", "Mod//runtime.dll", "Mod/AUX.dll", "Mod/file. /runtime.dll"):
            with self.subTest(member=member):
                self.package(member)
                self.config["archives"]["mod.zip"] = [member]
                self.sign_submission()
                with self.assertRaisesRegex(local_submission.SubmissionError, "unsafe archive path"):
                    self.validate()

    def test_declared_zip_files_may_have_directory_entries_for_their_parents(self) -> None:
        self.package("Mod/", "Mod/runtime.dll")
        self.sign_submission()
        self.assertIn("mod.zip", self.validate())

    def test_a_zip_stream_with_a_zip64_data_descriptor_can_be_verified(self) -> None:
        with NonSeekableOutput() as stream:
            with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
                with archive.open("Mod/runtime.dll", "w", force_zip64=True) as file:
                    file.write(b"fixture contents")
            (self.staged / "mod.zip").write_bytes(stream.getvalue())
        self.sign_submission()
        self.assertIn("mod.zip", self.validate())

    def test_a_zip_cannot_alias_a_file_or_parent_directory(self) -> None:
        for members in (("Mod/runtime.dll", "Mod/Runtime.DLL"), ("Mod/runtime.dll", "mod/other.dll"),
                        ("Mod/runtime.dll", "Mod/runtime.dll/other.txt"), ("Caf\u00e9/a.txt", "Cafe\u0301/b.txt")):
            with self.subTest(members=members):
                self.package(*members)
                self.config["archives"]["mod.zip"] = list(members)
                self.sign_submission()
                with self.assertRaisesRegex(local_submission.SubmissionError, "conflicting archive path"):
                    self.validate()

    def test_a_declared_zip_file_must_be_a_regular_file(self) -> None:
        for mode in (stat.S_IFLNK, stat.S_IFIFO):
            with self.subTest(mode=mode):
                with ZipFile(self.staged / "mod.zip", "w") as archive:
                    info = ZipInfo("Mod/runtime.dll")
                    info.create_system = 3
                    info.external_attr = (mode | 0o777) << 16
                    archive.writestr(info, b"fixture contents")
                self.sign_submission()
                with self.assertRaisesRegex(local_submission.SubmissionError, "unsupported type"):
                    self.validate()

    def test_the_archive_must_match_the_declared_files(self) -> None:
        for members in (("Mod/readme.txt",), ("Mod/runtime.dll", "Mod/undeclared.exe"), ("Mod/runtime.dll", "Empty/")):
            with self.subTest(members=members):
                self.package(*members)
                self.sign_submission()
                with self.assertRaisesRegex(local_submission.SubmissionError, "file list differs"):
                    self.validate()
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Duplicate name:")
            self.package("Mod/runtime.dll", "Mod/runtime.dll")
        self.sign_submission()
        with self.assertRaisesRegex(local_submission.SubmissionError, "duplicate archive path"):
            self.validate()

    def test_a_zip_must_be_declared_even_when_its_name_has_no_archive_extension(self) -> None:
        (self.staged / "Manual.txt").write_bytes((self.staged / "mod.zip").read_bytes())
        self.sign_submission()
        with self.assertRaisesRegex(local_submission.SubmissionError, "Manual.txt requires an archive declaration"):
            self.validate()

    def test_a_declared_archive_must_be_readable_as_zip(self) -> None:
        (self.staged / "mod.zip").write_bytes(b"this is not a zip")
        self.sign_submission()
        with self.assertRaisesRegex(local_submission.SubmissionError, "mod.zip is not a readable ZIP"):
            self.validate()

    def test_a_zip_cannot_include_bytes_outside_its_archive_records(self) -> None:
        path = self.staged / "mod.zip"
        package = path.read_bytes()
        for wrapped in (b"fixture prefix" + package, package + b"fixture suffix"):
            with self.subTest(wrapped=wrapped[:14]):
                path.write_bytes(wrapped)
                self.sign_submission()
                with self.assertRaisesRegex(local_submission.SubmissionError, "data outside its ZIP records"):
                    self.validate()

    def test_a_zip_cannot_use_an_alternative_entry_name(self) -> None:
        with ZipFile(self.staged / "mod.zip", "w") as archive:
            info = ZipInfo("Mod/runtime.dll")
            alternate = struct.pack("<BI", 1, zlib.crc32(b"Mod/runtime.dll")) + b"Mod/alternate.dll"
            info.extra = struct.pack("<HH", 0x7075, len(alternate)) + alternate
            archive.writestr(info, b"fixture contents")
        self.sign_submission()
        with self.assertRaisesRegex(local_submission.SubmissionError, "conflicting archive path"):
            self.validate()

    def test_a_draft_must_contain_exactly_the_declared_assets(self) -> None:
        (self.staged / "Manual.txt").unlink()
        (self.staged / "Debug.log").write_bytes(b"unsubmitted test output")
        with self.assertRaisesRegex(local_submission.SubmissionError, "missing .*Manual.txt.* undeclared .*Debug.log"):
            self.validate()

    def test_the_record_authorizes_only_the_bound_identity_and_exact_files(self) -> None:
        for field, invalid in (
            ("repository", "CrankyAnt/Other"), ("kind", "nightly"), ("tag-object", "c" * 40), ("commit", "d" * 40),
            ("player-files", {"mod.zip": self.digest("mod.zip"), "Manual.txt": "0" * 64}),
            ("evidence", {"compatibility.intoto.json": self.digest("compatibility.intoto.json")}),
        ):
            with self.subTest(field=field):
                self.sign_submission(updates={field: invalid})
                with self.assertRaisesRegex(local_submission.SubmissionError, f"does not match the approved {field}"):
                    self.validate()
        self.sign_submission(updates={"redistribution": 1})
        with self.assertRaisesRegex(local_submission.SubmissionError, "must affirm redistribution"):
            self.validate()

    def test_changes_to_exact_signed_bytes_are_rejected(self) -> None:
        for name, issue in (
            ("release-record.json", "no valid authorized SSH signature"),
            ("compatibility.intoto.json", "does not match the approved evidence"),
            ("Manual.txt", "does not match the approved player-files"),
        ):
            with self.subTest(name=name):
                self.sign_submission()
                path = self.staged / name
                before = path.read_bytes()
                path.write_bytes(before + b" ")
                with self.assertRaisesRegex(local_submission.SubmissionError, issue):
                    self.validate()
                path.write_bytes(before)

    def test_a_record_signed_by_a_different_authorized_key_cannot_publish(self) -> None:
        other = self.root / "other"
        self.ssh("-q", "-t", "ed25519", "-N", "", "-f", str(other))
        public_key = other.with_suffix(".pub").read_text(encoding="utf-8")
        with self.allowed.open("a", encoding="utf-8") as file:
            file.write(f"other {public_key}")
        self.sign_submission(record_key=other)
        with self.assertRaisesRegex(local_submission.SubmissionError, "must be signed by the same SSH key"):
            self.validate()

    def test_removing_the_signing_key_from_the_policy_rejects_the_submission(self) -> None:
        self.allowed.write_text("# signer removed\n", encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(local_submission.SubmissionError, "no valid authorized SSH signature"):
            self.validate()

    def test_an_allowed_but_revoked_key_cannot_authorize_publication(self) -> None:
        revoked = self.root / "revoked_keys"
        self.ssh("-k", "-f", str(revoked), str(self.key.with_suffix(".pub")))
        with self.assertRaisesRegex(local_submission.SubmissionError, "no valid authorized SSH signature"):
            self.validate(revocation_file=revoked)

    def test_the_statement_signature_must_use_its_own_namespace(self) -> None:
        self.sign_submission(evidence_namespace="shared-workflows/release-record")
        with self.assertRaisesRegex(local_submission.SubmissionError, "compatibility.intoto.json.sig has no valid authorized SSH signature"):
            self.validate()

    def test_evidence_subjects_must_match_the_player_file_names_and_digests(self) -> None:
        for field, invalid in (("name", "MANUAL.txt"), ("digest", {"sha256": "0" * 64})):
            with self.subTest(field=field):
                statement = self.statement()
                statement["subject"][1][field] = invalid
                self.sign_submission(statement=statement)
                with self.assertRaisesRegex(local_submission.SubmissionError, "subject names and digests must match the player files"):
                    self.validate()

    def test_accepts_the_prepared_testrunner_claim_only_for_the_tested_zip(self) -> None:
        (self.staged / "Manual.txt").unlink()
        package = self.staged / "mod.zip"
        with ZipFile(package, "w") as archive:
            archive.writestr("modDesc.xml", "<modDesc/>")
        self.config = {"files": ["mod.zip"], "archives": {"mod.zip": ["modDesc.xml"]}, "claims": ["fs25-testrunner-pass"]}
        runner = TestRunnerFixture(self.root, package)
        status, stdout, stderr = runner.run_test()
        self.assertEqual(0, status, stderr)
        status, stdout, stderr = runner.prepare(Path(stdout.strip()))
        self.assertEqual(0, status, stderr)
        statement = json.loads(stdout)
        self.sign_submission(statement=statement)
        self.assertEqual(self.digest("mod.zip"), self.validate()["mod.zip"])

        with ZipFile(package, "w") as archive:
            archive.writestr("modDesc.xml", "<modDesc><title>Changed</title></modDesc>")
        self.sign_submission(statement=statement)
        with self.assertRaisesRegex(local_submission.SubmissionError, "subject names and digests must match the player files"):
            self.validate()

    def test_evidence_must_report_one_passing_result_and_versions_per_claim(self) -> None:
        statement = self.statement()
        attributes = statement["predicate"]["attributes"]
        for invalid in ([], attributes * 2, [{"attribute": "undeclared-claim", "conditions": attributes[0]["conditions"]}]):
            with self.subTest(attributes=invalid):
                statement["predicate"]["attributes"] = invalid
                self.sign_submission(statement=statement)
                with self.assertRaisesRegex(local_submission.SubmissionError, "one result per declared compatibility claim"):
                    self.validate()
        expected = attributes[0]["conditions"].copy()
        for field, invalid, issue in (
            ("result", "fail", "must pass"), ("game", "", "must identify game, loader and dependency versions"),
            ("loader", None, "must identify game, loader and dependency versions"),
            ("dependencies", {"API": True}, "must identify game, loader and dependency versions"),
        ):
            with self.subTest(field=field):
                attributes[0]["conditions"] = {**expected, field: invalid}
                statement["predicate"]["attributes"] = attributes
                self.sign_submission(statement=statement)
                with self.assertRaisesRegex(local_submission.SubmissionError, issue):
                    self.validate()


if __name__ == "__main__":
    unittest.main()
