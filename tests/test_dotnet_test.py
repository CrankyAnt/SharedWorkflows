"""The script of the part dotnet-test, started as a process with a stand-in for the ``dotnet`` command: it builds the
configured project and then runs its tests, the exit codes of the two commands decide its own, and a run that executed
no test fails; a console test program runs with ``dotnet run`` in place of the tests, and its exit code is the result.
Every command starts in the repository root with an SDK that matches the ``sdk-version``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests import dotnet_support, temporary_support

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PART_FOLDER = REPOSITORY_ROOT / "actions" / "dotnet-test"
SCRIPT = PART_FOLDER / "dotnet_test.py"
PROJECT = "tests/Shop.Tests/Shop.Tests.csproj"
OLDER, NEWER = "10.0.101", "11.0.100"

# The stand-in appends its working directory, its SDK and its arguments to the log and ends with the exit code that the
# environment names for its first argument: STAND_IN_BUILD for ``dotnet build``, STAND_IN_TEST for ``dotnet test``,
# STAND_IN_RUN for ``dotnet run``.
# ``dotnet test`` writes one TRX report per number in STAND_IN_EXECUTED, the executed tests of one test assembly, into
# the directory after ``--results-directory``; STAND_IN_REPORT replaces the text of each report.
COMMANDS = """\
shown = ["<results>" if index and arguments[index - 1] == "--results-directory" else item for index, item in enumerate(arguments)]
shown = [repr(item) if " " in item else item for item in shown]
with open(os.environ["STAND_IN_LOG"], "a", encoding="utf-8") as log:
    log.write(os.getcwd() + "|" + selected + "|" + " ".join(shown) + "|" + os.environ.get("DOTNET_NOLOGO", "") + os.environ.get("DOTNET_CLI_TELEMETRY_OPTOUT", "") + "\\n")
print("stand-in output of dotnet " + arguments[0])
if arguments[0] == "test" and "--results-directory" in arguments:
    results = arguments[arguments.index("--results-directory") + 1]
    for number, executed in enumerate(os.environ.get("STAND_IN_EXECUTED", "1").split()):
        report = ('<?xml version="1.0" encoding="utf-8"?><TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
                  '<ResultSummary outcome="Completed"><Counters total="%s" executed="%s" passed="%s" failed="0" /></ResultSummary></TestRun>' % (executed, executed, executed))
        os.makedirs(os.path.join(results, "nested"), exist_ok=True)
        with open(os.path.join(results, "nested", "report-%d.trx" % number), "w", encoding="utf-8") as stream:
            stream.write(os.environ.get("STAND_IN_REPORT", report))
    if "STAND_IN_CORRUPT" in os.environ:
        os.makedirs(os.path.join(results, "nested"), exist_ok=True)
        with open(os.path.join(results, "nested", "corrupt.trx"), "w", encoding="utf-8") as stream:
            stream.write(os.environ["STAND_IN_CORRUPT"])
sys.exit(int(os.environ.get("STAND_IN_" + arguments[0].upper(), "0")))
"""
BUILD = f"{OLDER}|build {PROJECT}|11"
TEST = f"{OLDER}|test {PROJECT} --no-build --logger trx --results-directory <results>|11"
RUN = f"{OLDER}|run --project {PROJECT} --no-build|11"


class DotnetTestFixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = temporary_support.Directory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.repository = self.directory / "consumer"
        (self.repository / PROJECT).parent.mkdir(parents=True)
        (self.repository / PROJECT).write_text("<Project />\n", encoding="utf-8")
        self.tools = self.directory / "tools"
        dotnet_support.install_stand_in(self.tools, COMMANDS)
        self.temporary = self.directory / "runner-temp"
        self.temporary.mkdir()
        self.log = self.directory / "dotnet.log"

    def run_script(self, *arguments: str, path: str | None = None, executed: str | None = None, report: str | None = None,
                   corrupt: str | None = None, sdk_version: str = "10.0.x", installed: tuple[str, ...] = (OLDER, NEWER),
                   **exit_codes: int) -> subprocess.CompletedProcess[str]:
        environment = {**os.environ, "PATH": str(self.tools) + os.pathsep + os.environ["PATH"] if path is None else path, "STAND_IN_LOG": str(self.log),
                       "RUNNER_TEMP": str(self.temporary), "STAND_IN_SDKS": " ".join(installed)}
        for name in ("DOTNET_NOLOGO", "DOTNET_CLI_TELEMETRY_OPTOUT", "STAND_IN_EXECUTED", "STAND_IN_REPORT", "STAND_IN_CORRUPT"):
            environment.pop(name, None)
        if executed is not None:
            environment["STAND_IN_EXECUTED"] = executed
        if report is not None:
            environment["STAND_IN_REPORT"] = report
        if corrupt is not None:
            environment["STAND_IN_CORRUPT"] = corrupt
        environment.update({f"STAND_IN_{name.upper()}": str(code) for name, code in exit_codes.items()})
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.repository), "--sdk-version", sdk_version, *arguments], capture_output=True, text=True,
                              encoding="utf-8", env=environment, check=False)

    def commands(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []


class DotnetTestTests(DotnetTestFixture):
    def test_it_builds_the_project_and_then_runs_its_tests_from_the_repository_root(self) -> None:
        completed = self.run_script("--project", PROJECT)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertEqual([f"{self.repository}|{BUILD}", f"{self.repository}|{TEST}"], self.commands(), "each command runs without the logo and without telemetry")
        self.assertIn(f" build {PROJECT}\n", completed.stdout)
        self.assertIn(f" test {PROJECT} --no-build --logger trx --results-directory ", completed.stdout)
        self.assertIn("stand-in output of dotnet test", completed.stdout, "the output of the commands reaches the job's log")
        self.assertIn("1 test ran", completed.stdout)

    def test_the_configuration_reaches_the_build_and_the_execution_as_one_literal_argument(self) -> None:
        for mode, execution in (((), TEST), (("--console-runner",), RUN)):
            for configuration, expected in (("Fault Tests", "Fault%20Tests"), ("Release;Injected=yes", "Release%3BInjected%3Dyes")):
                with self.subTest(mode=mode, configuration=configuration):
                    self.log.unlink(missing_ok=True)
                    completed = self.run_script("--project", PROJECT, "--configuration", configuration, *mode)
                    self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
                    self.assertEqual([f"{self.repository}|{command.removesuffix('|11')} --property:Configuration={expected}|11" for command in (BUILD, execution)],
                                     self.commands())

    def test_it_passes_one_literal_argument_per_property_to_build_and_execution(self) -> None:
        properties = json.dumps({"Variant": "Fault Tests", "Label": 'left;Other=red,--verbosity quiet %3B $(Configuration) "quoted"', "Empty": ""})
        expected = ("--property:Variant=Fault%20Tests "
                    "--property:Label=left%3BOther%3Dred%2C--verbosity%20quiet%20%253B%20%24%28Configuration%29%20%22quoted%22 "
                    "--property:Empty=")
        for mode, execution in (((), TEST), (("--console-runner",), RUN)):
            with self.subTest(mode=mode):
                self.log.unlink(missing_ok=True)
                completed = self.run_script("--project", PROJECT, "--msbuild-properties", properties, *mode)
                self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
                self.assertEqual([f"{self.repository}|{command.removesuffix('|11')} {expected}|11" for command in (BUILD, execution)], self.commands())

    def test_it_rejects_invalid_step_inputs_before_starting_dotnet(self) -> None:
        for properties, configuration in (("not JSON", ""), ('{"Variant;Other": "value"}', ""), ('{"Variant": true}', ""),
                                          ('{"Variant": "one", "variant": "two"}', ""), ('{"cOnFiGuRaTiOn": "FaultTests"}', "Release")):
            with self.subTest(properties=properties):
                completed = self.run_script("--project", PROJECT, "--msbuild-properties", properties, "--configuration", configuration)
                self.assertEqual(2, completed.returncode, completed.stdout + completed.stderr)
                self.assertIn("::error title=dotnet-test::", completed.stderr)
                self.assertEqual([], self.commands())

    def test_the_test_reports_go_to_the_runner_s_temporary_directory_and_are_removed_afterwards(self) -> None:
        completed = self.run_script("--project", PROJECT)
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn(f"--results-directory {self.temporary}", completed.stdout)
        self.assertEqual([], list(self.temporary.iterdir()))
        self.assertEqual([], [path for path in self.repository.rglob("*") if path.suffix == ".trx"], "the checkout holds no report")

    def test_a_failing_test_fails_the_script(self) -> None:
        completed = self.run_script("--project", PROJECT, test=1)
        self.assertEqual(1, completed.returncode)
        self.assertEqual(2, len(self.commands()))
        self.assertIn(f"::error title=dotnet-test::the tests of {PROJECT} failed", completed.stderr)

    def test_a_failed_build_fails_the_script_and_runs_no_test(self) -> None:
        completed = self.run_script("--project", PROJECT, build=1)
        self.assertEqual(1, completed.returncode)
        self.assertEqual([f"{self.repository}|{BUILD}"], self.commands())
        self.assertIn(f"::error title=dotnet-test::the build of {PROJECT} failed", completed.stderr)

    def test_a_project_that_does_not_exist_fails_before_any_command_runs(self) -> None:
        for project in ("tests/Missing.Tests/Missing.Tests.csproj", "tests/Shop.Tests"):
            with self.subTest(project=project):
                completed = self.run_script("--project", project)
                self.assertEqual(2, completed.returncode)
                self.assertEqual([], self.commands())
                self.assertIn(f"::error title=dotnet-test::the project {project} is no file of the repository", completed.stderr)

    def test_a_project_outside_the_repository_fails_before_any_command_runs(self) -> None:
        (self.directory / "Outside.csproj").write_text("<Project />\n", encoding="utf-8")
        completed = self.run_script("--project", "../Outside.csproj")
        self.assertEqual(2, completed.returncode)
        self.assertEqual([], self.commands())

    def test_a_job_without_dotnet_fails_with_a_message_that_says_so(self) -> None:
        completed = self.run_script("--project", PROJECT, path=str(self.directory / "empty"))
        self.assertEqual(2, completed.returncode)
        self.assertIn("::error title=dotnet-test::dotnet is not on PATH", completed.stderr)


class NoTestRanTests(DotnetTestFixture):
    """A passed ``dotnet test`` that executed no test fails: a project without tests, or one that is no test project."""

    def assert_no_test_ran(self, completed: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(1, completed.returncode, completed.stdout + completed.stderr)
        self.assertEqual([f"{self.repository}|{BUILD}", f"{self.repository}|{TEST}"], self.commands(), "the tests were started, and no dotnet run")
        self.assertIn(f"::error title=dotnet-test::no test ran in {PROJECT}", completed.stderr)
        self.assertIn("is a test project", completed.stderr)

    def test_a_run_that_writes_no_report_fails(self) -> None:
        self.assert_no_test_ran(self.run_script("--project", PROJECT, executed=""))

    def test_a_run_whose_reports_count_no_executed_test_fails(self) -> None:
        for executed in ("0", "0 0"):
            with self.subTest(executed=executed):
                self.log.unlink(missing_ok=True)
                self.assert_no_test_ran(self.run_script("--project", PROJECT, executed=executed))

    def test_the_executed_tests_of_every_report_count(self) -> None:
        completed = self.run_script("--project", PROJECT, executed="0 3 2")
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertIn("5 tests ran", completed.stdout)

    def test_a_report_without_counters_counts_no_test(self) -> None:
        self.assert_no_test_ran(self.run_script("--project", PROJECT, report="<TestRun><ResultSummary /></TestRun>"))

    def test_a_corrupt_report_fails_even_when_another_report_is_readable(self) -> None:
        for bad in ("no XML", '<TestRun><ResultSummary><Counters executed="many" /></ResultSummary></TestRun>'):
            with self.subTest(bad=bad):
                self.log.unlink(missing_ok=True)
                completed = self.run_script("--project", PROJECT, executed="3", corrupt=bad)
                self.assertEqual(1, completed.returncode, completed.stdout + completed.stderr)
                self.assertIn("::error title=dotnet-test::", completed.stderr)
                self.assertIn("corrupt.trx", completed.stderr)

    def test_a_sole_corrupt_report_fails_and_names_the_report(self) -> None:
        for bad in ("no XML", '<TestRun><ResultSummary><Counters executed="many" /></ResultSummary></TestRun>'):
            with self.subTest(bad=bad):
                self.log.unlink(missing_ok=True)
                completed = self.run_script("--project", PROJECT, report=bad)
                self.assertEqual(1, completed.returncode, completed.stdout + completed.stderr)
                self.assertIn("::error title=dotnet-test::", completed.stderr)
                self.assertIn("report-0.trx", completed.stderr)

    def test_failing_tests_are_reported_as_failing_and_not_as_no_test(self) -> None:
        completed = self.run_script("--project", PROJECT, executed="", test=1)
        self.assertEqual(1, completed.returncode)
        self.assertIn(f"the tests of {PROJECT} failed", completed.stderr)
        self.assertNotIn("no test ran", completed.stderr)


class ConsoleRunnerTests(DotnetTestFixture):
    """A console test program: the script builds it and runs it with ``dotnet run``, and its exit code is the result."""

    def test_it_builds_the_project_and_then_runs_the_program_from_the_repository_root_and_runs_no_dotnet_test(self) -> None:
        completed = self.run_script("--project", PROJECT, "--console-runner")
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertEqual([f"{self.repository}|{BUILD}", f"{self.repository}|{RUN}"], self.commands(), "each command runs without the logo and without telemetry")
        self.assertIn(f" build {PROJECT}\n", completed.stdout)
        self.assertIn(f" run --project {PROJECT} --no-build", completed.stdout)
        self.assertIn("stand-in output of dotnet run", completed.stdout, "the output of the program reaches the job's log")

    def test_a_program_that_ends_with_zero_passes_although_no_report_exists(self) -> None:
        completed = self.run_script("--project", PROJECT, "--console-runner", executed="")
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertEqual([], list(self.temporary.iterdir()), "the script asked for no results directory")
        self.assertNotIn("no test ran", completed.stdout + completed.stderr)
        self.assertNotIn("::error", completed.stderr)

    def test_a_program_that_ends_with_another_exit_code_fails_the_script_with_exit_code_1(self) -> None:
        for code in (1, 3):
            with self.subTest(code=code):
                self.log.unlink(missing_ok=True)
                completed = self.run_script("--project", PROJECT, "--console-runner", run=code)
                self.assertEqual(1, completed.returncode, completed.stdout + completed.stderr)
                self.assertEqual([f"{self.repository}|{BUILD}", f"{self.repository}|{RUN}"], self.commands())
                self.assertIn(f"::error title=dotnet-test::the console test program {PROJECT} failed: it ended with exit code {code}", completed.stderr)
                self.assertNotIn("the build of", completed.stderr)

    def test_a_failed_build_fails_the_script_names_the_build_and_does_not_run_the_program(self) -> None:
        completed = self.run_script("--project", PROJECT, "--console-runner", build=1)
        self.assertEqual(1, completed.returncode)
        self.assertEqual([f"{self.repository}|{BUILD}"], self.commands())
        self.assertIn(f"::error title=dotnet-test::the build of {PROJECT} failed", completed.stderr)
        self.assertNotIn("console test program", completed.stderr)

    def test_a_project_that_does_not_exist_or_a_job_without_dotnet_fails_with_exit_code_2_before_any_command_runs(self) -> None:
        completed = self.run_script("--project", "tests/Missing.Checks/Missing.Checks.csproj", "--console-runner")
        self.assertEqual(2, completed.returncode)
        self.assertIn("is no file of the repository", completed.stderr)
        completed = self.run_script("--project", PROJECT, "--console-runner", path=str(self.directory / "empty"))
        self.assertEqual(2, completed.returncode)
        self.assertIn("::error title=dotnet-test::dotnet is not on PATH", completed.stderr)
        self.assertEqual([], self.commands())


class SdkVersionTests(DotnetTestFixture):
    """The build and the command that runs the tests use one SDK, which matches the ``sdk-version``; both start in the
    repository root, whatever SDK ``dotnet`` selects there."""

    def write(self, path: str, text: str) -> None:
        (self.repository / path).write_text(text, encoding="utf-8")

    def used(self) -> list[tuple[str, str, str]]:
        """The working directory, the SDK and the name of each command."""
        return [(directory, sdk, command.split()[0]) for directory, sdk, command, _ in (line.split("|") for line in self.commands())]

    def assert_not_built(self, completed: subprocess.CompletedProcess[str], *named: str) -> None:
        self.assertEqual(1, completed.returncode, completed.stdout + completed.stderr)
        self.assertEqual([], self.commands())
        self.assertIn(f"::error title=dotnet-test::the project {PROJECT} was not built: ", completed.stderr)
        for name in named:
            self.assertIn(name, completed.stderr)

    def test_a_test_project_a_solution_and_a_console_program_use_the_newest_installed_sdk_that_matches(self) -> None:
        self.write("Shop.slnx", "<Solution />\n")
        for project, mode, execution in ((PROJECT, (), "test"), ("Shop.slnx", (), "test"), (PROJECT, ("--console-runner",), "run")):
            with self.subTest(project=project, mode=mode):
                self.log.unlink(missing_ok=True)
                completed = self.run_script("--project", project, *mode, installed=("9.0.305", "10.0.99", OLDER, NEWER))
                self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
                self.assertEqual([(str(self.repository), OLDER, "build"), (str(self.repository), OLDER, execution)], self.used())

    def test_the_nearest_global_json_decides_which_matching_sdk_builds_and_tests(self) -> None:
        self.write("global.json", json.dumps({"sdk": {"version": NEWER}}))
        for path in ("tests/global.json", "tests/Shop.Tests/global.json"):
            for mode, execution in (((), "test"), (("--console-runner",), "run")):
                with self.subTest(path=path, mode=mode):
                    self.log.unlink(missing_ok=True)
                    self.write(path, json.dumps({"sdk": {"version": OLDER}}))
                    completed = self.run_script("--project", PROJECT, *mode, installed=(OLDER, "10.0.403", NEWER))
                    self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
                    self.assertEqual([(str(self.repository), OLDER, "build"), (str(self.repository), OLDER, execution)], self.used())
                    (self.repository / path).unlink()

    def test_a_global_json_that_selects_another_or_a_missing_sdk_fails_before_the_build_with_both_versions(self) -> None:
        for path in ("global.json", "tests/Shop.Tests/global.json"):
            for version in (NEWER, "9.0.305"):
                with self.subTest(path=path, version=version):
                    self.write(path, json.dumps({"sdk": {"version": version}}))
                    self.assert_not_built(self.run_script("--project", PROJECT), path, version, "10.0.x")
                    (self.repository / path).unlink()

    def test_no_installed_sdk_that_matches_fails_before_the_build_with_the_versions(self) -> None:
        self.assert_not_built(self.run_script("--project", PROJECT, installed=("9.0.305", NEWER)), "10.0.x", "9.0.305", NEWER)


if __name__ == "__main__":
    unittest.main()
