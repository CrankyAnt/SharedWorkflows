"""Prepare verified TestRunner evidence for an FS25 local-build release."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import HTTPRedirectHandler, build_opener
from zipfile import is_zipfile


GDN_DOWNLOADS = "https://gdn.giants-software.com/downloads.php"
VERSION = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2,3}"
RUNNER_BANNER = re.compile(
    rf"^Farming Simulator 25 TestRunner - Version ({VERSION}) - build date (\d{{4}}-\d\d-\d\d \d\d:\d\d)\r?$",
    re.MULTILINE,
)
CHECKS = frozenset({
    "DXTCheck", "MipMapCheck", "TextureCheck", "I3DCheck", "ModDescCheck", "PreFabCheck",
    "VehicleCheck", "PlaceableCheck", "MapCheck", "SlotCheck", "ObsoleteFiles", "PublicLuaCheck",
    "EditorCheck", "ShaderCheckEditor",
})
EDITOR_CHECKS = {"EditorCheck", "ShaderCheckEditor"}
RECEIPT = "receipt.json"
LOGS = {"TestRunner.log", "process.log"}


class EvidenceError(ValueError):
    """A check could not establish a passing result."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def file_path(path: Path) -> Path:
    require(path.is_file() and not path.is_symlink(), f"expected a regular file: {path}")
    return path.resolve(strict=True)


def local_directory(path: Path) -> Path:
    root = path.resolve(strict=True)
    require(root.is_dir(), f"expected a temporary directory: {root}")
    for ancestor in (root, *root.parents):
        require(not os.path.lexists(ancestor / ".git") and not (
            (ancestor / "HEAD").is_file() and (ancestor / "objects").is_dir() and (ancestor / "refs").is_dir()
        ), f"temporary directory must be outside Git repositories: {ancestor}")
    return root


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@contextmanager
def deny_zip_writes(path: Path) -> Iterator[None]:
    if sys.platform != "win32":
        yield
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    open_file.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING. TestRunner may read, while writes and deletion are blocked.
    handle = open_file(str(path), 0x80000000, 1, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise EvidenceError(f"cannot hold the release ZIP open for reading: {ctypes.WinError(ctypes.get_last_error())}")
    try:
        yield
    finally:
        close(handle)


def zip_state(path: Path) -> tuple:
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, file_digest(path))


def release_zip(path: Path) -> Path:
    source = file_path(path)
    require(source.suffix.lower() == ".zip" and source.name == path.name and is_zipfile(source),
            "expected the release ZIP under its shipping filename")
    return source


def read_editor_version(path: Path) -> str:
    require(sys.platform == "win32", "the licensed TestRunner run requires Windows")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference = 'Stop'; "
         "(Get-Item -LiteralPath $env:SHAREDWORKFLOWS_FS25_EDITOR).VersionInfo | "
         "ForEach-Object { '{0}.{1}.{2}.{3}' -f $_.ProductMajorPart, $_.ProductMinorPart, "
         "$_.ProductBuildPart, $_.ProductPrivatePart }"],
        env=os.environ | {"SHAREDWORKFLOWS_FS25_EDITOR": str(path)}, capture_output=True, check=False, timeout=30,
    )
    version = result.stdout.decode("ascii").strip()
    require(result.returncode == 0 and bool(re.fullmatch(VERSION, version)) and version != "0.0.0.0",
            "could not read the installed GIANTS Editor executable version")
    return version


def install_versions(game: Path, editor: Path, editor_version: Callable[[Path], str]) -> dict[str, str]:
    require((game / "FarmingSimulator2025.exe").is_file() and
            (game / "x64" / "FarmingSimulator2025Game.exe").is_file(), "expected an installed Farming Simulator 25 game")
    game_version = (game / "VERSION").read_text(encoding="utf-8-sig").strip()
    require(bool(re.fullmatch(VERSION, game_version)), "could not read the installed FS25 VERSION")
    return {"game": game_version, "editor": editor_version(editor)}


def run_testrunner(exe: Path, archive: Path, game: Path, editor: Path, directory: Path, timeout: float) -> dict:
    scratch = directory / "scratch"
    scratch.mkdir()
    command = [str(exe), str(archive), "-g", str(game), "-e", str(editor),
               "--outputPath", str(directory), "--logPath", str(directory), "--verbose", "--noPause", "--disableAutoOpen"]
    with (directory / "process.log").open("xb") as log:
        with subprocess.Popen(command, cwd=directory, env=os.environ | {
            "TEMP": str(scratch), "TMP": str(scratch), "TMPDIR": str(scratch),
        }, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT) as process:
            try:
                return {"exit_code": process.wait(timeout=timeout), "timed_out": False}
            except subprocess.TimeoutExpired:
                try:
                    if sys.platform == "win32":
                        subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                                       stdout=log, stderr=subprocess.STDOUT, check=False, timeout=10)
                except (OSError, subprocess.TimeoutExpired) as error:
                    log.write(f"\nCould not terminate the TestRunner process tree: {error}\n".encode("utf-8"))
                finally:
                    if process.poll() is None:
                        process.kill()
                return {"exit_code": process.wait(), "timed_out": True}


def evidence_files(directory: Path) -> dict[str, bytes]:
    return {
        path.name: file_path(path).read_bytes() for path in directory.iterdir()
        if path.suffix.lower() in {".xml", ".html", ".log"} or path.name.startswith("testResult_")
    }


def evidence_digests(files: dict[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def single_element(parent: ET.Element, tag: str) -> ET.Element:
    elements = parent.findall(tag)
    require(len(elements) == 1, f"XML report must contain one {tag}")
    return elements[0]


def log_entry(log: str, message: str) -> str:
    matches = re.findall(rf"^\d\d:\d\d:\d\d INFO {re.escape(message)}(.+)$", log, re.MULTILINE)
    require(len(matches) == 1, f"TestRunner log must record one {message.strip()}")
    return matches[0]


def verify_xml(raw: bytes, game: Path, editor: Path, unpacked: Path, output: Path, version: str, build: str) -> None:
    try:
        report = ET.fromstring(raw)
    except ET.ParseError as error:
        raise EvidenceError(f"TestRunner XML report is malformed: {error}") from error
    require(report.tag == "testResult", "XML report has an unexpected root")
    metadata = single_element(report, "metaData")
    require(single_element(metadata, "version").text == version and
            bool(re.fullmatch(re.escape(build) + r":\d\d", single_element(metadata, "builddate").text or "")),
            "TestRunner version or build disagrees between the XML report and log")
    config = single_element(metadata, "config")
    for element, expected in (("testdatapath", unpacked), ("gamepath", game), ("output/directory", output)):
        require(Path(single_element(config, element).text or "") == expected,
                f"XML report {element} disagrees with the run")
    result = single_element(report, "results")
    require(result.get("testrunOutcome") == "PASS", "TestRunner XML overall outcome is not PASS")
    for tag, count in (("dataCollectorResults", 6), ("moduleResults", len(CHECKS) + 1)):
        group = single_element(result, tag)
        passing_counts = {"outcome": "PASS", "total": str(count), "failed": "0", "succeeded": str(count)}
        require(group.attrib == passing_counts, f"XML report {tag} does not show all {count} checks passing")
    modules = single_element(result, "moduleResults")
    groups = modules.findall("testGroup")
    require(Counter(group.get("name") for group in groups) == Counter(CHECKS) and
            all(group.get("passed") == "True" and group.find("errors") is None for group in groups),
            "XML report does not show every expected test group passing exactly once")
    require(len(modules) == len(CHECKS) + 1 and single_element(modules, "descriptionExample").get("name") == "DescBuilder",
            "XML report is missing the expected DescBuilder result or has extra modules")
    for group in groups:
        if group.get("name") in EDITOR_CHECKS:
            require(Path(single_element(group, "editorPath").text or "") == editor,
                    "XML report Editor path disagrees with the run")


def verify_evidence(files: dict[str, bytes], record: dict) -> tuple[str, str]:
    xml = [name for name in files if name.lower().endswith(".xml")]
    html = [name for name in files if name.lower().endswith(".html")]
    require(len(xml) == len(html) == 1 and set(files) == LOGS | set(xml + html),
            "expected one XML report, one HTML report and both original logs")
    log = files["TestRunner.log"].decode("utf-8-sig").replace("\r\n", "\n")
    process = files["process.log"].decode("utf-8-sig", errors="replace")
    banners = RUNNER_BANNER.findall(log)
    require(len(banners) == 1 and RUNNER_BANNER.findall(process) == banners,
            "the TestRunner version and build must agree in both logs")
    version, build = banners[0]
    finished = re.findall(r"^\d\d:\d\d:\d\d INFO root - Finished execution$", log, re.MULTILINE)
    require(len(finished) == 1 and log.rstrip().endswith(finished[0]), "TestRunner log is missing a final completion marker")
    require(not re.search(r"SKIP_GUI_PROGRAMS|INFO (?:EditorCheck|ShaderCheckEditor) - Skipping\b", log, re.I),
            "TestRunner skipped Editor checks")
    game, editor = Path(record["game_path"]), Path(record["editor_path"])
    require(Path(log_entry(log, "Config - Config.game_path: ")) == game and
            Path(log_entry(log, "Config - Config.editor_path: ")) == editor,
            "TestRunner log game or Editor path disagrees with the run")
    output = Path(log_entry(log, "Config - Config.output_dir: "))
    unpacked = Path(log_entry(log, "Config - Config.test_data_path: "))
    require(output == Path(record["output_path"]) and
            bool(re.fullmatch(re.escape(Path(record["zip"]["name"]).stem) + r"_tmp_[0-9]+", unpacked.name)),
            "TestRunner log output or unpacked ZIP name disagrees with the run")
    for name in xml + html:
        require(bool(files[name]) and f"INFO TestRunner - Saving test result to '{(output / name).as_posix()}'" in log,
                f"TestRunner log does not identify the original report {name}")
    verify_xml(files[xml[0]], game, editor, unpacked, output, version, build)
    require(xml[0] == f"testResult_{unpacked.name}_PASS.xml" and html[0] == f"testResult_{unpacked.name}_PASS.html",
            "TestRunner report names disagree with the tested ZIP and passing outcome")
    statuses = re.findall(r"^\d\d:\d\d:\d\d INFO AbstractModule - module (\w+) result: (\w+)$", log, re.MULTILINE)
    require(Counter(statuses) == Counter((name, "SUCCESS") for name in CHECKS | {"DescBuilder"}),
            "TestRunner log does not show every expected module passing exactly once")
    for name in EDITOR_CHECKS:
        finished_editor = re.search(rf"INFO {name} - .*Editor finished executing lua code", log)
        require(bool(finished_editor) or f"INFO {name} - No i3d files to check." in log,
                f"TestRunner log does not show completion of {name}")
    return version, build


def require_finished(outcome: dict) -> None:
    require(outcome.get("timed_out") is False, "TestRunner timed out or has no recorded outcome")
    code = outcome.get("exit_code")
    require(type(code) is int and code == 0, f"TestRunner exited with code {code}")


def test_run(args: argparse.Namespace, editor_version: Callable[[Path], str]) -> Path:
    root = local_directory(args.temp_root)
    directory = Path(tempfile.mkdtemp(prefix="fs25-testrunner-", dir=root))
    receipt = directory / RECEIPT
    record: dict = {"schema": 1, "mode": "full", "process": {"exit_code": None, "timed_out": False}, "files": {}}
    try:
        archive, runner, editor = release_zip(args.zip), file_path(args.testrunner), file_path(args.editor)
        game = args.game.resolve(strict=True)
        record.update(game_path=str(game), editor_path=str(editor), output_path=str(directory))
        record["versions"] = install_versions(game, editor, editor_version)
        runner_digest = file_digest(runner)
        record["testrunner"] = {"name": runner.name, "sha256": runner_digest}
        with deny_zip_writes(archive):
            before = zip_state(archive)
            record["zip"] = {"name": archive.name, "sha256": before[-1]}
            try:
                record["process"] = run_testrunner(runner, archive, game, editor, directory, args.timeout)
            finally:
                files = evidence_files(directory)
                record["files"] = evidence_digests(files)
                observed = RUNNER_BANNER.findall(files.get("process.log", b"").decode("utf-8-sig", errors="replace"))
                if len(observed) == 1:
                    version, build = observed[0]
                    record["testrunner"].update(version=version, build=build)
            require(zip_state(archive) == before, "release ZIP changed during TestRunner execution")
        require(file_digest(runner) == runner_digest, "TestRunner executable changed during the run")
        require(install_versions(game, editor, editor_version) == record["versions"],
                "game or Editor version changed during the run")
        require_finished(record["process"])
        verify_evidence(files, record)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        record["failure"] = str(error)
        raise EvidenceError(f"{error}. Run evidence: {receipt}") from error
    finally:
        receipt.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n")
    return receipt


class GdnListing(HTMLParser):
    """Read the rows of the GDN Modding table, including their download links."""

    def __init__(self) -> None:
        super().__init__()
        self.heading: str | None = None
        self.modding = False
        self.in_table = False
        self.tables = 0
        self.row: list[str] | None = None
        self.cell: str | None = None
        self.links: list[str] = []
        self.rows: list[tuple[list[str], list[str]]] = []

    def handle_starttag(self, tag, attrs) -> None:
        if tag == "h2":
            self.heading = ""
        if tag == "table" and self.modding:
            self.in_table = True
            self.tables += 1
        if self.in_table and tag == "tr":
            require(self.row is None, "GDN Modding table has a malformed row")
            self.row = []
            self.links = []
        if self.row is not None and tag in {"td", "th"}:
            require(self.cell is None, "GDN Modding table has a malformed cell")
            self.cell = ""
        if self.cell is not None and tag == "a":
            self.links.append(dict(attrs).get("href") or "")

    def handle_endtag(self, tag) -> None:
        if tag == "h2" and self.heading is not None:
            self.modding = self.heading.strip() == "Modding"
            self.heading = None
        if tag in {"td", "th"} and self.cell is not None:
            assert self.row is not None
            self.row.append(" ".join(self.cell.split()))
            self.cell = None
        if tag == "tr" and self.row is not None:
            require(self.cell is None, "GDN Modding table has an incomplete cell")
            self.rows.append((self.row, self.links))
            self.row = None
        if tag == "table" and self.in_table:
            require(self.row is None, "GDN Modding table has an incomplete row")
            self.in_table = False

    def handle_data(self, data) -> None:
        if self.heading is not None:
            self.heading += data
        if self.cell is not None:
            self.cell += data


def newest_runner(html: str) -> str:
    listing = GdnListing()
    listing.feed(html)
    listing.close()
    require(listing.tables == 1 and not listing.in_table, "GDN downloads listing has no unambiguous Modding table")
    versions = {}
    download_ids = set()
    for cells, links in listing.rows:
        if not cells or not re.search(r"test\s*runner", cells[0], re.I):
            continue
        product = re.fullmatch(rf"Farming Simulator 25 Test Runner v({VERSION})", cells[0])
        fs25 = len(cells) > 1 and bool(re.match(r"FS25\b", cells[1]))
        if not fs25 and not re.search(r"(?:Farming Simulator 25|FS25)\b", cells[0], re.I):
            continue
        if product is None:
            raise EvidenceError("GDN downloads listing has an unrecognised FS25 TestRunner product name")
        require(fs25 and len(cells) == 5 and cells[2] == "Windows" and
                len(links) == 1 and bool(re.fullmatch(r"download\.php\?downloadId=[1-9][0-9]*", links[0])),
                "GDN downloads listing has an unrecognised FS25 TestRunner row")
        version = product[1]
        number = tuple(map(int, version.split(".")))
        require(number not in versions and links[0] not in download_ids,
                "GDN downloads listing has ambiguous FS25 TestRunner rows")
        versions[number] = version
        download_ids.add(links[0])
    require(bool(versions), "GDN downloads listing contains no FS25 TestRunner release")
    return versions[max(versions)]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_downloads() -> str:
    try:
        with build_opener(NoRedirect).open(GDN_DOWNLOADS, timeout=15) as response:
            return response.read(2_000_001).decode(response.headers.get_content_charset() or "utf-8")
    except (OSError, UnicodeError, LookupError) as error:
        raise EvidenceError(f"could not read the official GDN downloads listing: {error}") from error


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "receipt contains duplicate fields")
    return result


def checked_receipt(path: Path) -> dict:
    require(path.is_file(), f"receipt is missing: {path}")
    receipt = json.loads(file_path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    require(isinstance(receipt, dict) and type(receipt.get("schema")) is int and receipt["schema"] == 1 and
            receipt.get("mode") == "full", "receipt does not record a supported full TestRunner run")
    require("failure" not in receipt, f"receipt records a failed run: {receipt.get('failure')}")
    for name in ("zip", "testrunner", "versions", "process", "files"):
        require(isinstance(receipt.get(name), dict), f"receipt is missing {name} evidence")
    for name in ("game_path", "editor_path", "output_path"):
        require(isinstance(receipt.get(name), str) and Path(receipt[name]).is_absolute(), f"receipt is missing {name}")
    for name, source in (("game", receipt["versions"]), ("editor", receipt["versions"]),
                         ("version", receipt["testrunner"])):
        require(isinstance(source.get(name), str) and bool(re.fullmatch(VERSION, source[name])),
                f"receipt is missing the tested {name} version")
    runner = receipt["testrunner"]
    require(isinstance(runner.get("name"), str) and bool(runner["name"]) and
            isinstance(runner.get("sha256"), str) and bool(re.fullmatch(r"[a-f0-9]{64}", runner["sha256"])),
            "receipt is missing the TestRunner executable identity")
    require_finished(receipt["process"])
    return receipt


def prepare(args, fetch_gdn) -> dict:
    record = checked_receipt(args.receipt)
    archive = release_zip(args.zip)
    with deny_zip_writes(archive):
        before = zip_state(archive)
        require(archive.name == record["zip"].get("name"), "release ZIP name changed since the run")
        require(before[-1] == record["zip"].get("sha256"), "release ZIP digest changed since the run")
        files = evidence_files(args.receipt.parent)
        actual = evidence_digests(files)
        expected = record["files"]
        differences = sorted(name for name in actual.keys() | expected.keys() if actual.get(name) != expected.get(name))
        require(not differences, "saved report or log changed, is missing or is extra: " + ", ".join(differences))
        version, build = verify_evidence(files, record)
        require((version, build) == (record["testrunner"]["version"], record["testrunner"].get("build")),
                "receipt TestRunner version or build disagrees with the run")
        listing = fetch_gdn()
        require(len(listing) <= 2_000_000, "GDN downloads listing is too large to verify")
        current = newest_runner(listing)
        require(current == version, f"GDN lists {current} as newest, but this ZIP was tested with {version}. Retest with {current}")
        require(zip_state(archive) == before, "release ZIP changed during preparation")
    return {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": archive.name, "digest": {"sha256": before[-1]}}],
        "predicateType": "https://in-toto.io/attestation/scai/v0.3",
        "predicate": {"attributes": [{
            "attribute": "fs25-testrunner-pass",
            "conditions": {"result": "pass", "game": record["versions"]["game"], "loader": version,
                           "dependencies": {"GIANTS Editor": record["versions"]["editor"]}},
        }]},
    }


def main(argv: list[str] | None = None, *, editor_version=read_editor_version, fetch_gdn=fetch_downloads) -> int:
    parser = argparse.ArgumentParser(description=__doc__, prog="fs25-testrunner")
    commands = parser.add_subparsers(dest="command", required=True)
    test = commands.add_parser("test", help="run full TestRunner and record local evidence")
    prepare_command = commands.add_parser("prepare", help="verify the run and print an unsigned compatibility statement")
    for command in (test, prepare_command):
        command.add_argument("--zip", type=Path, required=True)
    for name in ("testrunner", "game", "editor", "temp-root"):
        test.add_argument("--" + name, type=Path, required=True)
    test.add_argument("--timeout", type=float, default=300, help="TestRunner timeout in seconds (default: 300)")
    prepare_command.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "test":
            require(math.isfinite(args.timeout) and args.timeout > 0, "timeout must be a positive number of seconds")
            print(test_run(args, editor_version))
        else:
            print(json.dumps(prepare(args, fetch_gdn), indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"fs25-testrunner: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
