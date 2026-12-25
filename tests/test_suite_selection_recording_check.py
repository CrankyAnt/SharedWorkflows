"""The recording step's start, exec and check on fixture repositories, against the stand-in strace and the stored strace
recordings of the fixtures' commands."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from tests import temporary_support
from tests.recording_fixtures import (ROOT, STRACE_RECORDINGS, RecordingFixture, StoredFixture, WorkFolderRemovalCases, load_recording,
                                     requires_linux, suite)
from tests.strace_stand_in import BASE, TMPDIR, detokenize

sys.path.insert(0, str(ROOT / "actions" / "suite-selection"))

import suite_selection  # noqa: E402

READER = """\
    from pathlib import Path
    print(Path("lib/data.txt").read_text())
    """

TWO_READER = "from pathlib import Path\nprint(Path('lib/data.txt').read_text(), Path('lib/other.txt').read_text())\n"
FILE_READER = "print(open('tests/{0}.py').read())\n"
PROBER = "import os\nprint(os.access('Directory.Build.props', os.F_OK))\n"
SETUP = ("python3", "-c", "print(open('requirements.txt').read())")
# A stand-in dotnet. Given a project file, it reads it and NuGet.Config, opens an absent Directory.Build.props and probes
# app/global.json through the lstat system call alone, as .NET's existence reads do on Linux; otherwise it reads nothing.
DOTNET = """\
import ctypes, sys
if sys.argv[2:3] == ["app/App.csproj"]:
    print(open(sys.argv[2]).read(), open("NuGet.Config").read())
    try:
        open("app/Directory.Build.props")
    except OSError:
        pass
    ctypes.CDLL(None, use_errno=True).syscall(6, b"app/global.json", ctypes.create_string_buffer(256))
"""
BUILDER = f"""\
    import subprocess, sys, tempfile
    from pathlib import Path
    program = Path(tempfile.mkdtemp()) / "dotnet"
    program.write_text("#!" + sys.executable + "\\n" + {DOTNET!r})
    program.chmod(0o755)
    subprocess.run([str(program), "build", "app/App.csproj"], check=True)
    subprocess.run([str(program), "--version"], check=True, cwd="tools")
    subprocess.run([str(program), "build", "src/App"], check=True)
    """

READING = StoredFixture("check-reader", {"tests/a.py": READER, "lib/data.txt": "data\n"}, {"a": ("python3", "tests/a.py")})
READING_TWO = StoredFixture("check-two-reader", {"tests/a.py": TWO_READER, "lib/data.txt": "data\n", "lib/other.txt": "other\n", "lib/gone.txt": ""},
                            {"a": ("python3", "tests/a.py")})
SETUPS = StoredFixture("check-setups", {"requirements.txt": "dependency\n", **{f"tests/{name}.py": FILE_READER.format(name) for name in ("a", "b", "c1", "c2")}},
                       {"deps": SETUP, **{name: ("python3", f"tests/{name}.py") for name in ("a", "b", "c1", "c2")}})
PROBING = StoredFixture("check-prober", {"tests/a.py": PROBER}, {"a": ("python3", "tests/a.py")})
# On Linux a backslash is a character of a file name: tests/a.py probes the absent name D:\Games\Example\game.exe and the
# directory with the name tools\cache from the checkout root, and tests/b.py the absent path D:/Games/Example/game.exe.
WINDOWS_PATH = "D:\\Games\\Example\\game.exe"
BACKSLASH_DIRECTORY = "tools\\cache"
BACKSLASH_PROBER = f"import os\nprint(os.path.exists({WINDOWS_PATH!r}), os.path.isdir({BACKSLASH_DIRECTORY!r}))\n"
SLASH_PROBER = "import os\nprint(os.path.exists('D:/Games/Example/game.exe'))\n"
BACKSLASH_READS = [{"path": WINDOWS_PATH, "kind": "any"}, {"path": BACKSLASH_DIRECTORY, "kind": "directory"}]
BACKSLASHES = StoredFixture("check-backslashes", {"tests/a.py": BACKSLASH_PROBER, "tests/b.py": SLASH_PROBER, BACKSLASH_DIRECTORY + "/keep.txt": ""},
                            {"a": ("python3", "tests/a.py"), "b": ("python3", "tests/b.py")})
TOOLCHAIN = StoredFixture("check-toolchain", {"tests/build.py": BUILDER, "app/App.csproj": "<Project />\n", "NuGet.Config": "<configuration />\n",
                                              "tools/readme.txt": "", "src/App/Program.cs": ""},
                          {"build": ("python3", "tests/build.py")})
# Independent test files and a collector that runs one of them as pytest's directory collection does: it lists the
# entry file's directory and, for each entry there, checks whether it is a directory, probes it for a virtual environment
# and checks whether it is a file, before it runs only the named file.
COLLECTOR = """\
    import os, runpy, sys
    from pathlib import Path
    target = Path(sys.argv[1])
    for entry in sorted(os.listdir(target.parent)):
        path = target.parent / entry
        if not path.is_dir() and not any((path / name).is_file() for name in ("pyvenv.cfg", "conda-meta/history")):
            path.is_file()
    runpy.run_path(str(target), run_name="__main__")
    """
SIBLING_TEST = "import unittest\n\n\nclass Test(unittest.TestCase):\n    def test_{0}(self):\n        self.assertTrue(True)\n"
SIBLINGS = StoredFixture("check-siblings", {"collect.py": COLLECTOR, **{f"tests/test_{name}.py": SIBLING_TEST.format(name) for name in "abc"}},
                         {"pytest": ("python3", "collect.py", "tests/test_a.py"),
                          "discover": ("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_a.py"),
                          "stat": ("stat", "-c", "%s", "tests/test_b.py")})
ENVIRONMENT_READER = ("import json, os, shutil\n"
                      "print(json.dumps({**{name: shutil.which(name) for name in ('alpha', 'beta')},"
                      " **{name: os.environ.get(name) for name in ('ALPHA_TOOLS', 'BETA_TOOLS', 'FIXTURE_PROFILE', 'UNPROVIDED')}}))\n")


def setup_location(fixture: RecordingFixture, name: str) -> Path:
    """A setup's own location with one tool of the setup's name."""
    location = fixture.base / "setups" / name
    location.mkdir(parents=True)
    tool = location / name
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    return location


# The fixtures whose commands python3 -m tests.record_strace_fixture records.
STORED = (READING, READING_TWO, SETUPS, PROBING, TOOLCHAIN, BACKSLASHES, SIBLINGS)
# The names that the .NET probe rules add in each directory of a project file, of a working directory and of a
# directory argument.
DOTNET_PROBES = ["Directory.Build.props", "Directory.Build.rsp", "Directory.Build.targets", "Directory.Packages.props", "NuGet.Config",
                 "NuGet.config", "global.json", "nuget.config"]
WORKING_PROBES = ["NuGet.Config", "NuGet.config", "global.json", "nuget.config"]
ARGUMENT_PROBES = [*DOTNET_PROBES, "Directory.Solution.props", "Directory.Solution.targets"]
# The existence reads of the three stand-in dotnet runs: the project file app/App.csproj from the checkout root, whose
# NuGet.Config it reads; no project in tools/; the directory argument src/App.
DOTNET_READS = [{"path": path, "kind": "any"} for path in sorted([
    *(name for name in ARGUMENT_PROBES if name != "NuGet.Config"), *(f"app/{name}" for name in DOTNET_PROBES),
    *(f"tools/{name}" for name in WORKING_PROBES), *(f"{directory}{name}" for directory in ("src/", "src/App/") for name in ARGUMENT_PROBES)])]


@requires_linux
class WorkFolderRemovalTests(WorkFolderRemovalCases, unittest.TestCase):
    def prepare(self, fixture: RecordingFixture) -> None:
        started = fixture.start()
        self.assertEqual(0, started.returncode, started.stderr)


@requires_linux
class RecordingCheckTests(unittest.TestCase):
    def test_exec_runs_the_entry_under_strace_with_the_mid_trace_set_without_root(self) -> None:
        fixture = READING.fixture(self.addCleanup, [suite("a", ["tests/a.py"], paths=["tests/a.py", "lib/data.txt"])])
        self.assertEqual(0, fixture.start().returncode)
        ran = fixture.exec_entry("tests/a.py")
        self.assertEqual(0, ran.returncode, ran.stderr)
        self.assertIn("data", ran.stdout)
        self.assertNotEqual(0, os.geteuid())
        [unit] = [json.loads(path.read_text(encoding="utf-8")) for path in (fixture.output / "units").glob("*.json")]
        recorder = unit["recorder"]
        self.assertEqual(["strace", "-f", "--seccomp-bpf"], recorder[:3])
        traced = set(recorder[recorder.index("-e") + 1].removeprefix("trace=").replace("?", "").split(","))
        self.assertEqual({"open", "openat", "openat2", "execve", "execveat", "getdents", "getdents64", "access", "faccessat",
                          "faccessat2", "stat", "lstat", "newfstatat", "statx", "readlink", "readlinkat",
                          "chdir", "fchdir", "clone", "clone3", "fork", "vfork"}, traced)
        trace = str(fixture.output / "traces" / f"{unit['unit']}.strace")
        self.assertEqual([[*recorder[1:recorder.index("-e")], "-o", trace, *recorder[recorder.index("-e"):], "--", "python3", "tests/a.py"]],
                         fixture.stand_in_calls())

    def test_setup_runs_under_strace_and_returns_its_exit_code(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"lib/data.txt": "data\n"}, [suite("a", ["lib/data.txt"], paths=[])])
        fixture.start()
        ran = fixture.exec_setup("deps", "python3", "-c", "import sys; sys.exit(3)")
        self.assertEqual(3, ran.returncode)
        [call] = fixture.stand_in_calls()
        self.assertEqual(["--", "python3", "-c", "import sys; sys.exit(3)"], call[call.index("--"):])

    def test_check_passes_when_every_read_lies_inside_the_stored_lists(self) -> None:
        # The entry file's imports look up modules in its directory tests/.
        fixture = READING.fixture(self.addCleanup, [suite("a", ["tests/a.py"], paths=["tests/*.py", "lib/**"], lookup_directories=["tests"])])
        checked = fixture.record(["tests/a.py"])
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        additions = fixture.additions()
        self.assertEqual([], load_recording().additions_lines(additions))
        self.assertEqual(["tests/a.py"], list(additions["suites"][0]["durations"]))
        self.assertIn("lies inside the stored lists", fixture.summary.read_text(encoding="utf-8"))

    def test_check_fails_names_the_exact_additions_and_apply_makes_the_same_recording_pass(self) -> None:
        fixture = READING_TWO.fixture(self.addCleanup, [suite("a", ["tests/a.py"], paths=["tests/a.py", "lib/data.txt", "lib/gone.txt"])])
        fixture.ci_run(event="pull_request", run_id="123")
        checked = fixture.record(["tests/a.py"])
        self.assertEqual(1, checked.returncode, checked.stdout + checked.stderr)
        actual = fixture.additions()
        self.assertEqual(["tests/a.py"], list(actual["suites"][0].pop("durations")))
        self.assertEqual({"kind": "additions", "suite_list": "suites.json", "suites": [
            {"suite": "a", "create": False, "recorded_entries": ["tests/a.py"],
             "reads": {"paths": ["lib/other.txt"], "existence_reads": [], "directory_memberships": [], "lookup_directories": ["tests"],
                       "module_lookups": {}}}]}, actual)
        self.assertIn("`lib/other.txt`", checked.stdout)
        summary = fixture.summary.read_text(encoding="utf-8")
        self.assertIn("| `a` | path `lib/other.txt` |", summary)
        self.assertIn("the repository's own workflow `Apply recorded additions`", summary, "the route of a consumer without the fixed caller automation.yml")
        self.assertNotIn("automation", summary)
        self.assertNotIn("actions/recording", summary, "no path into the tree of the shared parts")
        # The same check in a consumer that holds the fixed caller of the automation workflow names that caller's route.
        caller = fixture.root / ".github" / "workflows" / "automation.yml"
        caller.parent.mkdir(parents=True)
        caller.write_text("jobs:\n  automation:\n    uses: CrankyAnt/SharedWorkflows/.github/workflows/automation.yml@v1\n", encoding="utf-8")
        fixture.summary.unlink()
        self.assertEqual(1, fixture.check().returncode)
        summary = fixture.summary.read_text(encoding="utf-8")
        self.assertIn("the part `additions` of the automation workflow", summary)
        self.assertIn('section "Additions" of the suite-selection consumer kit', summary)
        self.assertNotIn("Apply recorded additions", summary)
        caller.unlink()
        applied = fixture.apply()
        self.assertEqual(0, applied.returncode, applied.stderr)
        self.assertEqual(["lib/data.txt", "lib/gone.txt", "lib/other.txt", "tests/a.py"], fixture.suite("a")["paths"])
        self.assertEqual(["tests"], fixture.suite("a")["lookup_directories"])
        again = fixture.check()
        self.assertEqual(0, again.returncode, again.stdout + again.stderr)

    def test_the_check_s_route_follows_the_run_that_the_fixture_states_and_never_the_job_s_own(self) -> None:
        fixture = READING_TWO.fixture(self.addCleanup, [suite("a", ["tests/a.py"], paths=["tests/a.py", "lib/data.txt"])])
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "1", "GITHUB_EVENT_NAME": "push"}):
            self.assertEqual(1, fixture.record(["tests/a.py"]).returncode)
            summary = fixture.summary.read_text(encoding="utf-8")
            self.assertNotIn("belongs to no pull request", summary, "the job's own push run reached the recording's commands")
            self.assertIn("by hand with the run id of the pull request's validation run", summary, "a fixture that states no run has no run id")
            fixture.summary.unlink()
            fixture.ci_run(event="schedule", run_id="7")
            self.assertEqual(1, fixture.check().returncode)
        self.assertIn("This schedule run belongs to no pull request", fixture.summary.read_text(encoding="utf-8"))

    def test_a_pull_request_run_keeps_a_stored_read_that_no_run_makes(self) -> None:
        fixture = READING.fixture(self.addCleanup, [suite("a", ["tests/a.py"], paths=["tests/a.py", "lib/gone.txt"], directory_memberships=["lib"],
                                                          existence_reads=[{"path": "old", "kind": "any"}])],
                                  {"lib/gone.txt": "", "lib/new.txt": ""})
        checked = fixture.record(["tests/a.py"])
        self.assertEqual(1, checked.returncode)
        self.assertEqual(0, fixture.apply().returncode)
        stored = fixture.suite("a")
        self.assertEqual(["lib/data.txt", "lib/gone.txt", "tests/a.py"], stored["paths"])
        self.assertEqual(["lib"], stored["directory_memberships"])
        self.assertEqual([{"path": "old", "kind": "any"}], stored["existence_reads"])

    def test_check_assigns_a_setups_reads_to_the_suites_and_entry_files_in_the_shard_that_state_it(self) -> None:
        fixture = SETUPS.fixture(self.addCleanup, [
            suite("whole-with-setup", ["tests/a.py"], paths=["tests/a.py"], setups=["deps"]),
            suite("whole-without-setup", ["tests/b.py"], paths=["tests/b.py"]),
            suite("per-entry", ["tests/c1.py", "tests/c2.py"], entry_selection=True, paths=[],
                  entry_paths={"tests/c1.py": ["tests/c1.py"], "tests/c2.py": ["tests/c2.py"]}, entry_setups={"tests/c1.py": ["deps"]}),
        ])
        fixture.start()
        self.assertEqual(0, fixture.exec_setup("deps", *SETUP).returncode)
        for entry in ("tests/a.py", "tests/b.py", "tests/c1.py", "tests/c2.py"):
            self.assertEqual(0, fixture.exec_entry(entry).returncode)
        checked = fixture.check()
        self.assertEqual(1, checked.returncode, checked.stdout + checked.stderr)
        changes = {item["suite"]: item for item in fixture.additions()["suites"]}
        with_reads = [name for name in ("whole-with-setup", "whole-without-setup", "per-entry")
                      if name in changes and ("reads" in changes[name] or "entries" in changes[name] or changes[name].get("create"))]
        self.assertEqual(["whole-with-setup", "per-entry"], with_reads)
        self.assertEqual(["requirements.txt"], changes["whole-with-setup"]["reads"]["paths"])
        self.assertEqual({"tests/c1.py"}, set(changes["per-entry"]["entries"]))
        self.assertEqual(["requirements.txt"], changes["per-entry"]["entries"]["tests/c1.py"]["paths"])

    def test_an_extra_existence_read_covers_a_recorded_probe_of_an_absent_file(self) -> None:
        for extra, code in (([], 1), ([{"path": "Directory.Build.props", "kind": "any"}], 0)):
            with self.subTest(extra=extra):
                fixture = PROBING.fixture(self.addCleanup, [suite("a", ["tests/a.py"], paths=["tests/a.py"], extra_existence_reads=extra)])
                checked = fixture.record(["tests/a.py"])
                self.assertEqual(code, checked.returncode, checked.stdout + checked.stderr)
                if code:
                    self.assertIn("existence `Directory.Build.props`", checked.stdout)

    def test_a_stored_existence_read_with_a_backslash_covers_the_same_recorded_read_of_a_linux_suite(self) -> None:
        for field in ("existence_reads", "extra_existence_reads"):
            for read in BACKSLASH_READS:
                with self.subTest(field=field, kind=read["kind"]):
                    [other] = [item for item in BACKSLASH_READS if item != read]
                    fixture = BACKSLASHES.fixture(self.addCleanup, [suite("a", ["tests/a.py"], paths=["tests/a.py"], **{field: [read]})])
                    checked = fixture.record(["tests/a.py"])
                    self.assertEqual(1, checked.returncode, checked.stdout + checked.stderr)
                    [change] = fixture.additions()["suites"]
                    self.assertEqual([other], change["reads"]["existence_reads"])
        fixture = BACKSLASHES.fixture(self.addCleanup, [suite("a", ["tests/a.py"], paths=["tests/a.py"], existence_reads=BACKSLASH_READS)])
        checked = fixture.record(["tests/a.py"])
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)

    def test_a_stored_existence_read_with_a_backslash_does_not_cover_the_path_with_slashes_in_a_linux_suite(self) -> None:
        fixture = BACKSLASHES.fixture(self.addCleanup, [suite("b", ["tests/b.py"], paths=["tests/b.py"],
                                                              existence_reads=[{"path": WINDOWS_PATH, "kind": "any"}])])
        checked = fixture.record(["tests/b.py"])
        self.assertEqual(1, checked.returncode, checked.stdout + checked.stderr)
        [change] = fixture.additions()["suites"]
        self.assertEqual([{"path": "D:/Games/Example/game.exe", "kind": "any"}], change["reads"]["existence_reads"])
        self.assertIn("existence `D:/Games/Example/game.exe`", checked.stdout)

    def test_a_pull_request_run_adds_the_dotnet_probe_rules_that_the_mid_trace_set_misses(self) -> None:
        fixture = TOOLCHAIN.fixture(self.addCleanup, [suite("a", ["tests/build.py"], paths=["tests/build.py", "app/App.csproj", "NuGet.Config"])])
        checked = fixture.record(["tests/build.py"])
        self.assertEqual(1, checked.returncode, checked.stdout + checked.stderr)
        traces = "".join(path.read_text(encoding="utf-8") for path in (fixture.output / "traces").glob("*.strace"))
        self.assertIn('"app/App.csproj"', traces)
        self.assertIn('lstat("app/global.json"', traces)
        [change] = fixture.additions()["suites"]
        self.assertEqual([], change["reads"]["paths"])
        self.assertEqual(DOTNET_READS, change["reads"]["existence_reads"])
        self.assertEqual(0, fixture.apply().returncode)
        self.assertEqual(0, fixture.check().returncode)

    def test_a_full_recording_holds_the_dotnet_probe_rules_once_beside_the_probes_it_sees(self) -> None:
        fixture = TOOLCHAIN.fixture(self.addCleanup, [suite("a", ["tests/build.py"], paths=[])])
        checked = fixture.record(["tests/build.py"], full=True)
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        traces = "".join(path.read_text(encoding="utf-8") for path in (fixture.output / "traces").glob("*.strace"))
        self.assertIn('lstat("app/global.json"', traces)
        reads = fixture.reads_of("tests/build.py")
        self.assertEqual(["NuGet.Config", "app/App.csproj", "tests/build.py"], reads["paths"])
        # Beside them the recording holds the interpreter's stat of its script directory.
        self.assertEqual(sorted([*DOTNET_READS, {"path": "tests", "kind": "directory"}], key=lambda read: read["path"]), reads["existence_reads"])

    def test_check_requires_a_stored_list_for_a_suite_without_one(self) -> None:
        fixture = READING.fixture(self.addCleanup, [suite("a", ["tests/a.py"])])
        checked = fixture.record(["tests/a.py"])
        self.assertEqual(1, checked.returncode)
        self.assertTrue(fixture.additions()["suites"][0]["create"])
        self.assertEqual(0, fixture.apply().returncode)
        self.assertIn("lib/data.txt", fixture.suite("a")["paths"])
        self.assertEqual(0, fixture.check().returncode)

    def test_an_entry_file_sees_the_job_s_environment_before_its_setups_and_only_what_its_stated_setups_provide(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": ENVIRONMENT_READER, "tests/b.py": ENVIRONMENT_READER}, [
            suite("states-alpha", ["tests/a.py"], paths=[], setups=["alpha"]),
            suite("states-none", ["tests/b.py"], paths=[]),
        ])
        alpha, beta = (setup_location(fixture, name) for name in ("alpha", "beta"))
        with mock.patch.dict(os.environ, {"FIXTURE_PROFILE": "job"}):
            self.assertEqual(0, fixture.start().returncode)
        for name, location in (("alpha", alpha), ("beta", beta)):
            provided = fixture.provide(name, "--path", str(location), "--variable", f"{name.upper()}_TOOLS={location}")
            self.assertEqual(0, provided.returncode, provided.stderr)
        self.assertEqual(0, fixture.provide("alpha", "--variable", f"FIXTURE_PROFILE={alpha}").returncode)
        # After start the setups change the job's environment, as GITHUB_PATH and GITHUB_ENV do: they put their tool
        # directories and a strace of their own on PATH and set variables, provided or not.
        seen = {}
        for entry in ("tests/a.py", "tests/b.py"):
            ran = self.run_in_changed_job(fixture, [beta, alpha], entry)
            self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
            seen[entry] = json.loads(ran.stdout.strip().splitlines()[-1])
        self.assertEqual({"alpha": str(alpha / "alpha"), "beta": None, "ALPHA_TOOLS": str(alpha), "BETA_TOOLS": None,
                          "FIXTURE_PROFILE": str(alpha), "UNPROVIDED": None}, seen["tests/a.py"])
        self.assertEqual({"alpha": None, "beta": None, "ALPHA_TOOLS": None, "BETA_TOOLS": None, "FIXTURE_PROFILE": "job",
                          "UNPROVIDED": None}, seen["tests/b.py"])

    def test_start_takes_the_job_s_environment_from_the_snapshot_that_base_wrote_before_the_setups(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/b.py": ENVIRONMENT_READER}, [suite("states-none", ["tests/b.py"], paths=[])])
        snapshot = fixture.base / "environment.json"
        with mock.patch.dict(os.environ, {"FIXTURE_PROFILE": "job"}):
            self.assertEqual(0, fixture.run("base", "--file", str(snapshot)).returncode)
        with mock.patch.dict(os.environ, {"FIXTURE_PROFILE": "set up", "UNPROVIDED": "leak"}):
            started = fixture.run("start", "--output", str(fixture.output), "--environment", str(snapshot))
        self.assertEqual(0, started.returncode, started.stderr)
        ran = self.run_in_changed_job(fixture, [], "tests/b.py")
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        self.assertEqual({"alpha": None, "beta": None, "ALPHA_TOOLS": None, "BETA_TOOLS": None, "FIXTURE_PROFILE": "job", "UNPROVIDED": None},
                         json.loads(ran.stdout.strip().splitlines()[-1]))

    def test_start_refuses_to_record_on_another_interpreter_than_the_snapshot_s_own(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/b.py": ""}, [suite("states-none", ["tests/b.py"], paths=[])])
        snapshot = fixture.base / "environment.json"
        other = setup_location(fixture, "python3")
        self.assertEqual(0, fixture.run_with_path(os.pathsep.join([str(other), os.environ.get("PATH", "")]), "base", "--file", str(snapshot)).returncode)
        started = fixture.run("start", "--output", str(fixture.output), "--environment", str(snapshot))
        self.assertEqual(2, started.returncode, started.stdout + started.stderr)
        self.assertIn("python3", started.stderr)

    @staticmethod
    def run_in_changed_job(fixture: RecordingFixture, directories: list[Path], entry: str):
        """Run ``entry`` under exec in a job whose setups put ``directories`` and a failing strace first on PATH and set
        variables."""
        failing = fixture.base / "failing-strace"
        if not failing.is_dir():
            failing.mkdir()
            (failing / "strace").write_text("#!/bin/sh\nexit 97\n", encoding="utf-8")
            (failing / "strace").chmod(0o755)
        job_path = os.pathsep.join([*map(str, directories), str(failing), str(fixture.stand_in / "bin"), os.environ.get("PATH", "")])
        changed = {"BETA_TOOLS": str(fixture.base / "setups" / "beta"), "FIXTURE_PROFILE": "set up", "UNPROVIDED": "leak"}
        with mock.patch.dict(os.environ, changed):
            return fixture.run_with_path(job_path, "exec", "--output", str(fixture.output), "--entry", entry, "--suites", "suites.json",
                                         "--", "python3", entry)

    def test_exec_refuses_an_entry_file_that_states_a_setup_the_job_did_not_install(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": ENVIRONMENT_READER}, [suite("a", ["tests/a.py"], paths=[], setups=["alpha"])])
        self.assertEqual(0, fixture.start().returncode)
        ran = fixture.exec_entry("tests/a.py")
        self.assertEqual(2, ran.returncode, ran.stdout + ran.stderr)
        self.assertIn("the setup alpha that tests/a.py states was not installed in this job", ran.stderr)

    def test_a_setup_that_exec_ran_counts_as_installed_and_provides_nothing_by_itself(self) -> None:
        fixture = SETUPS.fixture(self.addCleanup, [suite("a", ["tests/a.py"], paths=["tests/a.py"], setups=["deps"])])
        self.assertEqual(0, fixture.start().returncode)
        self.assertEqual(0, fixture.exec_setup("deps", *SETUP).returncode)
        ran = fixture.exec_entry("tests/a.py")
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)

    def test_provide_refuses_a_tool_directory_that_does_not_exist(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": ""}, [suite("a", ["tests/a.py"], paths=[])])
        self.assertEqual(0, fixture.start().returncode)
        provided = fixture.provide("alpha", "--path", str(fixture.base / "missing"))
        self.assertEqual(2, provided.returncode)
        self.assertIn("missing", provided.stderr)

    def test_start_fails_with_a_clear_message_when_strace_is_missing(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"lib/data.txt": ""}, [suite("a", ["lib/data.txt"], paths=[])])
        started = fixture.run_with_path("/nonexistent", "start", "--output", str(fixture.output))
        self.assertEqual(2, started.returncode)
        self.assertIn("strace is not on PATH", started.stderr)

    def test_a_test_write_outside_its_setups_grants_is_reported_as_a_departure_while_the_test_still_runs(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/write.py": "print('ran')\n"},
                                   [suite("a", ["tests/write.py"], paths=["tests/write.py"], setups=["writer"])])
        granted = fixture.base / "granted"
        granted.mkdir()
        outside = fixture.base / "outside"
        outside.mkdir()
        self.assertEqual(0, fixture.start().returncode)
        provided = fixture.provide("writer", "--write", str(granted))
        self.assertEqual(0, provided.returncode, provided.stderr)
        ran = fixture.exec_entry("tests/write.py")
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        self.assertIn("ran", ran.stdout)
        [unit_file] = list((fixture.output / "units").glob("*.json"))
        unit = json.loads(unit_file.read_text(encoding="utf-8"))
        # Write inside TMPDIR, inside the setup's grant, and outside both (into the checkout and into an ungranted directory).
        (fixture.output / "traces" / unit["trace"]).write_text(
            f'100 openat(AT_FDCWD<{fixture.root}>, "{unit["temporary"]}/ok.txt", O_WRONLY|O_CREAT|O_TRUNC, 0666) = 3<{unit["temporary"]}/ok.txt>\n'
            f'100 openat(AT_FDCWD<{fixture.root}>, "{granted}/ok.txt", O_WRONLY|O_CREAT|O_TRUNC, 0666) = 4<{granted}/ok.txt>\n'
            f'100 openat(AT_FDCWD<{fixture.root}>, "leaked.txt", O_WRONLY|O_CREAT|O_TRUNC, 0666) = 5<{fixture.root}/leaked.txt>\n'
            f'100 openat(AT_FDCWD<{fixture.root}>, "{outside}/leaked.txt", O_WRONLY|O_CREAT|O_TRUNC, 0666) = 6<{outside}/leaked.txt>\n',
            encoding="utf-8",
        )
        checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertIn("Departure:", checked.stdout)
        self.assertIn("leaked.txt", checked.stdout)
        self.assertIn(f"{outside}/leaked.txt", checked.stdout)
        self.assertNotIn(f"{granted}/ok.txt", checked.stdout)
        self.assertNotIn(f"{unit['temporary']}/ok.txt", checked.stdout)
        summary = fixture.summary.read_text(encoding="utf-8")
        self.assertIn("### Departures", summary)
        self.assertIn("`leaked.txt`", summary)
        self.assertIn(f"`{outside}/leaked.txt`", summary)
        self.assertNotIn(f"{granted}/ok.txt", summary)

    def test_many_write_departures_are_bounded_in_log_annotations_and_summary(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/write.py": "print('ran')\n"},
                                   [suite("a", ["tests/write.py"], paths=["tests/write.py"])])
        self.assertEqual(0, fixture.start().returncode)
        self.assertEqual(0, fixture.exec_entry("tests/write.py").returncode)
        [unit_file] = list((fixture.output / "units").glob("*.json"))
        unit = json.loads(unit_file.read_text(encoding="utf-8"))
        trace_lines = [
            f'100 openat(AT_FDCWD<{fixture.root}>, "out/file_{index:03d}.txt", O_WRONLY|O_CREAT|O_TRUNC, 0666) = {index + 3}<{fixture.root}/out/file_{index:03d}.txt>\n'
            for index in range(150)
        ]
        (fixture.output / "traces" / unit["trace"]).write_text("".join(trace_lines), encoding="utf-8")
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        departure_lines = [line for line in checked.stdout.splitlines() if line.startswith("Departure:")]
        warning_lines = [line for line in checked.stdout.splitlines() if line.startswith("::warning::")]
        self.assertLessEqual(len(departure_lines), 15, departure_lines)
        self.assertEqual(1, len(warning_lines), warning_lines)
        self.assertIn("140 more paths", checked.stdout)
        self.assertIn("150 total", checked.stdout)
        self.assertIn("`out/file_000.txt`", checked.stdout)
        self.assertNotIn("`out/file_149.txt`", checked.stdout)
        summary = fixture.summary.read_text(encoding="utf-8")
        table_rows = [line for line in summary.splitlines() if line.startswith("| `a`: `tests/write.py` |")]
        self.assertLessEqual(len(table_rows), 15, table_rows)
        self.assertIn("140 more paths", summary)
        self.assertIn("150 total", summary)
        self.assertNotIn("`out/file_149.txt`", summary)

    def test_a_complete_pull_request_run_replaces_stored_lists_and_an_incomplete_one_only_adds(self) -> None:
        files = {
            "tests/complete.py": "print('2 passed in 0.01s')\n",
            "tests/skipped.py": "print('1 passed, 1 skipped in 0.01s')\n",
            "tests/deselected.py": "print('1 passed, 1 deselected in 0.01s')\n",
            "lib/stale.txt": "",
            "lib/new.txt": "",
        }
        entries = ["tests/complete.py", "tests/skipped.py", "tests/deselected.py"]
        fixture = RecordingFixture(self.addCleanup, files, [
            suite("per-entry", entries, entry_selection=True, paths=[],
                  entry_paths={entry: [entry, "lib/stale.txt"] for entry in entries}),
        ])
        self.assertEqual(0, fixture.start().returncode)
        for entry in entries:
            self.assertEqual(0, fixture.exec_entry(entry).returncode)
        for unit_file in (fixture.output / "units").glob("*.json"):
            unit = json.loads(unit_file.read_text(encoding="utf-8"))
            (fixture.output / "traces" / unit["trace"]).write_text(
                f'100 openat(AT_FDCWD<{fixture.root}>, "{unit["name"]}", O_RDONLY) = 3<{fixture.root}/{unit["name"]}>\n'
                f'100 openat(AT_FDCWD<{fixture.root}>, "lib/new.txt", O_RDONLY) = 4<{fixture.root}/lib/new.txt>\n',
                encoding="utf-8",
            )
        checked = fixture.check()
        self.assertEqual(1, checked.returncode, checked.stdout + checked.stderr)
        applied = fixture.apply()
        self.assertEqual(0, applied.returncode, applied.stderr)
        stored = fixture.suite("per-entry")["entry_paths"]
        self.assertEqual(["lib/new.txt", "tests/complete.py"], stored["tests/complete.py"])
        self.assertEqual(["lib/new.txt", "lib/stale.txt", "tests/skipped.py"], stored["tests/skipped.py"])
        self.assertEqual(["lib/new.txt", "lib/stale.txt", "tests/deselected.py"], stored["tests/deselected.py"])

    def test_a_complete_pull_request_run_with_only_stale_reads_exits_0_and_records_the_replacement(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": "print('3 passed in 0.02s')\n", "lib/stale.txt": ""},
                                   [suite("per-entry", ["tests/a.py"], entry_selection=True, paths=["tests/a.py", "lib/stale.txt"],
                                          entry_paths={"tests/a.py": ["tests/a.py", "lib/stale.txt"]})])
        self.assertEqual(0, fixture.start().returncode)
        self.assertEqual(0, fixture.exec_entry("tests/a.py").returncode)
        [unit_file] = list((fixture.output / "units").glob("*.json"))
        unit = json.loads(unit_file.read_text(encoding="utf-8"))
        (fixture.output / "traces" / unit["trace"]).write_text(
            f'100 openat(AT_FDCWD<{fixture.root}>, "tests/a.py", O_RDONLY) = 3<{fixture.root}/tests/a.py>\n',
            encoding="utf-8",
        )
        github_output = fixture.base / "github-output.txt"
        checked = fixture.run("check", "--output", str(fixture.output), "--suites", "suites.json", "--github-output", str(github_output))
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        output_text = github_output.read_text(encoding="utf-8")
        self.assertIn(f"file={fixture.output / 'additions.json'}\n", output_text)
        self.assertNotIn("reported=", output_text)
        self.assertEqual(0, fixture.apply().returncode)
        self.assertEqual(["tests/a.py"], fixture.suite("per-entry")["entry_paths"]["tests/a.py"])


@requires_linux
class SiblingReadsTests(unittest.TestCase):
    """The stored recordings of SIBLINGS: a Python run of one test file that stats the other test files of its directory,
    and a stat of one of them by a program without a lookup report."""

    ENTRIES = ["tests/test_a.py", "tests/test_b.py"]

    def recorded(self, command: str) -> RecordingFixture:
        """A full recording of tests/test_a.py run by the stored command ``command``, with the stat of tests/test_b.py
        beside it, checked."""
        fixture = SIBLINGS.fixture(self.addCleanup, [suite("tests", self.ENTRIES, entry_selection=True, paths=[],
                                                           entry_paths={entry: [] for entry in self.ENTRIES})])
        self.assertEqual(0, fixture.start(full=True).returncode)
        for entry, name in (("tests/test_a.py", command), ("tests/test_b.py", "stat")):
            ran = fixture.exec_entry(entry, *SIBLINGS.commands[name])
            self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        return fixture

    def test_a_pytest_shaped_run_reads_its_entry_file_and_no_sibling_and_a_change_of_a_sibling_selects_only_its_reader(self) -> None:
        fixture = self.recorded("pytest")
        reads = fixture.reads_of("tests/test_a.py")
        self.assertEqual(["collect.py", "tests/test_a.py"], reads["paths"])
        self.assertFalse([read for read in reads["existence_reads"] if read["path"].startswith(("tests/test_b.py", "tests/test_c.py"))], reads)
        self.assertIn("tests", reads["directory_memberships"])
        applied = fixture.apply(fixture.output / "full-recording.json")
        self.assertEqual(0, applied.returncode, applied.stdout + applied.stderr)
        suites = suite_selection.load_suite_list(fixture.root / "suites.json")
        tracked = frozenset(filter(None, fixture.git("ls-files", "-z").split("\0")))
        for changed, entries in ((["tests/test_b.py"], ("tests/test_b.py",)), (["tests/test_c.py"], ()), (["tests/test_a.py"], ("tests/test_a.py",))):
            with self.subTest(changed=changed):
                (decision,) = suite_selection.select(suites, changed, previous_tracked=tracked, current_tracked=tracked).decisions
                self.assertEqual(entries, decision.entries if decision.run else ())

    def test_a_unittest_discovery_of_one_file_reads_no_sibling_that_it_only_stats(self) -> None:
        reads = self.recorded("discover").reads_of("tests/test_a.py")
        self.assertIn("tests/test_a.py", reads["paths"])
        self.assertFalse([path for path in reads["paths"] if path in ("tests/test_b.py", "tests/test_c.py")], reads)

    def test_a_program_without_a_lookup_report_reads_the_file_it_only_stats(self) -> None:
        self.assertEqual(["tests/test_b.py"], self.recorded("pytest").reads_of("tests/test_b.py")["paths"])


# The existence reads that the .NET probe rules give the stand-in dotnet's project file app/App.csproj when it resolves
# against the recording's start directory instead of the fixture.
START_DIRECTORY_PROBES = [*(name for name in ARGUMENT_PROBES if name.startswith("Directory.") and "Solution" not in name),
                          *(f"app/{name}" for name in DOTNET_PROBES)]


class VforkChildWorkingDirectoryTests(unittest.TestCase):
    """The stored trace of the stand-in dotnet starts of TOOLCHAIN, parsed as an outer recording parses it: the
    recording starts in the checkout, and the fixture lies outside it."""

    CHECKOUT, BASE = "/checkout", "/elsewhere/recording-fixture"

    def lines(self) -> list[str]:
        trace = STRACE_RECORDINGS / "commands" / TOOLCHAIN.name / "build.strace"
        return detokenize(trace.read_text(encoding="utf-8"), {TMPDIR: self.BASE + "/tmp", BASE: self.BASE}).splitlines(keepends=True)

    def parsed(self, lines: list[str]) -> list:
        recording = load_recording()
        trace = Path(self.enterContext(temporary_support.Directory())) / "build.strace"
        trace.write_text("".join(lines), encoding="utf-8")
        return recording.platform_recording(etw=False).parse_trace(trace, (self.CHECKOUT, self.BASE), self.CHECKOUT)

    def child_first(self, lines: list[str]) -> list[str]:
        """``lines`` with each vfork child's return of its execve written before its parent's clone return."""
        lines = list(lines)
        for index in range(len(lines) - 1):
            if "clone3 resumed>" in lines[index] or "vfork resumed>" in lines[index]:
                if "execve resumed>" in lines[index + 1]:
                    lines[index], lines[index + 1] = lines[index + 1], lines[index]
        return lines

    def test_a_vfork_child_gets_its_parents_working_directory_whichever_return_strace_writes_first(self) -> None:
        recording = load_recording()
        lines = self.lines()
        self.assertNotEqual(lines, self.child_first(lines))
        parent_first, swapped = self.parsed(lines), self.parsed(self.child_first(lines))
        self.assertEqual(parent_first, swapped)
        starts = [(event.arguments[1:], event.cwd) for event in swapped if event.kind == "exec" and event.executable == "dotnet"]
        self.assertEqual([(("build", "app/App.csproj"), f"{self.BASE}/repo"), (("--version",), f"{self.BASE}/repo/tools"),
                          (("build", "src/App"), f"{self.BASE}/repo")], starts)
        # A checkout without tracked files: the probe rules place a project file by its argument alone.
        project = recording.Checkout(Path(self.CHECKOUT), frozenset(), frozenset({""}), recording.suite_selection.IgnoreRules({}))
        recorded = recording.Start("python3", self.CHECKOUT, (f"{self.CHECKOUT}/tests/build.py",))
        for events in (parent_first, swapped):
            unit = recording.UnitRecording(events, f"{self.BASE}/tmp", project, self.CHECKOUT)
            derived = recording.derived_existence_reads(unit, recorded)
            self.assertEqual([], [path for path in START_DIRECTORY_PROBES if path in derived])

    def test_a_vfork_childs_opens_and_stats_before_its_parents_return_resolve_in_the_parents_working_directory(self) -> None:
        # The stand-in dotnet's first start, with an open and a stat by relative name that the child makes before its
        # execve, written before the parent's clone return.
        lines = self.lines()
        start = next(index for index, line in enumerate(lines) if "clone3(" in line)
        parent, child = lines[start].split(" ", 1)[0], lines[start + 1].split(" ", 1)[0]
        own = [f"{child} open(\"NuGet.Config\", O_RDONLY|O_CLOEXEC) = 3</{self.BASE}/repo/NuGet.Config>\n",
               f"{child} stat(\"app/global.json\", 0x7ffd0) = -1 ENOENT (No such file or directory)\n"]
        excerpt = [*lines[:start + 1], *own, *lines[start + 1:start + 4]]
        self.assertTrue(excerpt[-2].startswith(f"{parent} ") and "clone3 resumed" in excerpt[-2])
        for order in (excerpt, self.child_first(excerpt)):
            events = [(event.kind, event.path, event.cwd) for event in self.parsed(order) if event.pid == child]
            self.assertEqual([("read", f"{self.BASE}/repo/NuGet.Config", f"{self.BASE}/repo"),
                              ("absent", f"{self.BASE}/repo/app/global.json", f"{self.BASE}/repo")], events[:2])
            self.assertEqual(3, len(events))
            self.assertEqual("exec", events[2][0])
            self.assertTrue(events[2][1].startswith(f"{self.BASE}/tmp/") and events[2][1].endswith("/dotnet"), events[2])
            self.assertEqual(f"{self.BASE}/repo", events[2][2])


class CheckSummaryRouteTests(unittest.TestCase):
    """The route that the job summary of a failed check names: the consumer kit's in a consumer, for the form of the
    suite selection that the consumer runs, and the maintenance documentation's in the repository of the shared parts."""

    LINES = [("`a`", "path `lib/other.txt`")]
    CONSUMER = frozenset({"src/app.py", ".github/suites.json"})
    FIXED_CALLER = "jobs:\n  automation:\n    uses: CrankyAnt/SharedWorkflows/.github/workflows/automation.yml@v1\n"

    def summary(self, tracked: frozenset[str], run_id: str | None, event: str | None, automation: bool = True) -> str:
        recording = load_recording()
        return recording.check_summary(self.LINES, 1, recording.additions_route("additions.json", tracked, run_id, event, automation))

    def test_a_consumer_of_the_pipeline_is_sent_to_the_additions_part_of_the_automation_workflow_with_its_run_id(self) -> None:
        summary = self.summary(self.CONSUMER, "123456789", "pull_request")
        self.assertIn("the additions workflow, the part `additions` of the automation workflow, commits them onto its branch as the GitHub App, "
                      "and the run of `CI` on the new head decides.", summary)
        self.assertIn("When it comments that it cannot, start the fixed caller `automation.yml` by hand with the part `additions` and the run id `123456789` "
                      "(`gh workflow run automation.yml -f part=additions -f run-id=123456789`), and merge the pull request it opens", summary)
        self.assertNotIn("Apply recorded additions", summary, "a consumer of the pipeline holds no workflow of that name")
        self.assertNotIn("validation", summary, "a consumer of the pipeline has no validation run: its run is the run of `CI`")
        self.assertIn('section "Additions" of the suite-selection consumer kit', summary)
        self.assertIn("| `a` | path `lib/other.txt` |", summary)
        for text in ("actions/", "docs/maintaining.md", "CrankyAnt/SharedWorkflows", "recording.py"):
            self.assertNotIn(text, summary)

    def test_a_consumer_of_the_earlier_form_is_sent_to_its_own_additions_workflow_and_never_to_the_automation_caller(self) -> None:
        summary = self.summary(self.CONSUMER, "123456789", "pull_request", automation=False)
        self.assertIn("the additions workflow, the repository's own workflow `Apply recorded additions`, commits them onto its branch as the GitHub App, "
                      "and the validation of the new head decides.", summary)
        self.assertIn("When it comments that it cannot, start the workflow `Apply recorded additions` by hand with the run id `123456789`, and merge the pull request it opens",
                      summary)
        self.assertIn('section "When a repository adopted it earlier" of the suite-selection consumer kit', summary)
        for text in ("automation.yml", "part=additions", "automation workflow", "actions/", "docs/maintaining.md", "CrankyAnt/SharedWorkflows"):
            self.assertNotIn(text, summary)

    def test_a_consumer_run_of_no_pull_request_is_not_sent_to_a_workflow_that_refuses_it(self) -> None:
        for event in ("push", "repository_dispatch"):
            for automation, section in ((True, "Additions"), (False, "When a repository adopted it earlier")):
                with self.subTest(event=event, automation=automation):
                    summary = self.summary(self.CONSUMER, "55", event, automation)
                    self.assertNotIn("start the", summary)
                    self.assertIn(f"This {event} run belongs to no pull request", summary)
                    self.assertIn(f'section "{section}" of the suite-selection consumer kit', summary)
                    self.assertNotIn("actions/", summary)

    def test_a_consumer_check_outside_a_run_names_the_pull_request_s_run_without_a_number(self) -> None:
        self.assertIn("and the run id of the pull request's failed `CI` run (`gh workflow run automation.yml -f part=additions -f run-id=<run id>`)",
                      self.summary(self.CONSUMER, None, None))
        self.assertIn("by hand with the run id of the pull request's validation run, and merge", self.summary(self.CONSUMER, None, None, automation=False))

    def test_the_form_is_read_from_the_repository_s_automation_caller(self) -> None:
        recording = load_recording()
        cases = {"the fixed caller": (self.FIXED_CALLER, True),
                 "the fixed caller at another ref": (self.FIXED_CALLER.replace("@v1", "@v2"), True),
                 "no file": (None, False),
                 "a workflow of the repository's own under that name": ("jobs:\n  nightly:\n    runs-on: ubuntu-26.04\n    steps:\n      - run: make report\n", False),
                 "a caller of another shared workflow": (self.FIXED_CALLER.replace("automation.yml@", "pipeline.yml@"), False),
                 "a comment that names the call": ("# uses: CrankyAnt/SharedWorkflows/.github/workflows/automation.yml@v1\njobs: {}\n", False)}
        for name, (text, expected) in cases.items():
            with self.subTest(file=name), temporary_support.Directory() as directory:
                root = Path(directory)
                if text is not None:
                    (root / ".github" / "workflows").mkdir(parents=True)
                    (root / ".github" / "workflows" / "automation.yml").write_text(text, encoding="utf-8")
                self.assertEqual(expected, recording.holds_automation_caller(root))

    def test_the_repository_of_the_shared_parts_is_sent_to_validation_in_its_maintenance_documentation(self) -> None:
        for event in ("pull_request", "push"):
            with self.subTest(event=event):
                summary = self.summary(frozenset({"actions/recording/recording.py", "docs/maintaining.md"}), "1", event)
                self.assertIn('as "Validation" in `docs/maintaining.md` states', summary)
                self.assertIn("`additions.json`", summary)
                self.assertNotIn("consumer kit", summary)

    def test_every_read_inside_the_lists_names_no_route(self) -> None:
        summary = load_recording().check_summary([], 2, "any route")
        self.assertEqual("## Recording check\n\nEvery recorded read of 2 entry files lies inside the stored lists.\n", summary)


ACTION = Path(__file__).resolve().parents[1] / "actions" / "recording" / "action.yml"
BASH = shutil.which("bash")


def failure_step_script() -> str:
    """The script of the recording step's failure step: the block under ``run: |`` of the step that fails the job."""
    text = ACTION.read_text(encoding="utf-8")
    step = next(chunk for chunk in text.split("\n    - ") if 'exit "$STATUS"' in chunk)
    block = step.split("      run: |\n", 1)[1]
    return textwrap.dedent("".join(line + "\n" for line in block.split("\n") if line.startswith("        ") or not line.strip()))


@unittest.skipIf(BASH is None, "the step's script runs in Bash")
class RecordingStepFailureTests(unittest.TestCase):
    """The error annotation of the recording step's failure step, from the status, additions document and error message
    of check."""

    def run_step(self, status: str, additions: str = "", error: str = "") -> tuple[int, str]:
        environment = dict(os.environ, STATUS=status, ADDITIONS=additions, ERROR=error)
        ran = subprocess.run([str(BASH), "-c", failure_step_script()], capture_output=True, text=True, encoding="utf-8",
                             env=environment, check=False)
        return ran.returncode, ran.stdout

    def test_additions_name_the_additions_and_the_job_summary(self) -> None:
        status, output = self.run_step("1", additions="/runner/temp/recording/additions.json")
        self.assertEqual(1, status)
        self.assertEqual("::error::The recording check failed with exit code 1; the job summary lists the additions.\n", output)

    def test_a_recording_error_names_check_s_message_and_no_additions(self) -> None:
        message = "the ETW consumer (process 4242) ended before the stop; its log D:\\a\\_temp\\recording\\logs\\etw.log is empty"
        status, output = self.run_step("2", error=message)
        self.assertEqual(2, status)
        self.assertEqual(f"::error::The recording check failed with exit code 2: {message}\n", output)
        self.assertNotIn("addition", output)

    def test_a_message_of_several_lines_stays_one_annotation(self) -> None:
        status, output = self.run_step("2", error="the ETW consumer still runs; its log reads: 100% of\r\nline two")
        self.assertEqual(2, status)
        self.assertEqual("::error::The recording check failed with exit code 2: the ETW consumer still runs; its log reads: "
                         "100%25 of%0D%0Aline two\n", output)

    def test_a_failure_without_a_message_or_additions_points_to_the_step_s_log(self) -> None:
        # An uncaught exception in check exits with 1 and writes neither an additions document nor an error message.
        for code in ("1", "3"):
            with self.subTest(status=code):
                status, output = self.run_step(code)
                self.assertEqual(int(code), status)
                self.assertEqual(f"::error::The recording check failed with exit code {code}: the log of the check step holds "
                                 "its error.\n", output)


# A suite selected per entry file, a pooled suite with additions and a pooled suite without, each entry file with its own
# stored path; lib/other.txt lies outside every stored list.
KEEP_SUITES = {"always": [], "suites": [
    {"name": "per-entry", "entries": ["tests/a.py", "tests/b.py", "tests/c.py"], "command": ["python3"], "setups": [], "entry_selection": True,
     "paths": ["tests/a.py", "tests/b.py", "tests/c.py"],
     "entry_paths": {entry: [entry] for entry in ("tests/a.py", "tests/b.py", "tests/c.py")}},
    {"name": "pooled", "entries": ["tests/p1.py", "tests/p2.py"], "command": ["python3"], "setups": [], "paths": ["tests/p1.py", "tests/p2.py"]},
    {"name": "clean", "entries": ["tests/q.py"], "command": ["python3"], "setups": [], "paths": ["tests/q.py"]},
    {"name": "new-per-entry", "entries": ["tests/n1.py", "tests/n2.py"], "command": ["python3"], "setups": [], "entry_selection": True},
    {"name": "new-pooled", "entries": ["tests/m.py"], "command": ["python3"], "setups": []},
]}
KEEP_TRACKED = frozenset({"tests/a.py", "tests/b.py", "tests/c.py", "tests/p1.py", "tests/p2.py", "tests/q.py", "tests/n1.py", "tests/n2.py",
                          "tests/m.py", "lib/other.txt"})


class KeepPassedTests(unittest.TestCase):
    """``keep`` marks the entry files that a job's additions name in its passed list, so that a job whose check reports
    additions still stores the passes of its other entry files, and those with additions only under the applied lists."""

    def setUp(self) -> None:
        self.recording = load_recording()
        temporary = temporary_support.Directory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def additions(self, reads: dict[str, set[str]]) -> Path:
        """The additions document that check writes for a job that recorded each entry file of ``reads`` with those
        content reads."""
        selection = self.recording.suite_selection
        suite_list = selection.resolve_entries(selection.parse_suite_list(json.dumps(KEEP_SUITES)), set(KEEP_TRACKED))
        recorded = []
        for entry, paths in reads.items():
            unit = self.recording.Unit({"kind": "entry", "name": entry}, self.recording.Reads(paths=set(paths)))
            recorded.append((self.recording.suite_of(suite_list, unit.record), unit, unit.reads))
        document = self.recording.additions_document("suites.json", suite_list, recorded, KEEP_TRACKED)
        path = self.directory / "additions.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def passed(self, pairs: list[tuple[str, str]], *, bom: bool = False) -> Path:
        path = self.directory / "passed.json"
        path.write_text(("\ufeff" if bom else "") + json.dumps([{"suite": suite, "entry": entry} for suite, entry in pairs]), encoding="utf-8")
        return path

    def keep(self, additions: Path, passed: Path) -> int:
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            return self.recording.main(["keep", "--additions", str(additions), str(passed)])

    def kept(self, passed: Path) -> list[tuple[str, str]]:
        """The passed entry files that the list holds without the mark of additions."""
        return [(record["suite"], record["entry"]) for record in json.loads(passed.read_text(encoding="utf-8")) if "additions" not in record]

    def marked(self, passed: Path) -> list[tuple[str, str]]:
        """The passed entry files that the list holds with ``additions: true``."""
        return [(record["suite"], record["entry"]) for record in json.loads(passed.read_text(encoding="utf-8")) if record.get("additions") is True]

    def test_an_entry_file_with_additions_is_marked_and_every_other_passed_entry_file_of_the_job_stays_unmarked(self) -> None:
        additions = self.additions({"tests/a.py": {"tests/a.py"}, "tests/b.py": {"tests/b.py", "lib/other.txt"},
                                    "tests/c.py": {"tests/c.py"}, "tests/q.py": {"tests/q.py"}})
        passed = self.passed([("per-entry", "tests/a.py"), ("per-entry", "tests/b.py"), ("clean", "tests/q.py")])
        self.assertEqual(0, self.keep(additions, passed))
        self.assertEqual([("per-entry", "tests/a.py"), ("clean", "tests/q.py")], self.kept(passed))
        self.assertEqual([("per-entry", "tests/b.py")], self.marked(passed))

    def test_pooled_additions_mark_every_recorded_entry_file_of_their_suite_and_no_entry_file_of_another(self) -> None:
        additions = self.additions({"tests/p1.py": {"tests/p1.py"}, "tests/p2.py": {"tests/p2.py", "lib/other.txt"},
                                    "tests/a.py": {"tests/a.py"}, "tests/q.py": {"tests/q.py"}})
        document = json.loads(additions.read_text(encoding="utf-8"))
        self.assertEqual([("pooled", ["tests/p1.py", "tests/p2.py"])],
                         [(item["suite"], item["recorded_entries"]) for item in document["suites"]], "check pools the additions")
        passed = self.passed([("pooled", "tests/p1.py"), ("pooled", "tests/p2.py"), ("per-entry", "tests/a.py"), ("clean", "tests/q.py")])
        self.assertEqual(0, self.keep(additions, passed))
        self.assertEqual([("per-entry", "tests/a.py"), ("clean", "tests/q.py")], self.kept(passed))
        self.assertEqual([("pooled", "tests/p1.py"), ("pooled", "tests/p2.py")], self.marked(passed))

    def test_a_replacement_only_entry_without_additions_stays_unmarked(self) -> None:
        selection = self.recording.suite_selection
        suite_list = selection.resolve_entries(selection.parse_suite_list(json.dumps(KEEP_SUITES)), set(KEEP_TRACKED))
        recorded = []
        for entry, paths in (("tests/a.py", {"tests/a.py"}), ("tests/q.py", {"tests/q.py"})):
            unit = self.recording.Unit({"kind": "entry", "name": entry, "exit_code": 0, "skipped": 0, "deselected": 0},
                                       self.recording.Reads(paths=paths))
            recorded.append((self.recording.suite_of(suite_list, unit.record), unit, unit.reads))
        document = self.recording.additions_document("suites.json", suite_list, recorded, KEEP_TRACKED)
        additions = self.directory / "additions.json"
        additions.write_text(json.dumps(document), encoding="utf-8")
        passed = self.passed([("per-entry", "tests/a.py"), ("clean", "tests/q.py")])
        self.assertEqual(0, self.keep(additions, passed))
        self.assertEqual([("per-entry", "tests/a.py"), ("clean", "tests/q.py")], self.kept(passed))
        self.assertEqual([], self.marked(passed))

    def test_additions_document_records_durations_for_every_exit_zero_entry_file_without_failing_check(self) -> None:
        selection = self.recording.suite_selection
        suite_list = selection.resolve_entries(selection.parse_suite_list(json.dumps(KEEP_SUITES)), set(KEEP_TRACKED))
        clean = self.recording.Unit({"kind": "entry", "name": "tests/a.py", "exit_code": 0, "skipped": 0, "deselected": 0, "seconds": 3.456},
                                    self.recording.Reads(paths={"tests/a.py"}))
        skipped = self.recording.Unit({"kind": "entry", "name": "tests/b.py", "exit_code": 0, "skipped": 1, "deselected": 0, "seconds": 2.0},
                                      self.recording.Reads(paths={"tests/b.py"}))
        no_report = self.recording.Unit({"kind": "entry", "name": "tests/c.py", "exit_code": 0, "skipped": None, "deselected": 0, "seconds": 1.25},
                                        self.recording.Reads(paths={"tests/c.py"}))
        failed = self.recording.Unit({"kind": "entry", "name": "tests/q.py", "exit_code": 1, "skipped": 0, "deselected": 0, "seconds": 0.2},
                                     self.recording.Reads(paths={"tests/q.py"}))
        recorded = [(self.recording.suite_of(suite_list, u.record), u, u.reads) for u in (clean, skipped, no_report, failed)]
        document = self.recording.additions_document("suites.json", suite_list, recorded, KEEP_TRACKED)
        self.assertEqual([], self.recording.additions_lines(document), "durations alone are not read additions")
        by_suite = {item["suite"]: item for item in document["suites"]}
        self.assertEqual({"tests/a.py": 3.456, "tests/b.py": 2.0, "tests/c.py": 1.25}, by_suite["per-entry"].get("durations"))
        self.assertEqual(["tests/a.py"], sorted(by_suite["per-entry"].get("replace_entries", {})), "only clean entries replace stored lists")
        self.assertNotIn("clean", by_suite, "a failing entry records neither replacement nor duration")

    def test_check_outputs_name_entry_times_artifacts_separately_and_refuse_unknown_prefixes(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": "", "tests/b.py": "", "lib/other.txt": ""}, [
            suite("unit", ["tests/a.py", "tests/b.py"], entry_selection=True, paths=["tests/a.py", "tests/b.py"],
                  entry_paths={"tests/a.py": ["tests/a.py"], "tests/b.py": ["tests/b.py"]}),
        ])
        (fixture.output / "units").mkdir(parents=True, exist_ok=True)
        (fixture.output / "recording.json").write_text(json.dumps({"mode": "pull-request", "trace_set": "mid"}), encoding="utf-8")

        def run_with_units(units: list, artifact_name: str = "recording-additions-shard-2") -> tuple[int, dict[str, str]]:
            out_file = fixture.base / "github-output.txt"
            out_file.unlink(missing_ok=True)
            with (mock.patch.object(self.recording, "load_units", return_value=[]),
                  mock.patch.object(self.recording, "classify_units", return_value=units),
                  mock.patch("sys.stdout"), mock.patch("sys.stderr")):
                code = self.recording.main([
                    "check", "--output", str(fixture.output), "--root", str(fixture.root),
                    "--suites", str(fixture.root / "suites.json"),
                    "--artifact-name", artifact_name,
                    "--github-output", str(out_file),
                ])
            lines = out_file.read_text(encoding="utf-8").splitlines() if out_file.is_file() else []
            return code, dict(line.split("=", 1) for line in lines if "=" in line)

        # Entry times / replacements without read additions: exit 0, uploaded under recording-entry-times-*.
        clean_unit = self.recording.Unit(
            {"kind": "entry", "name": "tests/a.py", "exit_code": 0, "skipped": 0, "deselected": 0, "seconds": 1.5,
             "temporary": str(fixture.base / "tmp"), "cache": str(fixture.base / "cache")},
            self.recording.Reads(paths={"tests/a.py"}),
        )
        code, outputs = run_with_units([clean_unit])
        self.assertEqual(0, code)
        self.assertEqual("pull-request", outputs["mode"])
        self.assertNotIn("reported", outputs)
        self.assertEqual(str(fixture.output / "additions.json"), outputs["file"])
        self.assertEqual("recording-entry-times-shard-2", outputs["artifact-name"])

        # Unexpected --artifact-name prefix without recording-additions fails with exit 2.
        code, _ = run_with_units([clean_unit], artifact_name="other-name")
        self.assertEqual(2, code)

        # Read additions reported: exit 1, uploaded under recording-additions-*.
        added_unit = self.recording.Unit(
            {"kind": "entry", "name": "tests/b.py", "exit_code": 0, "skipped": 0, "deselected": 0, "seconds": 2.0,
             "temporary": str(fixture.base / "tmp"), "cache": str(fixture.base / "cache")},
            self.recording.Reads(paths={"tests/b.py", "lib/other.txt"}),
        )
        code, outputs = run_with_units([added_unit])
        self.assertEqual(1, code)
        self.assertNotIn("reported", outputs)
        self.assertEqual(str(fixture.output / "additions.json"), outputs["file"])
        self.assertEqual("recording-additions-shard-2", outputs["artifact-name"])

        # Neither read additions nor exit-0 entry times / replacements: exit 0, nothing uploaded.
        failed_unit = self.recording.Unit(
            {"kind": "entry", "name": "tests/a.py", "exit_code": 1, "skipped": 0, "deselected": 0, "seconds": 0.2,
             "temporary": str(fixture.base / "tmp"), "cache": str(fixture.base / "cache")},
            self.recording.Reads(paths={"tests/a.py"}),
        )
        code, outputs = run_with_units([failed_unit])
        self.assertEqual(0, code)
        self.assertNotIn("reported", outputs)
        self.assertEqual("", outputs["file"])
        self.assertEqual("", outputs["artifact-name"])

    def test_a_suite_without_a_stored_path_list_marks_every_recorded_entry_file_whatever_it_read(self) -> None:
        additions = self.additions({"tests/n1.py": {"tests/n1.py"}, "tests/n2.py": {"tests/n2.py"}, "tests/m.py": {"tests/m.py"},
                                    "tests/q.py": {"tests/q.py"}})
        document = json.loads(additions.read_text(encoding="utf-8"))
        self.assertEqual([("new-per-entry", True, True), ("new-pooled", True, False)],
                         [(item["suite"], item["create"], "entries" in item) for item in document["suites"]])
        passed = self.passed([("new-per-entry", "tests/n1.py"), ("new-per-entry", "tests/n2.py"), ("new-pooled", "tests/m.py"), ("clean", "tests/q.py")])
        self.assertEqual(0, self.keep(additions, passed))
        self.assertEqual([("clean", "tests/q.py")], self.kept(passed))
        self.assertEqual([("new-per-entry", "tests/n1.py"), ("new-per-entry", "tests/n2.py"), ("new-pooled", "tests/m.py")], self.marked(passed))

    def test_a_passed_list_that_windows_powershell_wrote_with_a_byte_order_mark_is_read(self) -> None:
        additions = self.additions({"tests/a.py": {"tests/a.py", "lib/other.txt"}, "tests/q.py": {"tests/q.py"}})
        passed = self.passed([("per-entry", "tests/a.py"), ("clean", "tests/q.py")], bom=True)
        self.assertEqual(0, self.keep(additions, passed))
        self.assertEqual([("clean", "tests/q.py")], self.kept(passed))

    def test_a_document_that_is_no_additions_document_fails_with_a_recording_error_and_leaves_the_list_as_it_was(self) -> None:
        passed = self.passed([("clean", "tests/q.py")])
        before = passed.read_bytes()
        for name, text in (("full", json.dumps({"kind": "full-recording", "suite_list": "suites.json", "entries": []})),
                           ("broken", "{"), ("no suites", json.dumps({"kind": "additions"})),
                           ("bad item", json.dumps({"kind": "additions", "suites": [{"suite": "clean"}]}))):
            with self.subTest(document=name):
                additions = self.directory / "other.json"
                additions.write_text(text, encoding="utf-8")
                self.assertEqual(2, self.keep(additions, passed))
                self.assertEqual(before, passed.read_bytes())
        with self.subTest(document="missing"):
            self.assertEqual(2, self.keep(self.directory / "missing.json", passed))
            self.assertEqual(before, passed.read_bytes())

    def test_a_passed_list_that_is_no_list_of_suites_and_entry_files_fails_with_a_recording_error(self) -> None:
        additions = self.additions({"tests/a.py": {"tests/a.py", "lib/other.txt"}})
        for text in ("{", json.dumps({"suite": "clean"}), json.dumps([{"suite": "clean"}])):
            with self.subTest(passed=text):
                passed = self.directory / "passed.json"
                passed.write_text(text, encoding="utf-8")
                self.assertEqual(2, self.keep(additions, passed))
                self.assertEqual(text, passed.read_text(encoding="utf-8"))
        self.assertEqual(2, self.keep(additions, self.directory / "absent.json"))


class EntryTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = RecordingFixture(
            self.addCleanup,
            {"tests/slow.py": "import time\ntime.sleep(30)\n",
             "tests/fast.py": "print('Ran 1 test in 0.001s\\n\\nOK')\n"},
            [suite("unit", ["tests/slow.py", "tests/fast.py"])],
        )
        if sys.platform == "win32":
            for sub in ("units", "traces", "logs", "lookups", "setups"):
                (self.fixture.output / sub).mkdir(parents=True, exist_ok=True)
            (self.fixture.output / "environment.json").write_text(json.dumps(dict(os.environ)), encoding="utf-8")
            settings = {"mode": "pull-request", "trace_set": "etw", "events": "events.tsv"}
            (self.fixture.output / "recording.json").write_text(json.dumps(settings), encoding="utf-8")
        else:
            started = self.fixture.start()
            self.assertEqual(0, started.returncode, started.stderr)

    def run_exec(self, *args: str) -> subprocess.CompletedProcess:
        path = os.environ.get("PATH", "")
        if self.fixture.stand_in is not None:
            path = str(self.fixture.stand_in / "bin") + os.pathsep + path
        return subprocess.run(
            self.fixture.command("exec", "--output", str(self.fixture.output), "--root", str(self.fixture.root),
                                 "--suites", str(self.fixture.root / "suites.json"), *args),
            cwd=self.fixture.root, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=self.fixture.environment(path), check=False, timeout=15,
        )

    def test_an_entry_file_that_runs_past_its_timeout_fails_and_is_named(self) -> None:
        ran = self.run_exec("--entry", "tests/slow.py", "--suite", "unit", "--timeout", "0.5", "--", sys.executable, "tests/slow.py")
        self.assertEqual(124, ran.returncode, ran.stdout + ran.stderr)
        combined = ran.stdout + ran.stderr
        self.assertIn("tests/slow.py", combined)
        self.assertIn("timed out", combined.lower())
        records = [json.loads(path.read_text(encoding="utf-8")) for path in (self.fixture.output / "units").glob("*.json")]
        self.assertEqual(1, len(records))
        self.assertEqual(124, records[0]["exit_code"])
        self.assertTrue(records[0].get("timed_out"))
        self.assertGreaterEqual(records[0]["seconds"], 0.4)

    def test_an_entry_file_within_its_timeout_passes_and_records_its_duration(self) -> None:
        ran = self.run_exec("--entry", "tests/fast.py", "--suite", "unit", "--timeout", "30", "--", sys.executable, "tests/fast.py")
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        records = [json.loads(path.read_text(encoding="utf-8")) for path in (self.fixture.output / "units").glob("*.json")]
        self.assertEqual(1, len(records))
        self.assertEqual(0, records[0]["exit_code"])
        self.assertFalse(records[0].get("timed_out", False))
        self.assertIsInstance(records[0]["seconds"], (int, float))

    def test_recorded_seconds_include_exec_setup_post_processing_and_work_cleanup(self) -> None:
        import argparse
        import time

        recording = load_recording()
        real_remove = recording.remove_work

        def slow_remove(work: Path) -> None:
            time.sleep(0.15)
            real_remove(work)

        options = argparse.Namespace(
            output=self.fixture.output, setup=None, entry="tests/fast.py", suite="unit",
            suites=self.fixture.root / "suites.json", root=self.fixture.root, timeout=30.0,
            arguments=[sys.executable, "tests/fast.py"], directory=self.fixture.root,
        )
        with mock.patch.object(recording, "remove_work", side_effect=slow_remove), mock.patch("sys.stdout"):
            code = recording.run_exec(options)
        self.assertEqual(0, code)
        records = [json.loads(path.read_text(encoding="utf-8")) for path in (self.fixture.output / "units").glob("*.json")]
        self.assertEqual(1, len(records))
        self.assertGreaterEqual(records[0]["seconds"], 0.14)

    def test_process_elapsed_seconds_measures_from_process_start(self) -> None:
        recording = load_recording()
        platform = recording.platform_recording(etw=sys.platform == "win32")
        elapsed = platform.process_elapsed_seconds()
        self.assertIsNotNone(elapsed)
        assert elapsed is not None
        self.assertGreaterEqual(elapsed, 0.0)
        # Invoked as a subprocess, main(include_process_startup=True) adds startup elapsed time to run_exec.
        options_args = [
            "exec", "--output", str(self.fixture.output), "--entry", "tests/fast.py",
            "--suites", str(self.fixture.root / "suites.json"), "--root", str(self.fixture.root),
            "--suite", "unit", "--timeout", "30", "--", sys.executable, str(self.fixture.root / "tests/fast.py"),
        ]
        with mock.patch.object(platform, "process_elapsed_seconds", return_value=0.25), mock.patch("sys.stdout"):
            code = recording.main(options_args, include_process_startup=True)
        self.assertEqual(0, code)
        records = [json.loads(path.read_text(encoding="utf-8")) for path in (self.fixture.output / "units").glob("*.json")]
        self.assertEqual(1, len(records))
        self.assertGreaterEqual(records[0]["seconds"], 0.25)

    def test_a_non_positive_timeout_is_rejected(self) -> None:
        for bad in ("0", "-1"):
            with self.subTest(timeout=bad):
                ran = self.run_exec("--entry", "tests/fast.py", "--timeout", bad, "--", sys.executable, "tests/fast.py")
                self.assertEqual(2, ran.returncode)


class WholeTreeCheckTests(unittest.TestCase):
    """Whole-tree ``**`` reads (content and membership) require a recorded reason per unit and kind."""

    def write_recording(self, fixture: RecordingFixture, entry: str, suite_name: str, trace_lines: list[str]) -> None:
        output = fixture.output
        (output / "units").mkdir(parents=True, exist_ok=True)
        (output / "traces").mkdir(parents=True, exist_ok=True)
        (output / "recording.json").write_text(
            json.dumps({"mode": "pull-request", "trace_set": "mid", "environment": dict(os.environ)}), encoding="utf-8",
        )
        unit_id = f"entry-{suite_name}-{entry.replace('/', '_')}"
        (output / "traces" / f"{unit_id}.log").write_text("\n".join(trace_lines) + "\n", encoding="utf-8")
        (output / "units" / f"{unit_id}.json").write_text(json.dumps({
            "kind": "entry", "name": entry, "suite": suite_name, "unit": unit_id,
            "command": ["python3", entry],
            "trace": f"{unit_id}.log", "temporary": str(fixture.base / "tmp"),
            "cache": str(fixture.base / "cache"), "cwd": str(fixture.root),
            "exit_code": 0, "skipped": 0, "deselected": 0, "seconds": 1.0,
        }), encoding="utf-8")

    def git_trace(self, root: Path, argv: list[str], state_file: str) -> list[str]:
        args = ", ".join(json.dumps(arg) for arg in argv)
        git_path = str(root / ".git" / state_file)
        return [
            f'100 execve("/usr/bin/git", [{args}], 0x0 /* 0 vars */) = 0',
            f'100 openat(AT_FDCWD, "{git_path}", O_RDONLY) = 3',
        ]

    def test_unreasoned_content_whole_tree_for_entry_file_fails_with_details_and_ways_out(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": "", "tests/b.py": "", "lib/x.py": ""}, [
            suite("per", ["tests/a.py", "tests/b.py"], entry_selection=True, paths=["tests/a.py", "tests/b.py"],
                  entry_paths={"tests/a.py": ["tests/a.py"], "tests/b.py": ["tests/b.py"]},
                  entry_durations={"tests/a.py": 12.5, "tests/b.py": 3.0}),
        ])
        self.write_recording(fixture, "tests/a.py", "per", self.git_trace(fixture.root, ["git", "status"], "HEAD"))
        ran = fixture.check()
        self.assertEqual(1, ran.returncode, ran.stderr)
        summary = fixture.summary.read_text(encoding="utf-8")
        self.assertIn("`per`: `tests/a.py`", summary)
        self.assertIn("| content |", summary)
        self.assertIn("`git status`", summary)
        self.assertIn("12.50 s", summary)
        self.assertIn("change the test so its inputs are explicit", summary)
        self.assertIn("entry_whole_tree_reasons", summary)

    def test_unreasoned_membership_whole_tree_for_entry_file_fails_with_details_and_ways_out(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": "", "lib/x.py": ""}, [
            suite("per", ["tests/a.py"], entry_selection=True, paths=["tests/a.py"],
                  entry_paths={"tests/a.py": ["tests/a.py"]}, entry_durations={"tests/a.py": 8.25}),
        ])
        self.write_recording(fixture, "tests/a.py", "per", self.git_trace(fixture.root, ["git", "ls-files", "-z"], "index"))
        ran = fixture.check()
        self.assertEqual(1, ran.returncode, ran.stderr)
        summary = fixture.summary.read_text(encoding="utf-8")
        self.assertIn("`per`: `tests/a.py`", summary)
        self.assertIn("| membership |", summary)
        self.assertIn("`git ls-files -z`", summary)
        self.assertIn("8.25 s", summary)
        self.assertIn("change the test so its inputs are explicit", summary)
        self.assertIn("entry_whole_tree_reasons", summary)

    def test_unreasoned_whole_tree_for_whole_suite_fails_naming_the_suite(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": "", "tests/b.py": ""}, [
            suite("whole", ["tests/a.py", "tests/b.py"], paths=["tests/a.py", "tests/b.py"],
                  entry_durations={"tests/a.py": 2.0, "tests/b.py": 3.5}),
        ])
        self.write_recording(fixture, "tests/a.py", "whole", self.git_trace(fixture.root, ["git", "status"], "HEAD"))
        ran = fixture.check()
        self.assertEqual(1, ran.returncode, ran.stderr)
        summary = fixture.summary.read_text(encoding="utf-8")
        self.assertIn("| `whole` | content | `git status` | 5.50 s |", summary)
        self.assertIn("whole_tree_reasons", summary)

    def test_tree_pattern_subdirectory_is_checked_as_an_ordinary_read(self) -> None:
        fixture = RecordingFixture(self.addCleanup, {"tests/a.py": "", "lib/x.py": ""}, [
            suite("per", ["tests/a.py"], entry_selection=True, paths=["tests/a.py"],
                  entry_paths={"tests/a.py": ["tests/a.py"]},
                  directory_memberships=["lib/**"], entry_directory_memberships={"tests/a.py": ["lib/**"]},
                  existence_reads=[{"path": "lib", "kind": "any"}],
                  entry_existence_reads={"tests/a.py": [{"path": "lib", "kind": "any"}]}),
        ])
        self.write_recording(fixture, "tests/a.py", "per", self.git_trace(fixture.root, ["git", "ls-files", "--", "lib"], "index"))
        ran = fixture.check()
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)

    def test_recorded_reason_accepts_only_its_own_unit_and_kind(self) -> None:
        # Matching reason + stored ** passes.
        ok = RecordingFixture(self.addCleanup, {"tests/a.py": "", "tests/b.py": ""}, [
            suite("per", ["tests/a.py", "tests/b.py"], entry_selection=True, paths=["**", "tests/a.py", "tests/b.py"],
                  entry_paths={"tests/a.py": ["**", "tests/a.py"], "tests/b.py": ["tests/b.py"]},
                  entry_whole_tree_reasons={"tests/a.py": {"content": "Audits every tracked file"}}),
        ])
        self.write_recording(ok, "tests/a.py", "per", self.git_trace(ok.root, ["git", "status"], "HEAD"))
        self.assertEqual(0, ok.check().returncode)
        # Reason for content does not accept a new membership **.
        wrong_kind = RecordingFixture(self.addCleanup, {"tests/a.py": ""}, [
            suite("per", ["tests/a.py"], entry_selection=True, paths=["tests/a.py"],
                  entry_paths={"tests/a.py": ["tests/a.py"]},
                  entry_whole_tree_reasons={"tests/a.py": {"content": "Only content"}}),
        ])
        self.write_recording(wrong_kind, "tests/a.py", "per", self.git_trace(wrong_kind.root, ["git", "ls-files", "-z"], "index"))
        self.assertEqual(1, wrong_kind.check().returncode)
        self.assertIn("| membership |", wrong_kind.summary.read_text(encoding="utf-8"))
        # Reason for tests/a.py does not accept a new ** on tests/b.py.
        wrong_unit = RecordingFixture(self.addCleanup, {"tests/a.py": "", "tests/b.py": ""}, [
            suite("per", ["tests/a.py", "tests/b.py"], entry_selection=True, paths=["tests/a.py", "tests/b.py"],
                  entry_paths={"tests/a.py": ["tests/a.py"], "tests/b.py": ["tests/b.py"]},
                  entry_whole_tree_reasons={"tests/a.py": {"content": "Only test_a"}}),
        ])
        self.write_recording(wrong_unit, "tests/b.py", "per", self.git_trace(wrong_unit.root, ["git", "status"], "HEAD"))
        self.assertEqual(1, wrong_unit.check().returncode)
        self.assertIn("`per`: `tests/b.py`", wrong_unit.summary.read_text(encoding="utf-8"))
        # Already-stored ** without a reason still passes check (so pushes to the default branch keep working).
        already_stored = RecordingFixture(self.addCleanup, {"tests/a.py": ""}, [
            suite("per", ["tests/a.py"], entry_selection=True, paths=["**", "tests/a.py"],
                  entry_paths={"tests/a.py": ["**", "tests/a.py"]}),
        ])
        self.write_recording(already_stored, "tests/a.py", "per", self.git_trace(already_stored.root, ["git", "status"], "HEAD"))
        self.assertEqual(0, already_stored.check().returncode)


CACHING_ENTRY = """\
    import json, os, sys
    from pathlib import Path

    cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    cache_file = cache_dir / "tool" / "probe.cache"
    events = [{"kind": "read", "path": str(Path(sys.argv[0]).resolve())}]
    if cache_file.is_file():
        print("WARM", Path("lib/warm.txt").read_text(encoding="utf-8").strip())
        events.append({"kind": "read", "path": str(Path("lib/warm.txt").resolve())})
    else:
        print("COLD", Path("lib/cold.txt").read_text(encoding="utf-8").strip(), os.path.exists("cold_probe.txt"))
        events.append({"kind": "read", "path": str(Path("lib/cold.txt").resolve())})
        events.append({"kind": "absent", "path": str(Path("cold_probe.txt").resolve())})
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text("cached\\n", encoding="utf-8")
        events.append({"kind": "write", "path": str(cache_file.resolve())})
    if os.environ.get("EVENT_LOG"):
        Path(os.environ["EVENT_LOG"]).write_text(json.dumps(events), encoding="utf-8")
    """

EVENT_RECORDER = """\
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
sep = args.index("--")
opts, cmd = args[:sep], args[sep + 1:]
trace = Path(opts[opts.index("-o") + 1])
event_log = trace.with_suffix(".events.json")
env = {**os.environ, "EVENT_LOG": str(event_log)}
code = subprocess.run(cmd, env=env, check=False).returncode
lines = []
if event_log.is_file():
    cwd = os.getcwd()
    for idx, ev in enumerate(json.loads(event_log.read_text(encoding="utf-8")), start=3):
        p = ev["path"]
        if ev["kind"] == "read":
            lines.append(f'100 openat(AT_FDCWD<{cwd}>, "{p}", O_RDONLY) = {idx}<{p}>\\n')
        elif ev["kind"] == "absent":
            lines.append(f'100 newfstatat(AT_FDCWD<{cwd}>, "{p}", 0x0, 0) = -1 ENOENT (No such file or directory)\\n')
        elif ev["kind"] == "write":
            lines.append(f'100 openat(AT_FDCWD<{cwd}>, "{p}", O_WRONLY|O_CREAT|O_TRUNC, 0666) = {idx}<{p}>\\n')
trace.write_text("".join(lines), encoding="utf-8")
sys.exit(code)
"""

CONCURRENT_CACHE_ENTRY = """\
    import os, sys, time
    from pathlib import Path

    barrier = Path(os.environ["BARRIER_DIR"])
    name = sys.argv[1]
    (barrier / name).write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 5.0
    while len(list(barrier.iterdir())) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    print("XDG_CACHE_HOME=" + os.environ.get("XDG_CACHE_HOME", ""))
    """


@requires_linux
class UserCacheIsolationTests(unittest.TestCase):
    def test_two_units_starting_a_caching_program_record_the_same_reads_in_either_order(self) -> None:
        files = {"tests/a.py": CACHING_ENTRY, "tests/b.py": CACHING_ENTRY, "lib/cold.txt": "cold\n", "lib/warm.txt": "warm\n"}
        for order in (("tests/a.py", "tests/b.py"), ("tests/b.py", "tests/a.py")):
            with self.subTest(order=order):
                fixture = RecordingFixture(
                    self.addCleanup,
                    files,
                    [suite("per", ["tests/a.py", "tests/b.py"], entry_selection=True, paths=[],
                           entry_paths={"tests/a.py": ["tests/a.py"], "tests/b.py": ["tests/b.py"]})],
                )
                assert fixture.stand_in is not None
                recorder_script = fixture.stand_in / "event_recorder.py"
                recorder_script.write_text(EVENT_RECORDER, encoding="utf-8")
                strace_bin = fixture.stand_in / "bin" / "strace"
                strace_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{recorder_script}" "$@"\n', encoding="utf-8")
                strace_bin.chmod(0o755)
                home = fixture.base / "home"
                home.mkdir()
                with mock.patch.dict(os.environ, {"HOME": str(home), "XDG_CACHE_HOME": ""}):
                    self.assertEqual(0, fixture.start(full=True).returncode)
                    for entry in order:
                        ran = fixture.exec_entry(entry)
                        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
                        self.assertIn("COLD cold False", ran.stdout)
                    checked = fixture.check()
                self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
                self.assertNotIn("Departure:", checked.stdout)
                reads_a = fixture.reads_of("tests/a.py")
                reads_b = fixture.reads_of("tests/b.py")
                self.assertIn("lib/cold.txt", reads_a["paths"])
                self.assertIn("lib/cold.txt", reads_b["paths"])
                self.assertNotIn("lib/warm.txt", reads_a["paths"])
                self.assertNotIn("lib/warm.txt", reads_b["paths"])
                self.assertIn({"path": "cold_probe.txt", "kind": "any"}, reads_a["existence_reads"])
                self.assertIn({"path": "cold_probe.txt", "kind": "any"}, reads_b["existence_reads"])
                self.assertEqual(
                    [p for p in reads_a["paths"] if p != "tests/a.py"],
                    [p for p in reads_b["paths"] if p != "tests/b.py"],
                )
                self.assertEqual(reads_a["existence_reads"], reads_b["existence_reads"])
                units = [json.loads(path.read_text(encoding="utf-8")) for path in sorted((fixture.output / "units").glob("*.json"))]
                self.assertEqual(2, len(units))
                for unit in units:
                    self.assertIn("user_cache", unit)
                    self.assertFalse(Path(unit["user_cache"]).exists(), "per-user cache is removed with the work folder")
                self.assertEqual([], list((fixture.output / "work").iterdir()))

    def test_concurrent_units_see_different_per_user_cache_directories_under_their_work_folders(self) -> None:
        fixture = RecordingFixture(
            self.addCleanup,
            {"tests/a.py": CONCURRENT_CACHE_ENTRY, "tests/b.py": CONCURRENT_CACHE_ENTRY},
            [suite("per", ["tests/a.py", "tests/b.py"], entry_selection=True, paths=[],
                   entry_paths={"tests/a.py": ["tests/a.py"], "tests/b.py": ["tests/b.py"]})],
        )
        barrier = fixture.base / "barrier"
        barrier.mkdir()
        home = fixture.base / "home"
        home.mkdir()
        env = fixture.environment(str(fixture.stand_in / "bin") + os.pathsep + os.environ.get("PATH", "")) | {
            "HOME": str(home),
            "BARRIER_DIR": str(barrier),
        }
        env.pop("XDG_CACHE_HOME", None)
        started = subprocess.run(fixture.command("start", "--output", str(fixture.output)), cwd=fixture.root, capture_output=True, text=True, env=env)
        self.assertEqual(0, started.returncode, started.stderr)
        proc_a = subprocess.Popen(
            fixture.command("exec", "--output", str(fixture.output), "--entry", "tests/a.py", "--suites", "suites.json", "--", "python3", "tests/a.py", "a"),
            cwd=fixture.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        proc_b = subprocess.Popen(
            fixture.command("exec", "--output", str(fixture.output), "--entry", "tests/b.py", "--suites", "suites.json", "--", "python3", "tests/b.py", "b"),
            cwd=fixture.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        out_a, err_a = proc_a.communicate(timeout=15)
        out_b, err_b = proc_b.communicate(timeout=15)
        self.assertEqual(0, proc_a.returncode, out_a + err_a)
        self.assertEqual(0, proc_b.returncode, out_b + err_b)
        cache_a = next(line.removeprefix("XDG_CACHE_HOME=") for line in out_a.splitlines() if line.startswith("XDG_CACHE_HOME="))
        cache_b = next(line.removeprefix("XDG_CACHE_HOME=") for line in out_b.splitlines() if line.startswith("XDG_CACHE_HOME="))
        self.assertTrue(cache_a and cache_b)
        self.assertNotEqual(cache_a, cache_b)
        units = {unit["name"]: unit for unit in (json.loads(p.read_text(encoding="utf-8")) for p in (fixture.output / "units").glob("*.json"))}
        for entry, seen in (("tests/a.py", cache_a), ("tests/b.py", cache_b)):
            work_dir = fixture.output / "work" / units[entry]["unit"]
            self.assertEqual(str(Path(seen).parent), str(work_dir))
            self.assertEqual(seen, units[entry]["user_cache"])
            self.assertFalse(Path(seen).exists())
        self.assertEqual([], list((fixture.output / "work").iterdir()))

    def test_a_write_into_a_unit_s_own_per_user_cache_is_no_departure_while_a_write_to_home_cache_is(self) -> None:
        fixture = RecordingFixture(
            self.addCleanup,
            {"tests/write.py": "print('ran')\n"},
            [suite("a", ["tests/write.py"], paths=["tests/write.py"])],
        )
        home_cache = fixture.base / "home" / ".cache"
        home_cache.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(fixture.base / "home"), "XDG_CACHE_HOME": ""}):
            self.assertEqual(0, fixture.start().returncode)
            self.assertEqual(0, fixture.exec_entry("tests/write.py").returncode)
        [unit_file] = list((fixture.output / "units").glob("*.json"))
        unit = json.loads(unit_file.read_text(encoding="utf-8"))
        self.assertIn("user_cache", unit)
        own_cache = unit["user_cache"]
        (fixture.output / "traces" / unit["trace"]).write_text(
            f'100 openat(AT_FDCWD<{fixture.root}>, "{own_cache}/ok.bin", O_WRONLY|O_CREAT|O_TRUNC, 0666) = 3<{own_cache}/ok.bin>\n'
            f'100 openat(AT_FDCWD<{fixture.root}>, "{home_cache}/leaked.bin", O_WRONLY|O_CREAT|O_TRUNC, 0666) = 4<{home_cache}/leaked.bin>\n',
            encoding="utf-8",
        )
        checked = fixture.check()
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertNotIn(f"{own_cache}/ok.bin", checked.stdout)
        self.assertIn(f"{home_cache}/leaked.bin", checked.stdout)
        summary = fixture.summary.read_text(encoding="utf-8")
        self.assertNotIn(f"{own_cache}/ok.bin", summary)
        self.assertIn(f"`{home_cache}/leaked.bin`", summary)


if __name__ == "__main__":
    unittest.main()
