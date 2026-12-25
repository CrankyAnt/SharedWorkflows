"""The recording step's check on the neutral event files of a Windows ETW recording: attribution by process id, the
additions of a pull-request run, and the report of the stop and parse time."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path, PureWindowsPath
from unittest import mock

from tests.recording_fixtures import ETW_RECORDINGS, ROOT, RecordingFixture, copy_recording, load_recording, suite
from tests.test_suite_selection_recording_classification import ENTRIES, WINDOWS_FILES, classification_fixture

RECORDED = ETW_RECORDINGS / "classification" / "first"
NODE_RECORDED = ETW_RECORDINGS / "node"
SELECTION = ROOT / "actions" / "suite-selection" / "suite_selection.py"

# A Python entry file that runs a script under node, which looks up a module beside it, an absent one there and an
# absent package, and reads a data file; node has no lookup report.
NODE_FILES = {
    "tests/node_run.py": """\
        import subprocess
        subprocess.run(["node", "tests/js/main.js"], check=True)
        """,
    "tests/js/main.js": """\
        const fs = require("fs");
        const helper = require("./lib/helper");
        for (const name of ["./lib/optional", "absent-package"]) {
          try { require(name); } catch (error) { if (error.code !== "MODULE_NOT_FOUND") throw error; }
        }
        console.log(helper.value, fs.readFileSync("data/input.txt", "utf8").trim());
        """,
    "tests/js/lib/helper.js": "module.exports = { value: 1 };\n", "tests/js/lib/unused.js": "", "data/input.txt": "input\n",
}
NODE_ENTRIES = ["tests/node_run.py"]


def node_fixture(cleanup) -> RecordingFixture:
    """The fixture repository of a Node process without a lookup report, with one suite selected per entry file and
    empty lists."""
    return RecordingFixture(cleanup, NODE_FILES, [suite("node", NODE_ENTRIES, entry_selection=True, paths=[], setups=["python"],
                                                        entry_paths={entry: [] for entry in NODE_ENTRIES})])


def recorded_fixture(cleanup) -> RecordingFixture:
    fixture = classification_fixture(cleanup, WINDOWS_FILES)
    copy_recording(RECORDED, fixture.output)
    return fixture


def entries(fixture: RecordingFixture) -> dict[str, dict]:
    return {item["entry"]: {key: value for key, value in item["reads"].items() if key != "whole_tree_commands"}
            for item in fixture.full_result()["entries"]}


def units(output: Path) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted((output / "units").glob("*.json"))]


def rewrite_events(output: Path, keep) -> None:
    events = output / "events.tsv"
    lines = events.read_text(encoding="utf-8").splitlines(keepends=True)
    events.write_text("".join(line for line in lines if keep(line.rstrip("\n").split("\t", 3))), encoding="utf-8", newline="\n")


def rewrite_first_clone(output: Path, command) -> str:
    """Give the first start of a ``git clone`` the command line that ``command`` makes of its own, or none for None, and
    return its process id."""
    events = output / "events.tsv"
    lines = events.read_text(encoding="utf-8").split("\n")
    index = next(index for index, line in enumerate(lines) if "\tstart\t" in line and " clone " in line)
    parts = lines[index].split("\t")
    changed = command(parts[4])
    lines[index] = "\t".join(parts[:4] + ([] if changed is None else [changed]))
    events.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return parts[0]


class RecordedEventFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = recorded_fixture(cls.addClassCleanup)
        cls.checked = cls.fixture.check()
        assert cls.checked.returncode == 0, cls.checked.stdout + cls.checked.stderr
        cls.reads = entries(cls.fixture)

    def test_every_entry_file_ran_as_its_own_process_with_an_empty_bytecode_cache(self) -> None:
        records = [record for record in units(self.fixture.output) if record["kind"] == "entry"]
        self.assertEqual(sorted(ENTRIES), sorted(record["name"] for record in records))
        self.assertEqual(len(records), len({record["pid"] for record in records}))
        self.assertEqual(len(records), len({record["cache"] for record in records}))
        # Each entry file probed its helper's bytecode in its own cache, because no earlier entry had compiled it; the
        # interpreter is a child of the virtual environment's launcher, the entry file's own process.
        events = (self.fixture.output / "events.tsv").read_text(encoding="utf-8")
        for record in records:
            if record["name"] in ("tests/imports.py", "tests/imports_only.py"):
                cache = record["cache"][2:].lower()
                self.assertTrue([line for line in events.splitlines() if "\tabsent\t" in line and cache in line.lower()
                                 and line.lower().endswith(".pyc")], record["name"])

    def test_a_recording_of_the_hosted_runner_is_complete(self) -> None:
        self.assertEqual(dict.fromkeys(ENTRIES), {item["entry"]: item["incomplete_recording"] for item in self.fixture.full_result()["entries"]})

    def test_reads_are_attributed_to_entry_files_by_process_id(self) -> None:
        # tests/copy.py and tests/worktree.py copy the fixture, and git reads every file of each copy, tests/no_copies.py
        # copies lib/, and tests/lookups.py imports scripts/tool.py; the other entry files read their own, and tests/stats.py
        # only stats data/stat.txt, so no entry file reads it.
        others = {entry: reads for entry, reads in self.reads.items()
                  if entry not in ("tests/copy.py", "tests/worktree.py", "tests/no_copies.py", "tests/lookups.py")}
        owners = {path: [entry for entry, reads in others.items() if path in reads["paths"]]
                  for path in ("data/stat.txt", "scripts/tool.py", "kept.log", "lib/copied.txt")}
        self.assertEqual({"data/stat.txt": [], "scripts/tool.py": ["tests/sources.py"], "kept.log": ["tests/ignored.py"],
                          "lib/copied.txt": []}, owners)
        self.assertIn("lib/copied.txt", self.reads["tests/copy.py"]["paths"])
        for entry, reads in others.items():
            self.assertEqual([entry], [other for other in ENTRIES if other in reads["paths"]])

    def test_a_child_process_belongs_to_the_entry_file_whose_root_process_started_it(self) -> None:
        # The listing of lib/ in tests/imports.py comes from its child process; tests/no_copies.py lists lib/ to copy it, and
        # tests/lookups.py lists it with its own code beside its import from it.
        self.assertIn("lib", self.reads["tests/imports.py"]["directory_memberships"])
        self.assertEqual(["tests/imports.py", "tests/lookups.py", "tests/no_copies.py"],
                         sorted(entry for entry, reads in self.reads.items() if "lib" in reads["directory_memberships"]))

    def test_a_root_process_without_a_start_event_forms_its_own_group(self) -> None:
        fixture = recorded_fixture(self.addCleanup)
        # A root process whose id another process had earlier joins that process's unit without its start event, so only
        # the roots whose id starts no other process lose theirs.
        started = [line.split("\t", 3)[:2] for line in (fixture.output / "events.tsv").read_text(encoding="utf-8").splitlines()
                   if line.split("\t", 3)[2:3] == ["start"]]
        roots = {(str(record["pid"]), str(record["launcher"])) for record in units(fixture.output)
                 if [pid for pid, _ in started].count(str(record["pid"])) == 1}
        before = (fixture.output / "events.tsv").read_text(encoding="utf-8").count("\n")
        rewrite_events(fixture.output, lambda parts: not (parts[2] == "start" and (parts[0], parts[1]) in roots))
        self.assertLess((fixture.output / "events.tsv").read_text(encoding="utf-8").count("\n"), before)
        checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertEqual(self.reads, entries(fixture))

    def test_check_reports_how_long_the_stop_and_the_parse_took(self) -> None:
        self.assertRegex(self.checked.stdout, r"Stopped the ETW session in \d+\.\d\d s \(the consumer drained it in \d+ ms: \d+ events, "
                                              r"\d+ lines, none lost\); parsed and classified the event file in \d+\.\d\d s\.")
        self.assertIn("parsed and classified the event file", self.fixture.summary.read_text(encoding="utf-8"))

    def test_a_pull_request_run_names_the_additions_of_a_recorded_event_file(self) -> None:
        fixture = recorded_fixture(self.addCleanup)
        settings = json.loads((fixture.output / "recording.json").read_text(encoding="utf-8"))
        (fixture.output / "recording.json").write_text(json.dumps(dict(settings, mode="pull-request")), encoding="utf-8")
        stored = {entry: reads["paths"] for entry, reads in self.reads.items()}
        stored["tests/ignored.py"] = [path for path in stored["tests/ignored.py"] if path != "kept.log"]
        fixture.write_suites([suite("all", ENTRIES, entry_selection=True, paths=[], entry_paths=stored)])
        checked = fixture.check()
        self.assertEqual(1, checked.returncode, checked.stdout + checked.stderr)
        [change] = fixture.additions()["suites"]
        self.assertEqual(["kept.log"], change["entries"]["tests/ignored.py"]["paths"])
        self.assertIn("`all`: `tests/ignored.py` | path `kept.log` |", fixture.summary.read_text(encoding="utf-8"))

    def test_a_git_start_without_its_command_line_fails_the_check_and_names_the_process(self) -> None:
        fixture = recorded_fixture(self.addCleanup)
        pid = rewrite_first_clone(fixture.output, lambda command: None)
        checked = fixture.check()
        self.assertEqual(2, checked.returncode, checked.stdout + checked.stderr)
        self.assertIn(f"the recording holds no command line of process {pid} (", checked.stderr)

    def test_a_clone_with_a_relative_path_in_an_unknown_working_directory_fails_the_check_and_names_it(self) -> None:
        # The started git process has no working directory in the event file; only an entry file's root process has.
        fixture = recorded_fixture(self.addCleanup)
        pid = rewrite_first_clone(fixture.output, lambda command: command.rsplit(" ", 1)[0] + " copy")
        checked = fixture.check()
        self.assertEqual(2, checked.returncode, checked.stdout + checked.stderr)
        self.assertIn(f"process {pid} ran `git clone -q ", checked.stderr)
        self.assertIn(" copy` with a relative source or destination in a working directory that the recording does not know",
                      checked.stderr)

    def test_a_session_that_lost_events_fails_the_check(self) -> None:
        fixture = recorded_fixture(self.addCleanup)
        log = fixture.output / "logs" / "etw.log"
        log.write_text(log.read_text(encoding="utf-8").replace(" lost=0", " lost=3"), encoding="utf-8")
        checked = fixture.check()
        self.assertEqual(2, checked.returncode)
        self.assertIn("lost 3 events", checked.stderr)


def exited_pid() -> int:
    """The process id of a process that has exited."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def consumer_recording(cleanup, log: str, pid: int, started: object) -> RecordingFixture:
    """The recorded fixture with ``log`` as the consumer's log and ``pid`` and ``started`` as the consumer that start
    stored."""
    fixture = recorded_fixture(cleanup)
    (fixture.output / "logs" / "etw.log").write_text(log, encoding="utf-8")
    settings = json.loads((fixture.output / "recording.json").read_text(encoding="utf-8"))
    (fixture.output / "recording.json").write_text(json.dumps(dict(settings, consumer=pid, consumer_started=started)), encoding="utf-8")
    return fixture


CRASH = "Unhandled exception. System.InvalidOperationException: the session ended"


class ConsumerStopTests(unittest.TestCase):
    """How check stops the ETW consumer that start left running, and what it says when the consumer does not stop."""

    def test_a_consumer_that_ended_without_its_summary_line_fails_the_check_at_once_and_names_its_pid_and_log(self) -> None:
        pid = exited_pid()
        fixture = consumer_recording(self.addCleanup, CRASH + "\n", pid, 1)
        began = time.monotonic()
        checked = fixture.check()
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(2, checked.returncode, checked.stdout + checked.stderr)
        self.assertIn(f"the ETW consumer (process {pid}) ended before the stop", checked.stderr)
        self.assertIn(CRASH, checked.stderr)

    def test_a_recording_error_reaches_the_step_s_outputs_as_its_message(self) -> None:
        pid = exited_pid()
        fixture = consumer_recording(self.addCleanup, CRASH + "\nat EtwConsumer.Main()\n", pid, 1)
        outputs = fixture.base / "outputs.txt"
        checked = fixture.run("check", "--output", str(fixture.output), "--suites", "suites.json", "--github-output", str(outputs))
        self.assertEqual(2, checked.returncode, checked.stdout + checked.stderr)
        lines = outputs.read_text(encoding="utf-8").split("\n")
        self.assertRegex(lines[0], r"^error<<ERROR_[0-9a-f]{16}$")
        delimiter = lines[0].split("<<", 1)[1]
        end = lines.index(delimiter)
        self.assertEqual(checked.stderr.rstrip("\n"), "\n".join(lines[1:end]))
        self.assertEqual([""], lines[end + 1:], "the delimiter ends the file's last line")

    def test_a_consumer_that_ended_after_its_summary_line_passes_the_check(self) -> None:
        log = (RECORDED / "logs" / "etw.log").read_text(encoding="utf-8")
        fixture = consumer_recording(self.addCleanup, log, exited_pid(), 1)
        checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertIn("Stopped the ETW session in ", checked.stdout)
        self.assertEqual(entries(self.recorded()), entries(fixture))

    def recorded(self) -> RecordingFixture:
        fixture = recorded_fixture(self.addCleanup)
        checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        return fixture

    def test_another_process_under_the_consumer_s_pid_counts_as_the_ended_consumer(self) -> None:
        # The test's own process runs under the stored id, with a start time other than the stored one.
        pid = os.getpid()
        fixture = consumer_recording(self.addCleanup, "", pid, 1)
        began = time.monotonic()
        checked = fixture.check()
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(2, checked.returncode, checked.stdout + checked.stderr)
        self.assertIn(f"the ETW consumer (process {pid}) ended before the stop; its log ", checked.stderr)
        self.assertIn("etw.log is empty", checked.stderr)

    def in_process_check(self, fixture: RecordingFixture, wait: float, runs=None) -> tuple[int, str]:
        """Run check in this process with ``wait`` seconds in place of the consumer's 60 s, and ``runs`` in place of
        the look at its process when given; return its exit status and standard error."""
        recording = load_recording()
        etw = recording.platform_recording(etw=True)
        error = io.StringIO()
        with mock.patch.object(etw, "ETW_WAIT_SECONDS", wait), contextlib.redirect_stderr(error), contextlib.ExitStack() as stack:
            if runs is not None:
                stack.enter_context(mock.patch.object(etw, "consumer_runs", side_effect=runs))
            status = recording.main(["check", "--root", str(fixture.root), "--output", str(fixture.output),
                                     "--suites", str(fixture.root / "suites.json")])
        return status, error.getvalue()

    def test_a_consumer_that_still_runs_after_the_wait_fails_the_check_and_names_its_pid_and_log(self) -> None:
        etw = load_recording().platform_recording(etw=True)
        self.assertEqual(60, etw.ETW_WAIT_SECONDS)
        # The test's own process stands in for a consumer that ignores the stop file.
        pid = os.getpid()
        fixture = consumer_recording(self.addCleanup, "Session started\n", pid, etw.process_started(pid))
        began = time.monotonic()
        status, error = self.in_process_check(fixture, 0.5)
        self.assertGreaterEqual(time.monotonic() - began, 0.5)
        self.assertEqual(2, status, error)
        self.assertTrue((fixture.output / "logs" / "etw.stop").is_file())
        self.assertIn(f"the ETW consumer (process {pid}) still runs 0.5 s after the stop; its log ", error)
        self.assertIn("Session started", error)

    def test_a_consumer_that_ends_after_the_stop_without_its_summary_line_fails_the_check_at_once(self) -> None:
        pid = os.getpid()
        fixture = consumer_recording(self.addCleanup, CRASH + "\n", pid, 1)
        status, error = self.in_process_check(fixture, 60, runs=[True, False])
        self.assertEqual(2, status, error)
        self.assertTrue((fixture.output / "logs" / "etw.stop").is_file())
        self.assertIn(f"the ETW consumer (process {pid}) ended after the stop without writing its summary line; its log ", error)
        self.assertIn(CRASH, error)

    def test_a_process_is_the_consumer_only_under_its_pid_with_its_start_time(self) -> None:
        etw = load_recording().platform_recording(etw=True)
        started = etw.process_started(os.getpid())
        self.assertIsNotNone(started)
        self.assertEqual(started, etw.process_started(os.getpid()))
        self.assertIsNone(etw.process_started(exited_pid()))
        self.assertTrue(etw.consumer_runs({"consumer": os.getpid(), "consumer_started": started}))
        self.assertFalse(etw.consumer_runs({"consumer": os.getpid(), "consumer_started": started + 1}))


class AttributionTests(unittest.TestCase):
    """Attribution on a written neutral event file, where a process id returns for another process."""

    def test_a_reused_process_id_belongs_to_the_process_of_its_latest_start(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": "", "tests/b.py": "", "lib/a.txt": "", "lib/b.txt": ""},
                                   [suite("a", ["tests/a.py", "tests/b.py"], entry_selection=True, paths=[],
                                          entry_paths={"tests/a.py": [], "tests/b.py": []})])
        copy_recording(RECORDED, fixture.output)
        shutil.rmtree(fixture.output / "lookups")  # the written event file's processes have no lookup reports
        settings = json.loads((fixture.output / "recording.json").read_text(encoding="utf-8"))
        root = settings["roots"][0]
        device, drive = next((device, drive) for device, drive in settings["devices"].items() if drive == root[:2])
        prefix = device + root[2:]
        record = json.loads(next((fixture.output / "units").glob("*.json")).read_text(encoding="utf-8"))
        for path in (fixture.output / "units").glob("*.json"):
            path.unlink()
        for unit, entry, pid, launcher in (("1-a", "tests/a.py", 100, 10), ("2-b", "tests/b.py", 200, 20)):
            (fixture.output / "units" / f"{unit}.json").write_text(json.dumps(dict(record, unit=unit, name=entry, pid=pid, launcher=launcher,
                                                                                  command=["python.exe", entry], cwd=root)), encoding="utf-8")
        lines = [("100", "10", "start", "C:\\Python\\python.exe"), ("300", "100", "start", "C:\\Python\\python.exe"),
                 ("300", "100", "open", prefix + "\\lib\\a.txt"),
                 ("200", "20", "start", "C:\\Python\\python.exe"), ("300", "200", "start", "C:\\Python\\python.exe"),
                 ("300", "200", "open", prefix + "\\lib\\b.txt")]
        (fixture.output / "events.tsv").write_text("".join("\t".join(line) + "\n" for line in lines), encoding="utf-8", newline="\n")
        checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertEqual({"tests/a.py": ["lib/a.txt"], "tests/b.py": ["lib/b.txt"]},
                         {item["entry"]: item["reads"]["paths"] for item in fixture.full_result()["entries"]})

    def test_two_units_sharing_a_reused_root_process_id_do_not_merge_reads(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/a.py": "", "tests/b.py": "", "lib/a.txt": "", "lib/b.txt": ""},
                                     [suite("a", ["tests/a.py", "tests/b.py"], entry_selection=True, paths=[],
                                            entry_paths={"tests/a.py": [], "tests/b.py": []})])
        recording.unit("1-a", "tests/a.py", 100, 10, ["python.exe", "tests/a.py"])
        recording.unit("2-b", "tests/b.py", 100, 20, ["python.exe", "tests/b.py"])
        recording.events([("100", "10", "open", recording.prefix + "\\lib\\a.txt"),
                          ("100", "10", "stop", ""),
                          ("100", "20", "start", PYTHON),
                          ("100", "20", "open", recording.prefix + "\\lib\\b.txt")])
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertEqual({"tests/a.py": ["lib/a.txt"], "tests/b.py": ["lib/b.txt"]},
                         {item["entry"]: item["reads"]["paths"] for item in recording.fixture.full_result()["entries"]})

    def test_a_stopped_process_whose_id_is_reused_does_not_merge_into_the_earlier_unit(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/a.py": "", "lib/a.txt": "", "lib/b.txt": ""},
                                     [suite("a", ["tests/a.py"], entry_selection=True, paths=[], entry_paths={"tests/a.py": []})])
        recording.unit("1-a", "tests/a.py", 100, 10, ["python.exe", "tests/a.py"])
        recording.events([("100", "10", "start", PYTHON), ("300", "100", "start", PYTHON),
                          ("300", "100", "open", recording.prefix + "\\lib\\a.txt"),
                          ("300", "100", "stop", ""),
                          ("300", "999", "open", recording.prefix + "\\lib\\b.txt")])
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertEqual({"tests/a.py": ["lib/a.txt"]},
                         {item["entry"]: item["reads"]["paths"] for item in recording.fixture.full_result()["entries"]})

    def test_a_child_start_after_its_parent_stops_still_belongs_to_the_parents_unit(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/a.py": "", "lib/a.txt": ""},
                                     [suite("a", ["tests/a.py"], entry_selection=True, paths=[], entry_paths={"tests/a.py": []})])
        recording.unit("1-a", "tests/a.py", 100, 10, ["python.exe", "tests/a.py"])
        recording.events([("100", "10", "start", PYTHON), ("100", "10", "stop", ""),
                          ("300", "100", "start", PYTHON), ("300", "100", "open", recording.prefix + "\\lib\\a.txt")])
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertEqual({"tests/a.py": ["lib/a.txt"]},
                         {item["entry"]: item["reads"]["paths"] for item in recording.fixture.full_result()["entries"]})


DOTNET = "C:\\Program Files\\dotnet\\dotnet.exe"
PYTHON = "C:\\Python\\python.exe"
# The names that the .NET probe rules add in each directory of a project, and in each directory of a working directory.
PROJECT_PROBES = ["Directory.Build.props", "Directory.Build.rsp", "Directory.Build.targets", "Directory.Packages.props", "NuGet.Config",
                  "NuGet.config", "global.json", "nuget.config"]
WORKING_PROBES = ["NuGet.Config", "NuGet.config", "global.json", "nuget.config"]


class WrittenRecording:
    """A fixture repository with a written neutral event file in place of a recorded one, in the settings of a recorded
    Windows recording; ``prefix`` is the recorded checkout as a device path, ``root`` as a drive path."""

    def __init__(self, cleanup, files: dict[str, str], suites: list[dict], *, mode: str = "full") -> None:
        self.fixture = RecordingFixture(cleanup, files, suites)
        output = self.fixture.output
        copy_recording(RECORDED, output)
        shutil.rmtree(output / "lookups")  # the written event file's processes have no lookup reports
        settings = json.loads((output / "recording.json").read_text(encoding="utf-8"))
        (output / "recording.json").write_text(json.dumps(dict(settings, mode=mode)), encoding="utf-8")
        self.root = settings["roots"][0]
        self.prefix = next(device for device, drive in settings["devices"].items() if drive == self.root[:2]) + self.root[2:]
        self.record = json.loads(next((output / "units").glob("*.json")).read_text(encoding="utf-8"))
        for path in (output / "units").glob("*.json"):
            path.unlink()

    def unit(self, unit: str, entry: str, pid: int, launcher: int, command: list[str], cwd: str | None = None, kind: str = "entry",
             **fields: object) -> None:
        """A unit record of an entry file, or with ``kind`` ``setup`` of the setup that ``entry`` names, with ``fields``
        added."""
        (self.fixture.output / "units" / f"{unit}.json").write_text(json.dumps(dict(
            self.record, unit=unit, kind=kind, name=entry, pid=pid, launcher=launcher, command=command, cwd=cwd or self.root, **fields)), encoding="utf-8")

    def events(self, lines: list[tuple[str, ...]]) -> None:
        (self.fixture.output / "events.tsv").write_text("".join("\t".join(line) + "\n" for line in lines), encoding="utf-8", newline="\n")


# What tells the reported conditions apart.
NO_START, AFTER_STOP, NO_READ = "no start", "stopped", "no read"


class IncompleteRecordingTests(unittest.TestCase):
    """What check reports of a recording that lost lines of a setup or an entry file, and what apply does with it. The
    recording holds the setup ``tools``, which tests/b.py states, and three entry files, each with a root process of its
    own that reads the entry file and the file under lib/ of its letter; process 900 is no unit's."""

    ENTRIES = ("tests/a.py", "tests/b.py", "tests/c.py")

    def lines(self, prefix: str) -> dict[str, list[tuple[str, ...]]]:
        def unit(pid: str, launcher: str, *paths: str) -> list[tuple[str, ...]]:
            return [(pid, launcher, "start", PYTHON), *((pid, launcher, "open", f"{prefix}\\{path}") for path in paths), (pid, launcher, "stop", "")]
        return {"tools": unit("50", "5", "lib\\tools.txt"), "a": unit("100", "10", "tests\\a.py", "lib\\a.txt"),
                "b": unit("200", "20", "tests\\b.py", "lib\\b.txt"), "c": unit("300", "30", "tests\\c.py", "lib\\c.txt")}

    def recording(self, change=None, *, mode: str = "full", entry_selection: bool = True) -> WrittenRecording:
        """A recording whose lines per unit ``change`` rewrites in place, with a stale path in each stored list."""
        files = {**dict.fromkeys(self.ENTRIES, ""), **{f"lib/{name}.txt": "" for name in ("a", "b", "c", "tools", "stale")}}
        stored = {entry: [entry, "lib/stale.txt", f"lib/{Path(entry).stem}.txt", "lib/tools.txt"] for entry in self.ENTRIES}
        lists = ({"entry_selection": True, "paths": [], "entry_paths": stored, "entry_setups": {"tests/b.py": ["tools"]}} if entry_selection
                 else {"paths": sorted({path for paths in stored.values() for path in paths}), "setups": ["tools"]})
        recording = WrittenRecording(self.addCleanup, files, [suite("s", list(self.ENTRIES), **lists)], mode=mode)
        recording.record.update(exit_code=0, skipped=0)
        recording.unit("0-tools", "tools", 50, 5, ["python.exe", "setup.py"], kind="setup")
        for index, entry in enumerate(self.ENTRIES, 1):
            recording.unit(f"{index}-{Path(entry).stem}", entry, index * 100, index * 10, ["python.exe", entry])
        lines = self.lines(recording.prefix)
        if change is not None:
            change(lines, recording.prefix)
        recording.events([line for unit in lines.values() for line in unit])
        return recording

    # How a recording loses lines of tests/a.py or of the setup, the unit's name in the message and the condition it meets.
    @staticmethod
    def stop_first(lines: dict, prefix: str) -> None:
        lines["a"] = [lines["a"][0], ("100", "10", "stop", ""), *(("100", "", *line[2:]) for line in lines["a"][1:-1])]

    @staticmethod
    def stop_halfway(lines: dict, prefix: str) -> None:
        lines["a"] = [*lines["a"][:2], ("100", "10", "stop", ""), ("100", "", *lines["a"][2][2:])]

    @staticmethod
    def no_start_after_another_process(lines: dict, prefix: str) -> None:
        lines["a"] = [("100", "900", "start", PYTHON), ("100", "900", "stop", ""), *(("100", "", *line[2:]) for line in lines["a"][1:])]

    @staticmethod
    def no_start(lines: dict, prefix: str) -> None:
        del lines["a"][0]

    @staticmethod
    def no_read(lines: dict, prefix: str) -> None:
        # No line reads a file of the checkout: a probe, opens of a directory and of the Git directory, and a read elsewhere.
        lines["a"][1:-1] = [("100", "10", "absent", f"{prefix}\\lib\\gone.txt"), ("100", "10", "open", f"{prefix}\\lib"),
                            ("100", "10", "open", f"{prefix}\\.git"), ("100", "10", "open", f"{prefix}\\.git\\config"),
                            ("100", "10", "open", "\\Device\\HarddiskVolume999\\other.txt")]

    @staticmethod
    def setup_no_start(lines: dict, prefix: str) -> None:
        del lines["tools"][0]

    LOSSES = (("stop_first", "`s`: `tests/a.py`", AFTER_STOP), ("stop_halfway", "`s`: `tests/a.py`", AFTER_STOP),
              ("no_start_after_another_process", "`s`: `tests/a.py`", NO_START), ("no_start", "`s`: `tests/a.py`", NO_START),
              ("no_read", "`s`: `tests/a.py`", NO_READ), ("setup_no_start", "the setup `tools`", NO_START))

    def test_an_incomplete_recording_fails_the_check_of_a_pull_request_run_and_names_the_unit_and_the_condition(self) -> None:
        for loss, unit, reason in self.LOSSES:
            with self.subTest(loss=loss):
                fixture = self.recording(getattr(self, loss), mode="pull-request").fixture
                checked = fixture.check()
                self.assertEqual(2, checked.returncode, checked.stdout + checked.stderr)
                [line] = [line for line in checked.stderr.splitlines() if "`" in line]
                self.assertTrue(line.startswith(unit), line)
                self.assertIn(reason, line)
                self.assertFalse((fixture.output / "additions.json").exists())

    def test_a_full_recording_marks_only_the_incomplete_entry_files_and_warns(self) -> None:
        for loss, _, reason in self.LOSSES:
            with self.subTest(loss=loss):
                incomplete = "tests/b.py" if loss == "setup_no_start" else "tests/a.py"
                fixture = self.recording(getattr(self, loss)).fixture
                with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
                    checked = fixture.check()
                self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
                reasons = {item["entry"]: item["incomplete_recording"] for item in fixture.full_result()["entries"]}
                self.assertEqual([incomplete], [entry for entry, stated in reasons.items() if stated is not None])
                self.assertIn(reason, reasons[incomplete])
                [warning] = [line for line in checked.stdout.splitlines() if line.startswith("::warning::")]
                self.assertIn(f"`s`: `{incomplete}`", warning)
                self.assertIn(reason, warning)

    def test_apply_removes_nothing_for_an_incomplete_entry_file_and_replaces_the_lists_of_the_others(self) -> None:
        fixture = self.recording(self.stop_first).fixture
        self.assertEqual(0, fixture.check().returncode)
        applied = fixture.apply(fixture.output / "full-recording.json")
        self.assertEqual(0, applied.returncode, applied.stderr)
        self.assertEqual({"tests/a.py": ["lib/a.txt", "lib/stale.txt", "lib/tools.txt", "tests/a.py"],
                          "tests/b.py": ["lib/b.txt", "lib/tools.txt", "tests/b.py"], "tests/c.py": ["lib/c.txt", "tests/c.py"]},
                         fixture.suite("s")["entry_paths"])
        [line] = [line for line in applied.stdout.splitlines() if "tests/a.py" in line]
        self.assertIn(AFTER_STOP, line)

    def test_apply_removes_nothing_from_a_suite_selected_as_a_whole_with_an_incomplete_entry_file(self) -> None:
        for change, stale in ((None, False), (self.stop_first, True)):
            with self.subTest(incomplete=stale):
                fixture = self.recording(change, entry_selection=False).fixture
                self.assertEqual(0, fixture.check().returncode)
                before = set(fixture.suite("s")["paths"])
                applied = fixture.apply(fixture.output / "full-recording.json")
                self.assertEqual(0, applied.returncode, applied.stderr)
                self.assertEqual(before if stale else before - {"lib/stale.txt"}, set(fixture.suite("s")["paths"]))

    def test_a_process_id_that_returns_for_another_process_with_its_own_start_leaves_the_recording_complete(self) -> None:
        def reused(lines: dict, prefix: str) -> None:
            other = [("100", "900", "start", PYTHON), ("100", "900", "open", f"{prefix}\\lib\\b.txt"), ("100", "900", "stop", "")]
            lines["a"] = [*other, *lines["a"], *other]

        fixture = self.recording(reused).fixture
        checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertEqual([None, None, None], [item["incomplete_recording"] for item in fixture.full_result()["entries"]])
        self.assertEqual(["lib/a.txt", "tests/a.py"], fixture.reads_of("tests/a.py")["paths"])


class ToolchainProbeTests(unittest.TestCase):
    """The probe rules of the .NET SDK on a written neutral event file, whose Kernel-File session sees no attribute
    query, so that the configuration probes of a dotnet process are missing from it."""

    def full_reads(self, recording: WrittenRecording) -> dict[str, dict]:
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        return {item["entry"]: item["reads"] for item in recording.fixture.full_result()["entries"]}

    def test_a_dotnet_process_adds_an_existence_read_of_every_name_its_rules_probe_unless_the_recording_holds_it(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/build.py": "", "tests/plain.py": "", "app/App.csproj": "<Project />\n",
                                                       "App.slnx": "<Solution />\n", "NuGet.Config": "<configuration />\n"},
                                     [suite("a", ["tests/build.py", "tests/plain.py"], entry_selection=True, paths=[],
                                            entry_paths={"tests/build.py": [], "tests/plain.py": []})])
        recording.unit("1-build", "tests/build.py", 100, 10, ["python.exe", "tests/build.py"])
        recording.unit("2-plain", "tests/plain.py", 200, 20, ["python.exe", "tests/plain.py"])
        prefix = recording.prefix
        recording.events([("100", "10", "start", "C:\\Python\\python.exe"), ("300", "100", "start", DOTNET),
                          ("300", "100", "open", prefix + "\\App.slnx"), ("300", "100", "open", prefix + "\\app\\App.csproj"),
                          ("300", "100", "open", prefix + "\\NuGet.Config"), ("300", "100", "absent", prefix + "\\app\\Directory.Build.props"),
                          ("200", "20", "start", "C:\\Python\\python.exe"), ("200", "20", "open", prefix + "\\app\\App.csproj")])
        reads = self.full_reads(recording)
        self.assertEqual(["App.slnx", "NuGet.Config", "app/App.csproj"], reads["tests/build.py"]["paths"])
        solution = ["Directory.Solution.props", "Directory.Solution.targets", "after.App.slnx.targets", "before.App.slnx.targets"]
        expected = sorted([*(name for name in PROJECT_PROBES if name != "NuGet.Config"), *solution, *(f"app/{name}" for name in PROJECT_PROBES)])
        self.assertEqual(expected, [read["path"] for read in reads["tests/build.py"]["existence_reads"]])
        self.assertEqual({"any"}, {read["kind"] for read in reads["tests/build.py"]["existence_reads"]})
        # A project file that no dotnet process reads anchors no rule.
        self.assertEqual(["app/App.csproj"], reads["tests/plain.py"]["paths"])
        self.assertEqual([], reads["tests/plain.py"]["existence_reads"])

    def test_a_directory_on_the_dotnet_command_line_anchors_the_rules_of_its_project_and_solution(self) -> None:
        # The recorded command is dotnet itself, with the directory of the project as its argument and no project file read.
        recording = WrittenRecording(self.addCleanup, {"src/App/Program.cs": "", "tests/build.py": ""},
                                     [suite("a", ["tests/build.py"], paths=[])])
        recording.unit("1-build", "tests/build.py", 100, 10, [DOTNET, "build", "--nologo", "SRC\\app"])
        recording.events([("100", "10", "start", DOTNET)])
        reads = self.full_reads(recording)
        names = ["Directory.Build.props", "Directory.Build.rsp", "Directory.Build.targets", "Directory.Packages.props", "Directory.Solution.props",
                 "Directory.Solution.targets", "NuGet.Config", "NuGet.config", "global.json", "nuget.config"]
        expected = sorted(f"{directory}{name}" for directory in ("", "src/", "src/App/") for name in names)
        self.assertEqual(expected, [read["path"] for read in reads["tests/build.py"]["existence_reads"]])

    def test_an_extra_existence_read_with_backslashes_covers_the_recorded_read_of_a_windows_suite(self) -> None:
        # A Windows recording holds its paths with slashes; a backslash in a stored existence read is a separator there.
        for extra, code in (([], 1), ([{"path": "tools\\cache", "kind": "any"}], 0)):
            with self.subTest(extra=extra):
                recording = WrittenRecording(self.addCleanup, {"tests/probe.py": ""}, [suite("probe", ["tests/probe.py"], os="windows",
                                             paths=["tests/probe.py"], extra_existence_reads=extra)], mode="pull-request")
                recording.unit("1-probe", "tests/probe.py", 100, 10, ["python.exe", "tests/probe.py"])
                recording.events([("100", "10", "start", "C:\\Python\\python.exe"), ("100", "10", "open", recording.prefix + "\\tests\\probe.py"),
                                  ("100", "10", "absent", recording.prefix + "\\tools\\cache")])
                checked = recording.fixture.check()
                self.assertEqual(code, checked.returncode, checked.stdout + checked.stderr)
                if code:
                    [change] = recording.fixture.additions()["suites"]
                    self.assertEqual([{"path": "tools/cache", "kind": "any"}], change["reads"]["existence_reads"])

    def test_a_new_nuget_config_above_the_project_selects_the_suite_after_check_and_apply_of_a_dotnet_build(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tools/consumer/App.csproj": "<Project />\n", "tests/build.py": ""},
                                     [suite("build", ["tests/build.py"], paths=["tests/build.py", "tools/consumer/App.csproj"])], mode="pull-request")
        recording.unit("1-build", "tests/build.py", 100, 10, ["python.exe", "tests/build.py"])
        recording.events([("100", "10", "start", "C:\\Python\\python.exe"), ("300", "100", "start", DOTNET),
                          ("300", "100", "open", recording.prefix + "\\tools\\consumer\\App.csproj")])
        fixture = recording.fixture
        self.assertEqual(1, fixture.check().returncode)
        self.assertEqual(0, fixture.apply().returncode)
        fixture.git("commit", "-q", "-am", "lists")
        base = fixture.git("rev-parse", "HEAD").strip()
        (fixture.root / "tools" / "NuGet.Config").write_text("<configuration />\n", encoding="utf-8")
        fixture.git("add", "tools/NuGet.Config")
        fixture.git("commit", "-q", "-m", "configuration")
        head = fixture.git("rev-parse", "HEAD").strip()
        select = [sys.executable, str(SELECTION), "select", "--root", ".", "--suites", "suites.json", "--base", base, "--head", head]
        selected = subprocess.run(select, cwd=fixture.root, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(0, selected.returncode, selected.stderr)
        self.assertIn("build: run (`tools/NuGet.Config` matches the any existence `tools/NuGet.Config`)", selected.stdout)
        # The three MSBuild names that the suite list stated by hand before the rules leave it out.
        fixture.write_suites([suite("build", ["tests/build.py"], paths=["tests/build.py", "tools/consumer/App.csproj"], extra_existence_reads=[
            {"path": f"{directory}{name}", "kind": "any"} for directory in ("", "tools/", "tools/consumer/")
            for name in ("Directory.Build.props", "Directory.Build.targets", "Directory.Packages.props")])])
        selected = subprocess.run(select, cwd=fixture.root, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(0, selected.returncode, selected.stderr)
        self.assertIn("build: skip", selected.stdout)

    def test_a_started_dotnet_gets_the_rules_of_its_absolute_arguments_and_of_the_directories_it_read_in(self) -> None:
        # ETW gives a started process no working directory: its relative argument places nothing, and the directories it
        # read in stand in for its working directory beside the recorded command's.
        recording = WrittenRecording(self.addCleanup, {"src/App/Program.cs": "", "docs/notes.txt": "", "lib/Other/a.txt": "", "tests/build.py": ""},
                                     [suite("a", ["tests/build.py"], paths=[])])
        recording.unit("1-build", "tests/build.py", 100, 10, ["python.exe", "tests/build.py"])
        command = f'"{DOTNET}" build {recording.root.upper()}\\SRC\\APP lib\\Other'.replace("\\", "\\\\")
        recording.events([("100", "10", "start", "C:\\Python\\python.exe"), ("300", "100", "start", DOTNET, command),
                          ("300", "100", "open", recording.prefix + "\\docs\\notes.txt")])
        reads = self.full_reads(recording)
        names = ["Directory.Build.props", "Directory.Build.rsp", "Directory.Build.targets", "Directory.Packages.props", "Directory.Solution.props",
                 "Directory.Solution.targets", "NuGet.Config", "NuGet.config", "global.json", "nuget.config"]
        expected = sorted([*(f"{directory}{name}" for directory in ("", "src/", "src/App/") for name in names),
                           *(f"docs/{name}" for name in WORKING_PROBES)])
        self.assertEqual(expected, [read["path"] for read in reads["tests/build.py"]["existence_reads"]])

    def test_the_working_directory_rules_start_from_a_checkout_subdirectory_spelled_in_another_case(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"app/readme.txt": "", "tests/build.py": ""}, [suite("a", ["tests/build.py"], paths=[])])
        recording.unit("1-build", "tests/build.py", 100, 10, ["python.exe", "..\\tests\\build.py"], cwd=recording.root.upper() + "\\APP")
        recording.events([("100", "10", "start", "C:\\Python\\python.exe"), ("300", "100", "start", DOTNET)])
        reads = self.full_reads(recording)
        self.assertEqual(sorted([*WORKING_PROBES, *(f"app/{name}" for name in WORKING_PROBES)]),
                         [read["path"] for read in reads["tests/build.py"]["existence_reads"]])


WRITTEN_NODE_FILES = {"tests/run.py": "", "tests/plain.py": "", "package.json": "{}\n", "tests/js/main.js": "", "tests/js/lib/helper.js": "",
                      "tests/js/lib/unused.js": "", "data/input.txt": "", "docs/notes.txt": "", ".gitignore": "node_modules/\n",
                      "node_modules/pkg/index.js": ""}


class RecordedNodeTests(unittest.TestCase):
    def test_a_recorded_node_process_without_a_lookup_report_passes_the_check_and_its_directories_are_memberships(self) -> None:
        fixture = node_fixture(self.addCleanup)
        copy_recording(NODE_RECORDED, fixture.output)
        checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        reads = fixture.reads_of("tests/node_run.py")
        # The node process opened its script, the module it found and the data file; the recording sees none of its absent
        # lookups of ./lib/optional and absent-package.
        self.assertEqual(["data", "tests/js", "tests/js/lib"], reads["directory_memberships"])
        self.assertEqual(["data/input.txt", "tests/js/lib/helper.js", "tests/js/main.js", "tests/node_run.py"], reads["paths"])


class UnreportedNodeTests(unittest.TestCase):
    """A Node process without a lookup report on a written neutral event file: the Kernel-File session sees none of its
    module lookups, so each checkout directory in which it opened a file is a directory membership."""

    def recording(self, program: str) -> WrittenRecording:
        recording = WrittenRecording(self.addCleanup, WRITTEN_NODE_FILES, [suite("a", ["tests/run.py", "tests/plain.py"], entry_selection=True,
                                                                                 paths=[], entry_paths={"tests/run.py": [], "tests/plain.py": []})])
        recording.unit("1-run", "tests/run.py", 100, 10, ["python.exe", "tests/run.py"])
        recording.unit("2-plain", "tests/plain.py", 200, 20, ["python.exe", "tests/plain.py"])
        prefix = recording.prefix
        node = f"C:\\Program Files\\nodejs\\{program}"
        recording.events([("100", "10", "start", "C:\\Python\\python.exe"), ("300", "100", "start", node),
                          ("300", "100", "open", prefix + "\\package.json"), ("300", "100", "opendir", prefix + "\\tests"),
                          ("300", "100", "open", prefix + "\\tests\\js\\main.js"), ("300", "100", "open", prefix + "\\tests\\js\\lib\\helper.js"),
                          ("300", "100", "absent", prefix + "\\tests\\js\\lib\\missing.js"), ("300", "100", "open", prefix + "\\data\\input.txt"),
                          ("300", "100", "absent", prefix + "\\docs\\absent\\index.js"), ("300", "100", "open", prefix + "\\node_modules\\pkg\\index.js"),
                          ("100", "10", "open", prefix + "\\docs\\notes.txt"),
                          ("200", "20", "start", "C:\\Python\\python.exe"), ("200", "20", "open", prefix + "\\tests\\js\\main.js")])
        return recording

    def test_each_checkout_directory_in_which_a_node_process_opened_a_file_is_a_directory_membership(self) -> None:
        for program in ("node.exe", "tsc.exe"):
            with self.subTest(program=program):
                recording = self.recording(program)
                checked = recording.fixture.check()
                self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
                reads = {item["entry"]: item["reads"] for item in recording.fixture.full_result()["entries"]}
                # Neither the directory it opened as a directory, the directory of an absent probe, an ignored directory,
                # nor a directory in which only another process opened a file is one.
                self.assertEqual([".", "data", "tests/js", "tests/js/lib"], reads["tests/run.py"]["directory_memberships"])
                self.assertEqual(["data/input.txt", "docs/notes.txt", "package.json", "tests/js/lib/helper.js", "tests/js/main.js"],
                                 reads["tests/run.py"]["paths"])
                self.assertEqual([], reads["tests/plain.py"]["directory_memberships"])

    def test_a_node_process_of_a_setup_gives_the_entry_files_that_state_the_setup_its_directory_memberships(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/run.py": "", "tests/plain.py": "", "tools/setup/install.js": "", "tools/setup/data.json": ""},
                                     [suite("a", ["tests/run.py", "tests/plain.py"], entry_selection=True, paths=[], entry_setups={"tests/run.py": ["node"]},
                                            entry_paths={"tests/run.py": [], "tests/plain.py": []})])
        recording.unit("0-node", "node", 50, 5, ["C:\\Program Files\\nodejs\\node.exe", "tools\\setup\\install.js"], kind="setup")
        recording.unit("1-run", "tests/run.py", 100, 10, ["python.exe", "tests/run.py"])
        recording.unit("2-plain", "tests/plain.py", 200, 20, ["python.exe", "tests/plain.py"])
        prefix = recording.prefix
        recording.events([("50", "5", "start", "C:\\Program Files\\nodejs\\node.exe"), ("50", "5", "open", prefix + "\\tools\\setup\\install.js"),
                          ("100", "10", "start", "C:\\Python\\python.exe"), ("200", "20", "start", "C:\\Python\\python.exe")])
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        reads = {item["entry"]: item["reads"] for item in recording.fixture.full_result()["entries"]}
        self.assertEqual(["tools/setup"], reads["tests/run.py"]["directory_memberships"])
        self.assertEqual(["tools/setup/install.js"], reads["tests/run.py"]["paths"])
        self.assertEqual([], reads["tests/plain.py"]["directory_memberships"])

    def test_a_file_added_to_or_removed_from_such_a_directory_selects_the_entry_file_after_check_and_apply(self) -> None:
        recording = self.recording("node.exe")
        fixture = recording.fixture
        settings = json.loads((fixture.output / "recording.json").read_text(encoding="utf-8"))
        (fixture.output / "recording.json").write_text(json.dumps(dict(settings, mode="pull-request")), encoding="utf-8")
        self.assertEqual(1, fixture.check().returncode)
        self.assertEqual(0, fixture.apply().returncode)
        fixture.git("commit", "-q", "-am", "lists")
        base = fixture.git("rev-parse", "HEAD").strip()

        def selected(change) -> str:
            fixture.git("checkout", "-q", "--detach", base)
            change()
            fixture.git("add", "-A")
            fixture.git("commit", "-q", "-m", "change")
            head = fixture.git("rev-parse", "HEAD").strip()
            select = [sys.executable, str(SELECTION), "select", "--root", ".", "--suites", "suites.json", "--base", base, "--head", head]
            result = subprocess.run(select, cwd=fixture.root, capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(0, result.returncode, result.stderr)
            return result.stdout

        added = selected(lambda: (fixture.root / "tests" / "js" / "lib" / "other.js").write_text("", encoding="utf-8"))
        self.assertIn("a: run (`tests/run.py`: `tests/js/lib/other.js` matches the directory membership `tests/js/lib`; entries: `tests/run.py`)",
                      added)
        removed = selected(lambda: (fixture.root / "tests" / "js" / "lib" / "unused.js").unlink())
        self.assertIn("a: run (`tests/run.py`: `tests/js/lib/unused.js` matches the directory membership `tests/js/lib`; entries: `tests/run.py`)",
                      removed)
        # A directory in which the process opened nothing is the stated limit: a new file there selects nothing.
        unseen = selected(lambda: (fixture.root / "tests" / "other.js").write_text("", encoding="utf-8"))
        self.assertIn("a: skip", unseen)


SIBLING_FILES = {"tests/test_a.py": "", "tests/test_b.py": "", "tests/test_c.py": "", "tests/test_d.py": "", "tests/test_e.py": "",
                 "lib/helper.py": "VALUE = 1\n"}
SIBLING_ENTRIES = ["tests/test_a.py", "tests/test_b.py", "tests/test_d.py", "tests/test_e.py"]


class StatOnlyTests(unittest.TestCase):
    """The stat-only rule and the existence reads that a unit's directory memberships cover, on a written neutral event
    file of the pytest-shaped run whose events the Linux classification tests write."""

    def test_a_windows_recording_of_the_pytest_shaped_run_gives_the_reads_of_the_linux_recording(self) -> None:
        recording = WrittenRecording(self.addCleanup, SIBLING_FILES, [suite("a", SIBLING_ENTRIES, entry_selection=True, paths=[],
                                                                            entry_paths={entry: [] for entry in SIBLING_ENTRIES})])
        recording.unit("1-a", "tests/test_a.py", 100, 10, ["python.exe", "-m", "pytest", "tests/test_a.py"])
        recording.unit("2-b", "tests/test_b.py", 200, 20, ["dotnet.exe", "tests/test_b.py"])
        recording.unit("3-d", "tests/test_d.py", 300, 30, ["python.exe", "-m", "pytest", "tests/test_d.py"])
        recording.unit("4-e", "tests/test_e.py", 400, 40, ["python.exe", "-m", "pytest", "tests/test_e.py"])
        reports = recording.fixture.output / "lookups" / recording.record["lookups"]
        reports.mkdir(parents=True)
        for pid in ("100", "300", "400"):  # the Python processes; dotnet has no report
            (reports / f"{pid}.tsv").write_text("suffixes\t.py\n", encoding="utf-8")
        python = "C:\\Python\\python.exe"

        def tests(*names: str) -> str:
            return "\\".join((recording.prefix, "tests", *names))

        def collect(pid: str, parent: str, program: str, entry: str, siblings: tuple[str, ...], listing: bool) -> list[tuple[str, ...]]:
            # A listing of tests\, the open of the entry file, and per sibling a literal enumeration, as FindFirstFileW
            # makes it, and the opens of the absent names below it.
            lines = [(pid, parent, "start", program), *([(pid, parent, "enum", tests("*"))] if listing else []), (pid, parent, "open", tests(entry))]
            for sibling in siblings:
                lines += [(pid, parent, "enum", tests(sibling)), (pid, parent, "absent", tests(sibling, "pyvenv.cfg")),
                          (pid, parent, "absent", tests(sibling, "conda-meta", "history"))]
            return lines

        recording.events([*collect("100", "10", python, "test_a.py", ("test_b.py", "test_c.py"), True),
                          *collect("200", "20", DOTNET, "test_b.py", ("test_c.py",), True),
                          *collect("300", "30", python, "test_d.py", ("test_c.py",), False),
                          # A dotnet process that reuses the id of the finished Python process of tests/test_e.py, which a child of it starts.
                          ("400", "40", "start", python), ("400", "40", "open", tests("test_e.py")), ("410", "400", "start", python),
                          ("400", "410", "start", DOTNET), ("400", "410", "enum", tests("test_c.py"))])
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        reads = {item["entry"]: item["reads"] for item in recording.fixture.full_result()["entries"]}
        # The Python process with a lookup report: only its entry file, as in the Linux classification tests.
        self.assertEqual((["tests/test_a.py"], [], ["tests"]), (reads["tests/test_a.py"]["paths"], reads["tests/test_a.py"]["existence_reads"],
                                                                reads["tests/test_a.py"]["directory_memberships"]))
        # A process without a report reads what it stats.
        self.assertEqual(["tests/test_b.py", "tests/test_c.py"], reads["tests/test_b.py"]["paths"])
        # Without the membership of tests/, the stat and the probes below the tracked file stay existence reads.
        self.assertEqual(["tests/test_d.py"], reads["tests/test_d.py"]["paths"])
        self.assertEqual([{"path": path, "kind": "any"} for path in ("tests/test_c.py", "tests/test_c.py/conda-meta/history", "tests/test_c.py/pyvenv.cfg")],
                         reads["tests/test_d.py"]["existence_reads"])
        # Under a reused process id the report cannot tell which process made the stat.
        self.assertEqual(["tests/test_c.py", "tests/test_e.py"], reads["tests/test_e.py"]["paths"])


class AttributeOnlyOpenTests(unittest.TestCase):
    """The consumer's attribute-only open, ``openattr``, as the stat that CPython makes on Windows, on a written neutral
    event file of the pytest-shaped run: Python processes with a lookup report, a dotnet process without one, and a
    process id that a later process reuses."""

    def reads_of(self, lines_of) -> dict[str, dict]:
        recording = WrittenRecording(self.addCleanup, SIBLING_FILES, [suite("a", SIBLING_ENTRIES, entry_selection=True, paths=[],
                                                                            entry_paths={entry: [] for entry in SIBLING_ENTRIES})])
        recording.unit("1-a", "tests/test_a.py", 100, 10, ["python.exe", "-m", "pytest", "tests/test_a.py"])
        recording.unit("2-b", "tests/test_b.py", 200, 20, ["dotnet.exe", "tests/test_b.py"])
        recording.unit("3-d", "tests/test_d.py", 300, 30, ["python.exe", "-m", "pytest", "tests/test_d.py"])
        recording.unit("4-e", "tests/test_e.py", 400, 40, ["python.exe", "-m", "pytest", "tests/test_e.py"])
        reports = recording.fixture.output / "lookups" / recording.record["lookups"]
        reports.mkdir(parents=True)
        for pid in ("100", "300", "400"):  # the Python processes; dotnet has no report
            (reports / f"{pid}.tsv").write_text("suffixes\t.py\n", encoding="utf-8")
        recording.events(lines_of(lambda *names: "\\".join((recording.prefix, "tests", *names))))
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        return {item["entry"]: item["reads"] for item in recording.fixture.full_result()["entries"]}

    @staticmethod
    def summary(reads: dict[str, dict], entry: str) -> tuple[list, list, list]:
        return reads[entry]["paths"], reads[entry]["existence_reads"], reads[entry]["directory_memberships"]

    @staticmethod
    def collect(tests, pid: str, parent: str, program: str, entry: str, siblings: tuple[str, ...], stat: str = "openattr") -> list[tuple[str, ...]]:
        # A listing of tests\, the stat of tests\ itself, the open of the entry file, and per sibling the stat of the
        # sibling and the probe of the absent pyvenv.cfg below it, as CPython's is_dir, is_file and os.stat make them.
        lines = [(pid, parent, "start", program), (pid, parent, "opendir", tests()), (pid, parent, "enum", tests("*")),
                 (pid, parent, stat, tests()), (pid, parent, "open", tests(entry))]
        for sibling in siblings:
            lines += [(pid, parent, stat, tests(sibling)), (pid, parent, "absent", tests(sibling, "pyvenv.cfg"))]
        return lines

    def test_a_python_process_with_a_report_that_only_stats_its_siblings_reads_its_own_entry_file(self) -> None:
        reads = self.reads_of(lambda tests: self.collect(tests, "100", "10", PYTHON, "test_a.py", ("test_b.py", "test_c.py", "test_d.py")))
        self.assertEqual((["tests/test_a.py"], [], ["tests"]), self.summary(reads, "tests/test_a.py"))

    def test_a_sibling_whose_content_the_python_process_also_opens_is_a_content_read(self) -> None:
        def lines(tests):
            return [*self.collect(tests, "100", "10", PYTHON, "test_a.py", ("test_b.py", "test_c.py", "test_d.py")),
                    ("100", "10", "open", tests("test_b.py"))]

        reads = self.reads_of(lines)
        self.assertEqual((["tests/test_a.py", "tests/test_b.py"], [], ["tests"]), self.summary(reads, "tests/test_a.py"))

    def test_an_attribute_only_open_by_a_process_without_a_report_is_a_content_read(self) -> None:
        reads = self.reads_of(lambda tests: self.collect(tests, "200", "20", DOTNET, "test_b.py", ("test_c.py",)))
        self.assertEqual(["tests/test_b.py", "tests/test_c.py"], reads["tests/test_b.py"]["paths"])

    def test_an_attribute_only_open_under_a_reused_process_id_is_a_content_read(self) -> None:
        def lines(tests):
            # A dotnet process that reuses the id of the finished Python process of tests/test_e.py, which a child of it starts.
            return [("400", "40", "start", PYTHON), ("400", "40", "open", tests("test_e.py")), ("410", "400", "start", PYTHON),
                    ("400", "410", "start", DOTNET), ("400", "410", "openattr", tests("test_c.py"))]

        self.assertEqual(["tests/test_c.py", "tests/test_e.py"], self.reads_of(lines)["tests/test_e.py"]["paths"])

    def test_without_the_membership_of_their_directory_the_stats_stay_existence_reads(self) -> None:
        def lines(tests):
            return [line for line in self.collect(tests, "300", "30", PYTHON, "test_d.py", ("test_c.py",)) if line[2] != "enum"]

        reads = self.reads_of(lines)
        self.assertEqual(["tests/test_d.py"], reads["tests/test_d.py"]["paths"])
        self.assertEqual([{"path": "tests", "kind": "directory"}, {"path": "tests/test_c.py", "kind": "any"},
                          {"path": "tests/test_c.py/pyvenv.cfg", "kind": "any"}],
                         reads["tests/test_d.py"]["existence_reads"])

    def test_an_event_file_of_the_earlier_consumer_that_writes_each_stat_as_open_classifies_as_before(self) -> None:
        # The earlier consumer wrote CPython's stat of an existing file as an open: a content read, whatever process made it.
        reads = self.reads_of(lambda tests: self.collect(tests, "100", "10", PYTHON, "test_a.py", ("test_b.py", "test_c.py"), stat="open"))
        self.assertEqual((["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"], [], ["tests"]),
                         self.summary(reads, "tests/test_a.py"))


class WindowsWriteDepartureTests(unittest.TestCase):
    """Windows write events are judged against the entry file's temporary, cache and lookup directories and its setups'
    write grants, matching the Linux grant rule."""

    def test_windows_writes_outside_setup_grants_are_reported_as_departures_and_granted_writes_are_allowed(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/write.py": "", "data/keep.txt": "keep\n"},
                                     [suite("a", ["tests/write.py"], paths=["tests/write.py"], setups=["writer"])], mode="pull-request")
        recording.unit("1-write", "tests/write.py", 100, 10, ["python.exe", "tests/write.py"])
        settings_path = recording.fixture.output / "recording.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        root_drive = recording.root[:2].upper()
        other_drive = "Z:" if root_drive != "Z:" else "Y:"
        other_device = "\\Device\\HarddiskVolume99"
        settings["devices"][other_device] = other_drive
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        setups_dir = recording.fixture.output / "setups"
        setups_dir.mkdir(exist_ok=True)
        (setups_dir / "writer.json").write_text(json.dumps({"paths": [], "variables": {}, "writes": [f"{root_drive}\\granted\\dir"]}), encoding="utf-8")
        device = next(dev for dev, drive in settings["devices"].items() if drive.upper() == root_drive)
        temp_device = device + recording.record["temporary"][2:]
        cache_device = device + recording.record["cache"][2:]
        lookups_device = device + str(PureWindowsPath(recording.record["temporary"]).parents[2])[2:] + "\\lookups\\" + recording.record["lookups"]
        recording.events([
            ("100", "10", "start", PYTHON),
            ("100", "10", "open", recording.prefix + "\\tests\\write.py"),
            ("100", "10", "write", temp_device.upper() + "\\ok.txt"),
            ("100", "10", "write", cache_device + "\\mod.pyc"),
            ("100", "10", "write", lookups_device + "\\100.tsv"),
            ("100", "10", "write", device + "\\GRANTED\\DIR\\ok.txt"),
            ("100", "10", "write", recording.prefix + "\\leaked.txt"),
            ("100", "10", "write", other_device + "\\Profiles\\outside\\leaked.txt"),
        ])
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertIn("Departure:", checked.stdout)
        self.assertIn("`leaked.txt`", checked.stdout)
        self.assertIn(f"`{other_drive}/Profiles/outside/leaked.txt`", checked.stdout)
        self.assertNotIn("ok.txt", checked.stdout)
        self.assertNotIn("mod.pyc", checked.stdout)
        self.assertNotIn("100.tsv", checked.stdout)
        summary = recording.fixture.summary.read_text(encoding="utf-8")
        self.assertIn("### Departures", summary)
        self.assertIn("`leaked.txt`", summary)
        self.assertIn(f"`{other_drive}/Profiles/outside/leaked.txt`", summary)
        self.assertNotIn("ok.txt", summary)

    def test_a_write_and_open_on_the_same_checkout_file_reports_both_the_departure_and_the_read(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/write.py": "", "data/keep.txt": "keep\n"},
                                     [suite("a", ["tests/write.py"], paths=[])])
        recording.unit("1-write", "tests/write.py", 100, 10, ["python.exe", "tests/write.py"])
        recording.events([
            ("100", "10", "start", PYTHON),
            ("100", "10", "open", recording.prefix + "\\tests\\write.py"),
            ("100", "10", "write", recording.prefix + "\\data\\keep.txt"),
            ("100", "10", "open", recording.prefix + "\\data\\keep.txt"),
        ])
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertIn("`data/keep.txt`", checked.stdout)
        reads = recording.fixture.reads_of("tests/write.py")
        self.assertEqual(["data/keep.txt", "tests/write.py"], reads["paths"])

    def test_windows_os_caches_outside_the_checkout_are_excluded_while_checkout_and_ordinary_profile_writes_stay_departures(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/write.py": ""},
                                     [suite("a", ["tests/write.py"], paths=["tests/write.py"])], mode="pull-request")
        recording.unit("1-write", "tests/write.py", 100, 10, ["python.exe", "tests/write.py"])
        settings_path = recording.fixture.output / "recording.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        root_drive = recording.root[:2].upper()
        sys_drive = "Z:" if root_drive != "Z:" else "Y:"
        sys_device = "\\Device\\HarddiskVolume98"
        settings["devices"][sys_device] = sys_drive
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        recording.events([
            ("100", "10", "start", PYTHON),
            ("100", "10", "open", recording.prefix + "\\tests\\write.py"),
            # OS directories and OS-managed caches outside the checkout: excluded.
            ("100", "10", "write", sys_device + "\\Windows\\System32\\catroot2\\dberr.txt"),
            ("100", "10", "write", sys_device + "\\CustomWin\\Temp\\os.dat"),
            ("100", "10", "write", sys_device + "\\ProgramData\\Microsoft\\Crypto\\RSA\\key.dat"),
            ("100", "10", "write", sys_device + "\\Profiles\\runner\\AppData\\LocalLow\\Microsoft\\CryptnetUrlCache\\MetaData\\abc"),
            ("100", "10", "write", sys_device + "\\Profiles\\runner\\AppData\\Roaming\\Microsoft\\SystemCertificates\\My\\cert.cer"),
            # Ordinary user-profile writes outside OS caches: still departures.
            ("100", "10", "write", sys_device + "\\Profiles\\runner\\.nuget\\packages\\pkg\\pkg.nupkg"),
            ("100", "10", "write", sys_device + "\\Profiles\\runner\\AppData\\Local\\NuGet\\v3-cache\\feed.dat"),
            ("100", "10", "write", sys_device + "\\Profiles\\runner\\Documents\\leaked.txt"),
            # Ungranted write inside the checkout, even with an OS-cache-like subpath: still a departure.
            ("100", "10", "write", recording.prefix + "\\AppData\\LocalLow\\Microsoft\\CryptnetUrlCache\\inside.dat"),
        ])
        with unittest.mock.patch.dict(os.environ, {"SystemRoot": f"{sys_drive}\\CustomWin"}):
            checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        for excluded in ("catroot2", "CustomWin", "ProgramData", "SystemCertificates", "MetaData/abc"):
            self.assertNotIn(excluded, checked.stdout)
        for expected in (
            f"`{sys_drive}/Profiles/runner/.nuget/packages/pkg/pkg.nupkg`",
            f"`{sys_drive}/Profiles/runner/AppData/Local/NuGet/v3-cache/feed.dat`",
            f"`{sys_drive}/Profiles/runner/Documents/leaked.txt`",
            "`AppData/LocalLow/Microsoft/CryptnetUrlCache/inside.dat`",
        ):
            self.assertIn(expected, checked.stdout)
        summary = recording.fixture.summary.read_text(encoding="utf-8")
        self.assertIn("### Departures", summary)
        self.assertNotIn("catroot2", summary)
        self.assertIn(f"`{sys_drive}/Profiles/runner/Documents/leaked.txt`", summary)
        self.assertIn("`AppData/LocalLow/Microsoft/CryptnetUrlCache/inside.dat`", summary)

    def test_many_windows_write_departures_are_bounded_in_log_annotations_and_summary(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/write.py": ""},
                                     [suite("a", ["tests/write.py"], paths=["tests/write.py"])], mode="pull-request")
        recording.unit("1-write", "tests/write.py", 100, 10, ["python.exe", "tests/write.py"])
        events = [
            ("100", "10", "start", PYTHON),
            ("100", "10", "open", recording.prefix + "\\tests\\write.py"),
            *[("100", "10", "write", recording.prefix + f"\\out\\file_{index:03d}.txt") for index in range(150)],
        ]
        recording.events(events)
        with unittest.mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        departure_lines = [line for line in checked.stdout.splitlines() if line.startswith("Departure:")]
        warning_lines = [line for line in checked.stdout.splitlines() if line.startswith("::warning::")]
        self.assertLessEqual(len(departure_lines), 15, departure_lines)
        self.assertLessEqual(len(warning_lines), 5, warning_lines)
        self.assertEqual(1, len(warning_lines), warning_lines)
        self.assertIn("140 more paths", checked.stdout)
        self.assertIn("150 total", checked.stdout)
        self.assertIn("`out/file_000.txt`", checked.stdout)
        self.assertNotIn("`out/file_149.txt`", checked.stdout)
        summary = recording.fixture.summary.read_text(encoding="utf-8")
        table_rows = [line for line in summary.splitlines() if line.startswith("| `a`: `tests/write.py` |")]
        self.assertLessEqual(len(table_rows), 15, table_rows)
        self.assertIn("140 more paths", summary)
        self.assertIn("150 total", summary)
        self.assertNotIn("`out/file_149.txt`", summary)


def started(pid: str, parent: str, time: int) -> tuple[str, ...]:
    """The start line of a process with its start time and without its command line."""
    return (pid, parent, "start", PYTHON, "", str(time))


class ReturningProcessIdTests(unittest.TestCase):
    """Attribution where Windows gave the ids of a root process and its launcher to other processes too. tests/a.py and
    tests/b.py each read the file under lib/ of their letter; the root process of tests/b.py is process 200, which process
    20 started at time 2000."""

    ENTRIES = ("tests/a.py", "tests/b.py")
    A, B = "tests/a.py", "tests/b.py"

    def checked(self, a: tuple[int, int, int | None], lines, *, b_started: int | None = 2000,
                processes: tuple[int, ...] = (1, 10)) -> tuple[dict[str, list[str]], dict[str, str]]:
        """The paths of each entry file and the reasons of the incomplete ones, for the root process ``a`` of tests/a.py,
        as its id, its launcher's id and its start time, and the event lines that ``lines`` makes of ``read(process id,
        letter)``, in a recording that began while ``processes`` ran."""
        files = {**dict.fromkeys(self.ENTRIES, ""), "lib/a.txt": "", "lib/b.txt": ""}
        recording = WrittenRecording(self.addCleanup, files, [suite("s", list(self.ENTRIES), entry_selection=True, paths=[],
                                                                   entry_paths={entry: [] for entry in self.ENTRIES})])
        for unit, entry, (pid, launcher, start) in (("1-a", self.A, a), ("2-b", self.B, (200, 20, b_started))):
            recording.unit(unit, entry, pid, launcher, ["python.exe", entry], **({} if start is None else {"started": start}))
        path = recording.fixture.output / "recording.json"
        path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | {"processes": processes}), encoding="utf-8")
        recording.events(lines(lambda pid, letter: (pid, "", "open", f"{recording.prefix}\\lib\\{letter}.txt")))
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        entries = recording.fixture.full_result()["entries"]
        return ({item["entry"]: item["reads"]["paths"] for item in entries},
                {item["entry"]: item["incomplete_recording"] for item in entries if item["incomplete_recording"] is not None})

    def test_each_read_goes_to_the_entry_file_whose_process_made_it(self) -> None:
        stop = lambda pid: (pid, "", "stop", "")  # noqa: E731
        b = lambda read: [started("20", "1", 1900), started("200", "20", 2000), read("200", "b"), stop("200"), stop("20")]  # noqa: E731
        # The root process of tests/a.py starts process 20, which starts process 200.
        a = lambda read, time: [started("100", "10", time), read("100", "a"), started("20", "100", time + 1),  # noqa: E731
                                started("200", "20", time + 2), read("200", "a"), stop("200"), stop("20"), stop("100")]
        chain = lambda read: [started("100", "10", 1000), started("20", "100", 1001), started("200", "20", 1002),  # noqa: E731
                              read("200", "a"), stop("200"), stop("20"), stop("100")]
        cases = {
            "an earlier child has the ids": ((100, 10, 1000), lambda read: [*a(read, 1000), *b(read)]),
            "a later child has the ids": ((100, 10, 3000), lambda read: [*b(read), *a(read, 3000)]),
            "only the child reads": ((100, 10, 1000), lambda read: [*chain(read), *b(read)]),
            "the start of the launcher is missing": ((100, 10, 1000), lambda read: [*a(read, 1000), *b(read)[1:]]),
            "both root processes have the ids": ((200, 20, 1000), lambda read: [
                started("20", "1", 900), started("200", "20", 1000), read("200", "a"), stop("200"), stop("20"), *b(read)]),
            "one launcher starts both root processes": ((200, 20, 1000), lambda read: [
                started("20", "1", 900), started("200", "20", 1000), read("200", "a"), stop("200"), started("200", "20", 2000), read("200", "b")]),
            "a process that ran before the recording reads too": ((100, 10, 1000), lambda read: [
                *a(read, 1000), read("1", "b"), *b(read), read("1", "a")]),
            "the launcher started another process with the id": ((100, 10, 1000), lambda read: [
                started("100", "10", 1000), read("100", "a"), stop("100"), started("20", "1", 1900), started("200", "20", 1950),
                read("200", "a"), stop("200"), started("200", "20", 2000), read("200", "b")]),
            "both run at the same time": ((100, 10, 1000), lambda read: [
                started("20", "1", 900), started("100", "10", 1000), started("200", "20", 2000), started("300", "100", 2001),
                started("400", "200", 2002), read("400", "b"), read("300", "a"), stop("300"), started("300", "200", 2003), read("300", "b")]),
        }
        for case, (root, lines) in cases.items():
            with self.subTest(case):
                paths, incomplete = self.checked(root, lines)
                self.assertEqual({self.A: ["lib/a.txt"], self.B: ["lib/b.txt"]}, paths)
                self.assertEqual({}, incomplete)

    def test_each_entry_file_that_may_have_made_a_read_is_incomplete_where_the_recording_cannot_tell(self) -> None:
        stop = lambda pid: (pid, "", "stop", "")  # noqa: E731
        a = [started("100", "10", 1000), started("300", "100", 1001)]
        b = [started("20", "1", 1900), started("200", "20", 2000)]
        twice = [started("20", "1", 1900), started("200", "20", 1950), stop("200"), started("200", "20", 2000)]
        cases = {
            "under the id of an ended child, alone": ((100, 10, 1000), 2000, {self.A}, lambda read: [
                *a, read("100", "a"), stop("300"), read("300", "a"), stop("100"), *b, read("200", "b")]),
            "under the id of an ended child, while the other runs": ((100, 10, 1000), 2000, {self.A, self.B}, lambda read: [
                *a, read("100", "a"), stop("300"), stop("100"), *b, read("200", "b"), read("300", "b")]),
            "by a child of the id of an ended child, while the other runs": ((100, 10, 1000), 2000, {self.A, self.B}, lambda read: [
                *a, read("100", "a"), stop("300"), stop("100"), *b, read("200", "b"), started("500", "300", 2001), started("600", "500", 2002),
                read("600", "b")]),
            "under the id of an ended process of no entry file": ((100, 10, 1000), 2000, {self.B}, lambda read: [
                *a, read("100", "a"), stop("300"), stop("100"), started("900", "1", 1500), stop("900"), *b, read("200", "b"), read("900", "b")]),
            "under the id of an ended process of no entry file, after which both ran": ((100, 10, 1000), 2000, {self.A, self.B}, lambda read: [
                started("900", "1", 500), stop("900"), *a, read("100", "a"), stop("300"), stop("100"), *b, read("200", "b"), read("900", "b")]),
            "by a process whose start is missing": ((100, 10, 1000), 2000, {self.A}, lambda read: [
                *a, read("100", "a"), read("700", "a"), stop("300"), stop("100"), *b, read("200", "b")]),
            "by a child of a process whose start is missing": ((100, 10, 1000), 2000, {self.A}, lambda read: [
                *a, read("100", "a"), started("710", "700", 1002), read("710", "a"), stop("300"), stop("100"), *b, read("200", "b")]),
            "under the id of a child that a root process without a start has too": ((100, 10, 1000), 2000, {self.A, self.B}, lambda read: [
                started("100", "10", 1000), started("200", "100", 1001), read("200", "a"), stop("100"), read("200", "b")]),
            "two root processes with one id and no start": ((200, 10, 1000), 2000, {self.A, self.B}, lambda read: [
                read("200", "a"), read("200", "b")]),
            "a record without a start time and two starts with its ids": ((100, 10, 1000), None, {self.B}, lambda read: [
                *a, read("100", "a"), stop("300"), stop("100"), *twice, read("200", "b")]),
            "two records without a start time and with the same ids": ((200, 20, None), None, {self.A, self.B}, lambda read: [
                *twice, read("200", "b")]),
        }
        for case, (root, b_started, concerned, lines) in cases.items():
            with self.subTest(case):
                self.assertEqual(concerned, set(self.checked(root, lines, b_started=b_started)[1]))


class WindowsGitAttributionTests(unittest.TestCase):
    """Git read attribution on a written neutral ETW event file, where process environments are absent."""

    def test_windows_git_pathspecs_commands_and_non_git_listings_are_attributed(self) -> None:
        recording = WrittenRecording(self.addCleanup, {"tests/git_win.py": "", "src/app.py": "print(1)\n"},
                                     [suite("a", ["tests/git_win.py"], entry_selection=True, paths=[],
                                            entry_paths={"tests/git_win.py": []})])
        recording.unit("1-git", "tests/git_win.py", 100, 10, ["python.exe", "tests/git_win.py"])
        git_exe = "C:\\Program Files\\Git\\cmd\\git.exe"
        prefix = recording.prefix
        root_arg = recording.root.replace("\\", "\\\\")
        unheld = "a" * 40
        recording.events([
            ("100", "10", "start", PYTHON),
            ("100", "10", "open", prefix + "\\tests\\git_win.py"),
            ("100", "10", "enum", prefix + "\\.git\\objects\\*"),
            ("201", "100", "start", git_exe, f'"{git_exe}" -C "{root_arg}" ls-files -z -- src/*.py'),
            ("201", "100", "open", prefix + "\\.git\\index"),
            ("202", "100", "start", git_exe, f'"{git_exe}" -C "{root_arg}" show HEAD:src/app.py'),
            ("202", "100", "open", prefix + "\\.git\\HEAD"),
            ("203", "100", "start", git_exe, f'"{git_exe}" -C "{root_arg}" cat-file -p {unheld}'),
            ("203", "100", "open", prefix + "\\.git\\HEAD"),
            ("204", "100", "start", git_exe, f'"{git_exe}" -C "{root_arg}" rev-parse --show-toplevel'),
            ("204", "100", "open", prefix + "\\.git\\HEAD"),
        ])
        checked = recording.fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        reads = recording.fixture.reads_of("tests/git_win.py")
        self.assertEqual(["src/app.py", "tests/git_win.py"], reads["paths"])
        self.assertEqual(["src/**.py", "src/**.py/**"], reads["directory_memberships"])


if __name__ == "__main__":
    unittest.main()
