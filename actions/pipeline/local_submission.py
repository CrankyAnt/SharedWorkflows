"""Verify the files staged for a local-build release without executing them."""

from __future__ import annotations

import hashlib
import json
import lzma
import os
import re
import stat
import struct
import subprocess
import unicodedata
import zlib
from pathlib import Path
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile, ZipInfo, is_zipfile

RELEASE_RECORD = "release-record.json"
RELEASE_SIGNATURE = "release-record.json.sig"
EVIDENCE_STATEMENT = "compatibility.intoto.json"
EVIDENCE_SIGNATURE = "compatibility.intoto.json.sig"
VERIFICATION_RECORD = "verification.json"
SUBMISSION_ASSETS = frozenset({RELEASE_RECORD, RELEASE_SIGNATURE, EVIDENCE_STATEMENT, EVIDENCE_SIGNATURE})
RESERVED_ASSETS = SUBMISSION_ASSETS | {VERIFICATION_RECORD}
ARCHIVE_SUFFIXES = (".zip", ".jar", ".tar", ".tgz", ".tbz", ".tbz2", ".txz", ".7z", ".rar", ".gz", ".bz2", ".xz", ".zst")
RELEASE_NAMESPACE = "shared-workflows/release-record"
EVIDENCE_NAMESPACE = "shared-workflows/compatibility"
STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://in-toto.io/attestation/scai/v0.3"
SSH_FINGERPRINT = re.compile(r" key (SHA256:[A-Za-z0-9+/]{43})\s*\Z")
WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{device}{number}" for device in ("COM", "LPT") for number in "123456789¹²³"
}
ZIP_LOCAL_HEADER = struct.Struct("<4s2xHH4xIIIHH")
ZIP_END = struct.Struct("<4s4H2IH")
ZIP_UINT32_MAX = 0xFFFFFFFF


class SubmissionError(Exception):
    """The staged files fail a local-build release check."""


def expected_assets(config: dict) -> set[str]:
    return set(config["files"]) | SUBMISSION_ASSETS


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def ssh_keygen(*arguments: str, data: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["ssh-keygen", *arguments], input=data, capture_output=True, check=False, timeout=30,
                          env={**os.environ, "LC_ALL": "C"})


def signed_fingerprint(data: bytes, signature: Path, namespace: str, allowed_signers: Path,
                       revocation_file: Path | None) -> str:
    policy = ["-f", str(allowed_signers), "-s", str(signature)]
    try:
        matched = ssh_keygen("-Y", "find-principals", *policy)
        if matched.returncode == 0:
            revocation = ["-r", str(revocation_file)] if revocation_file is not None else []
            for principal in matched.stdout.decode("utf-8").splitlines():
                verified = ssh_keygen("-Y", "verify", *policy, "-I", principal, "-n", namespace, *revocation, data=data)
                fingerprint = SSH_FINGERPRINT.search(verified.stdout.decode("utf-8"))
                if verified.returncode == 0 and fingerprint is not None:
                    return fingerprint[1]
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as error:
        raise SubmissionError(f"could not verify the SSH signature in {signature.name}") from error
    raise SubmissionError(f"{signature.name} has no valid authorized SSH signature for {namespace}")


def json_members(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def json_object(data: bytes, name: str) -> dict:
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=json_members, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as error:
        raise SubmissionError(f"{name} must contain one UTF-8 JSON object with unique members") from error
    if not isinstance(value, dict):
        raise SubmissionError(f"{name} must contain one UTF-8 JSON object")
    return value


def validate_record(record: dict, identity: dict, players: dict[str, str], evidence: dict[str, str]) -> None:
    expected = {**identity, "player-files": players, "evidence": evidence}
    for field, value in expected.items():
        if record.get(field) != value:
            raise SubmissionError(f"{RELEASE_RECORD} does not match the approved {field}")
    if record.get("redistribution") is not True:
        raise SubmissionError(f"{RELEASE_RECORD} must affirm redistribution")


def nonblank(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_evidence(statement: dict, player_digests: dict[str, str], required_claims: list[str]) -> None:
    if statement.get("_type") != STATEMENT_TYPE or statement.get("predicateType") != PREDICATE_TYPE:
        raise SubmissionError(f"{EVIDENCE_STATEMENT} must be an in-toto Statement v1 with the SCAI v0.3 predicate")
    subjects = statement.get("subject")
    if not isinstance(subjects, list) or len(subjects) != len(player_digests):
        raise SubmissionError(f"{EVIDENCE_STATEMENT} subject names and digests must match the player files")
    unmatched = player_digests.copy()
    for subject in subjects:
        name = subject.get("name") if isinstance(subject, dict) else None
        if not isinstance(name, str) or name not in unmatched or subject.get("digest") != {"sha256": unmatched[name]}:
            raise SubmissionError(f"{EVIDENCE_STATEMENT} subject names and digests must match the player files")
        del unmatched[name]

    predicate = statement.get("predicate")
    attributes = predicate.get("attributes") if isinstance(predicate, dict) else None
    if not isinstance(attributes, list):
        raise SubmissionError(f"{EVIDENCE_STATEMENT} must contain compatibility claims")
    claims = set()
    for item in attributes:
        claim = item.get("attribute") if isinstance(item, dict) else None
        if not isinstance(claim, str) or claim not in required_claims or claim in claims:
            raise SubmissionError(f"{EVIDENCE_STATEMENT} must contain one result per declared compatibility claim")
        claims.add(claim)
        conditions = item.get("conditions")
        if not isinstance(conditions, dict) or conditions.get("result") != "pass":
            raise SubmissionError(f"compatibility claim {claim!r} must pass")
        dependencies = conditions.get("dependencies")
        if (not nonblank(conditions.get("game")) or not nonblank(conditions.get("loader")) or not isinstance(dependencies, dict)
                or not all(nonblank(name) and nonblank(version) for name, version in dependencies.items())):
            raise SubmissionError(f"compatibility claim {claim!r} must identify game, loader and dependency versions")
    if claims != set(required_claims):
        raise SubmissionError(f"{EVIDENCE_STATEMENT} must contain one result per declared compatibility claim")


def unsafe_component(component: str) -> bool:
    return (not component or component.endswith((".", " "))
            or component.partition(".")[0].rstrip().upper() in WINDOWS_DEVICES
            or any(character in '\\:*?"<>|' or unicodedata.category(character) == "Cc" for character in component))


def zip_extra(data: bytes, archive_name: str, name: str) -> bytes | None:
    zip64 = None
    while data:
        kind, size = struct.unpack_from("<HH", data)
        field = data[4:4 + size]
        if len(field) != size:
            raise BadZipFile("incomplete extra field")
        if kind == 0x0001:  # ZIP64 sizes
            zip64 = field
        elif kind == 0x7075 and (len(field) < 6 or field[0] != 1 or field[5:].decode("utf-8") != name):  # Unicode path
            raise SubmissionError(f"archive {archive_name} contains conflicting archive path {name!r}")
        elif kind == 0x756E or (kind == 0x000D and size > 12):  # Unix link or device metadata
            raise SubmissionError(f"archive {archive_name} contains unsupported type metadata at {name!r}")
        data = data[4 + size:]
    return zip64


def check_zip_local_data(stream: BinaryIO, entry: ZipInfo, next_offset: int, name: str) -> None:
    stream.seek(entry.header_offset)
    signature, flags, compression, crc, compressed, uncompressed, name_size, extra_size = ZIP_LOCAL_HEADER.unpack(
        stream.read(ZIP_LOCAL_HEADER.size)
    )
    if signature != b"PK\x03\x04" or flags != entry.flag_bits or compression != entry.compress_type:
        raise BadZipFile("local header disagrees with central directory")
    stream.seek(name_size, os.SEEK_CUR)  # ZipFile.open checks the name against the central directory.
    zip64 = zip_extra(stream.read(extra_size), name, entry.orig_filename)
    if ZIP_UINT32_MAX in (compressed, uncompressed):
        if zip64 is None:
            raise BadZipFile("missing local ZIP64 sizes")
        uncompressed, compressed = struct.unpack_from("<QQ", zip64)
    data_end = stream.tell() + entry.compress_size
    length = next_offset - data_end
    if flags & 0x08:  # Sizes and CRC follow the compressed data.
        if length not in (12, 16, 20, 24):
            raise BadZipFile("invalid data descriptor length")
        stream.seek(data_end)
        descriptor = stream.read(length)
        if length in (16, 24):
            if not descriptor.startswith(b"PK\x07\x08"):
                raise BadZipFile("invalid data descriptor signature")
            descriptor = descriptor[4:]
        record = "<III" if len(descriptor) == 12 else "<IQQ"
        crc, compressed, uncompressed = struct.unpack(record, descriptor)
    elif length != 0:
        raise BadZipFile("unlisted local records")
    if (crc, compressed, uncompressed) != (entry.CRC, entry.compress_size, entry.file_size):
        raise BadZipFile("local sizes or CRC disagree with central directory")


def validate_archive(path: Path, required: list[str]) -> None:
    try:
        with path.open("rb") as stream, ZipFile(stream) as archive:
            entries = sorted(archive.infolist(), key=lambda entry: entry.header_offset)
            stream.seek(-ZIP_END.size - len(archive.comment), os.SEEK_END)
            signature, disk, central_disk, _, _, _, _, comment_size = ZIP_END.unpack(stream.read(ZIP_END.size))
            if (signature != b"PK\x05\x06" or disk != 0 or central_disk != 0 or comment_size != len(archive.comment)
                    or (entries and entries[0].header_offset != 0)):
                raise SubmissionError(f"archive {path.name} has data outside its ZIP records or spans multiple files")
            files: set[str] = set()
            directories: set[str] = set()
            parents: set[str] = set()
            paths: dict[str, tuple[str, bool]] = {}
            for entry in entries:
                name = entry.orig_filename
                directory = name.endswith("/")
                components = name.removesuffix("/").split("/")
                if any(unsafe_component(part) for part in components):
                    raise SubmissionError(f"archive {path.name} contains an unsafe archive path {name!r}")
                members = directories if directory else files
                if name in members:
                    raise SubmissionError(f"archive {path.name} contains duplicate archive path {name!r}")
                members.add(name)
                for length in range(1, len(components) + 1):
                    spelling = "/".join(components[:length])
                    parent = length < len(components)
                    if parent and not directory:
                        parents.add(spelling + "/")
                    key = unicodedata.normalize("NFC", spelling).casefold()
                    current = (spelling, parent or directory)
                    if paths.setdefault(key, current) != current:
                        raise SubmissionError(f"archive {path.name} contains conflicting archive path {name!r}")

                mode = stat.S_IFMT(entry.external_attr >> 16) if entry.create_system == 3 else 0
                expected_mode = stat.S_IFDIR if directory else stat.S_IFREG
                dos_flags = entry.external_attr & 0xFFFF
                dos_special = dos_flags & 0x408  # Volume labels and reparse points.
                if (mode not in (0, expected_mode) or dos_special or (not directory and dos_flags & 0x10)
                        or (directory and (entry.file_size or entry.CRC))):
                    raise SubmissionError(f"archive {path.name} contains unsupported type at {name!r}")
                if entry.filename != name:
                    raise SubmissionError(f"archive {path.name} contains conflicting archive path {name!r}")
                zip_extra(entry.extra, path.name, name)
            required_files = set(required)
            if files != required_files or directories - parents:
                missing = sorted(required_files - files)
                extra = sorted((files - required_files) | (directories - parents))
                raise SubmissionError(f"archive {path.name} file list differs from the declaration (missing {missing!r}, undeclared {extra!r})")
            offsets = [entry.header_offset for entry in entries[1:]] + [archive.start_dir]
            for entry, next_offset in zip(entries, offsets):
                check_zip_local_data(stream, entry, next_offset, path.name)
                with archive.open(entry) as contents:
                    while contents.read(1024 * 1024):
                        pass
    except (BadZipFile, EOFError, OSError, RuntimeError, ValueError, struct.error, lzma.LZMAError, zlib.error) as error:
        raise SubmissionError(f"archive {path.name} is not a readable ZIP") from error


def validate_submission(directory: Path, config: dict, *, repository: str, kind: str, tag_object: str, commit: str,
                        tag_fingerprint: str, allowed_signers: Path, revocation_file: Path | None = None) -> dict[str, str]:
    """Return the exact file names and SHA-256 digests approved for publication."""
    try:
        paths = {path.name: path for path in directory.iterdir()}
        expected = expected_assets(config)
        if paths.keys() != expected:
            missing = sorted(expected - paths.keys())
            extra = sorted(paths.keys() - expected)
            raise SubmissionError(f"the staged asset names differ from the declaration (missing {missing!r}, undeclared {extra!r})")
        if any(path.is_symlink() or not path.is_file() for path in paths.values()):
            raise SubmissionError("the staged assets must be regular files")
        digests = {name: sha256(path) for name, path in paths.items()}
        players = {name: digests[name] for name in config["files"]}
        evidence = {name: digests[name] for name in (EVIDENCE_STATEMENT, EVIDENCE_SIGNATURE)}

        record = paths[RELEASE_RECORD].read_bytes()
        if signed_fingerprint(record, paths[RELEASE_SIGNATURE], RELEASE_NAMESPACE, allowed_signers, revocation_file) != tag_fingerprint:
            raise SubmissionError(f"{RELEASE_RECORD} and the tag must be signed by the same SSH key")
        validate_record(json_object(record, RELEASE_RECORD),
                        {"repository": repository, "kind": kind, "tag-object": tag_object, "commit": commit}, players, evidence)

        statement = paths[EVIDENCE_STATEMENT].read_bytes()
        signed_fingerprint(statement, paths[EVIDENCE_SIGNATURE], EVIDENCE_NAMESPACE, allowed_signers, revocation_file)
        validate_evidence(json_object(statement, EVIDENCE_STATEMENT), players, config["claims"])
        archives = config.get("archives", {})
        for name in players:
            if name in archives:
                validate_archive(paths[name], archives[name])
            elif name.lower().endswith(ARCHIVE_SUFFIXES) or is_zipfile(paths[name]):
                raise SubmissionError(f"player file {name} requires an archive declaration")
    except OSError as error:
        raise SubmissionError("could not read the staged submission") from error
    return digests
