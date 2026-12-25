"""The script of the part dotnet-build, started as a process with a stand-in for the ``dotnet`` command: it builds each
configured project with an SDK that matches the ``sdk-version``, a failed project stops no other, and every failed
project is named."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path

from tests import temporary_support

SCRIPT = Path(__file__).resolve().parents[1] / "actions" / "dotnet-build" / "dotnet_build.py"
SERVER = "tools/Server/Server.csproj"
PROBE = "tools/Probe/Probe.csproj"
OLDER, NEWER = "10.0.101", "11.0.100"

# The stand-in selects an SDK as the real command does: from the nearest global.json at or above its working directory,
# which selects a version that must be installed or, with rollForward latestMajor, the newest one; without a version there,
# the newest installed one. STAND_IN_SDKS names the installed SDKs in the order in which the real command lists them.
# ``dotnet build`` logs the SDK, the project and the other arguments, fails for a project that STAND_IN_FAILING names,
# leaves a file in the project's folder, and records the files that an earlier build left in the checkout.
STAND_IN = """\
import json, os, sys

arguments = sys.argv[1:]
installed = os.environ["STAND_IN_SDKS"].split()
if arguments == ["--list-sdks"]:
    print("\\n".join(version + " [" + os.path.join("C:", "sdk folder") + "]" for version in installed))
    sys.exit(0)
folder, selected = os.getcwd(), installed[-1]
while True:
    if os.path.isfile(os.path.join(folder, "global.json")):
        with open(os.path.join(folder, "global.json"), encoding="utf-8") as stream:
            lines = [line for line in stream if not line.strip().startswith("//")]
        sdk = json.loads("".join(lines)).get("sdk", {})
        if "version" in sdk and sdk.get("rollForward") != "latestMajor":
            selected = sdk["version"]
        break
    if os.path.dirname(folder) == folder:
        break
    folder = os.path.dirname(folder)
if selected not in installed:
    print("A compatible .NET SDK was not found.", file=sys.stderr)
    sys.exit(155)
if arguments == ["--version"]:
    print(selected)
    sys.exit(0)
root = os.environ["STAND_IN_ROOT"]
project = os.path.abspath(arguments[1])
left = sorted(name for _, _, names in os.walk(root) for name in names if name.startswith("built-"))
with open(os.environ["STAND_IN_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"command": arguments[0], "sdk": selected, "project": os.path.relpath(project, root).replace(os.sep, "/"),
                          "options": arguments[2:], "left": left}) + "\\n")
with open(os.path.join(os.path.dirname(project), "built-" + os.path.basename(project)), "w") as stream:
    stream.write("output")
with open(os.path.join(root, "tracked.txt"), "a") as stream:
    stream.write("changed by a build")
sys.exit(1 if os.path.basename(project) in os.environ.get("STAND_IN_FAILING", "").split() else 0)
"""


class DotnetBuildFixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = temporary_support.Directory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.repository = self.directory / "consumer"
        for path in (SERVER, PROBE):
            self.write(path, "<Project />\n")
        self.write("tracked.txt", "as committed\n")
        self.write(".gitignore", "built-*\n")
        for arguments in (["init", "-q"], ["add", "."], ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                                           "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture"]):
            subprocess.run(["git", "-C", str(self.repository), *arguments], capture_output=True, check=True)
        self.tools = self.directory / "tools"
        self.tools.mkdir()
        self.temporary = self.directory / "runner-temp"
        self.temporary.mkdir()
        self.log = self.directory / "dotnet.log"
        (self.tools / "stand_in.py").write_text(STAND_IN, encoding="utf-8")
        if os.name == "nt":
            (self.tools / "dotnet.cmd").write_text(f'@"{sys.executable}" "%~dp0stand_in.py" %*\n', encoding="utf-8")
        else:
            command = self.tools / "dotnet"
            command.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.tools}/stand_in.py" "$@"\n', encoding="utf-8")
            command.chmod(command.stat().st_mode | stat.S_IXUSR)

    def write(self, path: str, text: str) -> None:
        (self.repository / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repository / path).write_text(text, encoding="utf-8")

    def build(self, *projects: dict | str, sdk_version: str = "10.0.x", installed: tuple[str, ...] = (OLDER,), failing: tuple[str, ...] = (),
              arguments: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        self.log.unlink(missing_ok=True)
        items = [{"project": project} if isinstance(project, str) else project for project in projects]
        environment = {**os.environ, "PATH": str(self.tools) + os.pathsep + os.environ["PATH"], "STAND_IN_LOG": str(self.log), "STAND_IN_ROOT": str(self.repository), "STAND_IN_SDKS": " ".join(installed),
                       "STAND_IN_FAILING": " ".join(failing), "RUNNER_TEMP": str(self.temporary)}
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.repository), "--sdk-version", sdk_version,
                               "--projects", json.dumps(items), *arguments], capture_output=True, text=True, encoding="utf-8", env=environment, check=False)

    def commands(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def built(self) -> list[tuple[str, str]]:
        """Each project that was built, with the SDK that built it."""
        return [(command["project"], command["sdk"]) for command in self.commands()]

    def assert_passed(self, completed: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self.assertNotIn("::error", completed.stderr)

    def assert_failed(self, completed: subprocess.CompletedProcess[str], *messages: str, code: int = 1) -> None:
        self.assertEqual(code, completed.returncode, completed.stdout + completed.stderr)
        for message in messages:
            self.assertIn(f"::error title=dotnet-build::{message}", completed.stderr)


class BuildTests(DotnetBuildFixture):
    def test_it_builds_each_project_once_and_runs_no_test_and_no_program(self) -> None:
        self.assert_passed(self.build(SERVER, PROBE))
        self.assertEqual([("build", SERVER, []), ("build", PROBE, [])],
                         [(command["command"], command["project"], command["options"]) for command in self.commands()])

    def test_a_failed_project_stops_no_other_and_every_failed_project_is_named(self) -> None:
        self.write("tools/Last/Last.csproj", "<Project />\n")
        completed = self.build(SERVER, "tools/Missing.csproj", "tools/Probe", "../Outside.csproj", PROBE, "tools/Last/Last.csproj",
                               failing=("Server.csproj", "Probe.csproj"))
        self.assert_failed(completed, f"the build of {SERVER} failed", f"the build of {PROBE} failed",
                           *(f"the project {project} is no file of the repository" for project in ("tools/Missing.csproj", "tools/Probe", "../Outside.csproj")))
        self.assertEqual([SERVER, PROBE, "tools/Last/Last.csproj"], [command["project"] for command in self.commands()])
        self.assertNotIn("Last.csproj", completed.stderr)

    def test_the_configuration_and_the_properties_reach_the_build_as_one_literal_argument_each(self) -> None:
        self.assert_passed(self.build({"project": SERVER, "configuration": "Release;Extra=injected --verbosity quiet",
                                       "msbuild-properties": {"Label": 'left;Other=red,%3B $(Configuration) "quoted"', "Empty": ""}}))
        self.assertEqual(["--property:Configuration=Release%3BExtra%3Dinjected%20--verbosity%20quiet",
                          "--property:Label=left%3BOther%3Dred%2C%253B%20%24%28Configuration%29%20%22quoted%22", "--property:Empty="],
                         self.commands()[0]["options"])

    def test_two_items_of_one_project_each_build_their_own_variant_and_a_failure_names_its_variant(self) -> None:
        completed = self.build({"project": SERVER, "configuration": "Debug"}, {"project": SERVER, "configuration": "Release", "msbuild-properties": {"Variant": "fault"}},
                               failing=("Server.csproj",))
        self.assertEqual([["--property:Configuration=Debug"], ["--property:Configuration=Release", "--property:Variant=fault"]],
                         [command["options"] for command in self.commands()])
        self.assert_failed(completed, f"the build of {SERVER} (Configuration=Debug) failed", f"the build of {SERVER} (Configuration=Release, Variant=fault) failed")

    def test_invalid_step_inputs_fail_before_any_build(self) -> None:
        for project in ({"project": SERVER, "configuration": "Release", "msbuild-properties": {"cOnFiGuRaTiOn": "Debug"}},
                        {"project": SERVER, "msbuild-properties": {"Variant;Other": "value"}}, {"project": SERVER, "msbuild-properties": {"Variant": True}}, {}):
            with self.subTest(project=project):
                self.assert_failed(self.build(PROBE, project), code=2)
                self.assertEqual([], self.commands())


class CheckoutTests(DotnetBuildFixture):
    """The projects of one job share its checkout."""

    def test_with_a_disposable_checkout_no_build_sees_what_an_earlier_one_left(self) -> None:
        self.assert_passed(self.build(SERVER, PROBE, SERVER, arguments=("--disposable-checkout",)))
        self.assertEqual([[], [], []], [command["left"] for command in self.commands()])
        self.assertEqual("as committed\nchanged by a build", (self.repository / "tracked.txt").read_text(encoding="utf-8"), "only the last build's change is left")

    def test_a_failed_build_leaves_nothing_for_the_next_one_either(self) -> None:
        self.assert_failed(self.build(SERVER, PROBE, failing=("Server.csproj",), arguments=("--disposable-checkout",)), f"the build of {SERVER} failed")
        self.assertEqual([[], []], [command["left"] for command in self.commands()])

    def test_without_the_option_the_script_removes_no_file_from_the_checkout(self) -> None:
        self.write("notes.txt", "untracked\n")
        self.assert_passed(self.build(SERVER, PROBE))
        self.assertTrue((self.repository / "notes.txt").is_file())
        self.assertEqual([[], ["built-Server.csproj"]], [command["left"] for command in self.commands()])

    def test_a_checkout_that_cannot_be_restored_fails_the_job(self) -> None:
        (self.repository / ".git" / "HEAD").write_text("damaged", encoding="utf-8")
        self.assert_failed(self.build(SERVER, PROBE, arguments=("--disposable-checkout",)), f"the project {PROBE} was not built: the checkout could not be returned to its commit")
        self.assertEqual([SERVER], [command["project"] for command in self.commands()], "a build in a changed checkout would prove nothing")


class SdkVersionTests(DotnetBuildFixture):
    def assert_not_built(self, completed: subprocess.CompletedProcess[str], *named: str) -> None:
        self.assert_failed(completed)
        for name in named:
            self.assertIn(name, completed.stderr)

    def test_each_form_of_the_version_selects_the_newest_installed_sdk_that_matches_it(self) -> None:
        installed = ("9.0.305", "10.0.99", "10.0.101", "10.0.102", "10.0.403", "10.1.100", "11.0.100")
        for sdk_version, expected in (("10.0.101", "10.0.101"), ("10.0.1xx", "10.0.102"), ("10.0.x", "10.0.403"), ("10.x", "10.1.100"), ("11.0.x", "11.0.100")):
            with self.subTest(sdk_version=sdk_version):
                self.assert_passed(self.build(SERVER, PROBE, sdk_version=sdk_version, installed=installed))
                self.assertEqual([(SERVER, expected), (PROBE, expected)], self.built())
        self.assertEqual([], list(self.temporary.iterdir()), "the script removes its own files")

    def test_a_preview_matches_a_version_with_a_wildcard_and_ranks_below_its_release(self) -> None:
        for installed, expected in ((("11.0.100-preview.7.1", "12.0.100"), "11.0.100-preview.7.1"),
                                    (("11.0.100-preview.7.1", "11.0.100", "12.0.100"), "11.0.100")):
            with self.subTest(installed=installed):
                self.assert_passed(self.build(SERVER, sdk_version="11.0.x", installed=installed))
                self.assertEqual([(SERVER, expected)], self.built())

    def test_a_global_json_that_selects_no_sdk_leaves_the_choice_to_the_sdk_version(self) -> None:
        for text in ('{"msbuild-sdks": {}}', '// "sdk": {"version": "9.0.305"}\n{"test": {"runner": "https://example.invalid"}}'):
            with self.subTest(text=text):
                self.write("global.json", text)
                self.assert_passed(self.build(SERVER, installed=(OLDER, NEWER)))
                self.assertEqual([(SERVER, OLDER)], self.built())

    def test_a_global_json_that_selects_a_matching_sdk_decides_which_one_builds(self) -> None:
        self.write("tools/Server/global.json", json.dumps({"sdk": {"version": "10.0.101"}}))
        self.assert_passed(self.build(SERVER, PROBE, installed=("10.0.101", "10.0.403", NEWER)))
        self.assertEqual([(SERVER, "10.0.101"), (PROBE, "10.0.403")], self.built())

    def test_a_global_json_that_selects_another_sdk_fails_its_project_with_both_versions(self) -> None:
        for path in ("global.json", "tools/global.json", "tools/Server/global.json"):
            for sdk, selected in (({"version": NEWER}, NEWER), ({"version": "10.0.100", "rollForward": "latestMajor"}, NEWER), ({"version": "9.0.305"}, "9.0.305")):
                with self.subTest(path=path, sdk=sdk):
                    self.write(path, json.dumps({"sdk": sdk}))
                    self.assert_not_built(self.build(SERVER, installed=(OLDER, NEWER)), SERVER, path, selected, "10.0.x")
                    self.assertEqual([], self.commands())
                    (self.repository / path).unlink()

    def test_no_installed_sdk_that_matches_fails_with_the_versions(self) -> None:
        self.assert_not_built(self.build(SERVER, installed=(NEWER,)), SERVER, NEWER, "10.0.x")
        self.assertEqual([], self.commands())


if __name__ == "__main__":
    unittest.main()
