"""The catalogue as an agent in a consumer reads it at v1: the decision rule with its four steps, the requests, the
local workflow register, one page per part of the configuration file in one form, and paths that exist. This
repository's issue tracker configuration records the intake rule for the requests."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import re
import runpy
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests import temporary_support
from tests.ci_policy_support import REPOSITORY_ROOT, is_tracked, read_workflow, tracked_files

CATALOGUE = REPOSITORY_ROOT / "catalogue.json"
SCHEMAS = REPOSITORY_ROOT / "actions" / "pipeline" / "schema"
ISSUE_TRACKER = REPOSITORY_ROOT / "docs" / "agents" / "issue-tracker.md"
# The keys of every entry of parts, so that a reader finds the same things in each.
ENTRY_KEYS = {"name", "purpose", "runs", "configuration", "workflows", "steps", "required_checks", "needs", "applies", "consumer_kit", "audience"}
AUDIENCES = {"consumer", "management repository"}
PATH = re.compile(r"(?<![\w./-])(?:actions|docs)/[A-Za-z0-9_./-]*[A-Za-z0-9_-]")


def current_fragments() -> dict[str, dict]:
    """The schema fragment of each part of the newest schema version, by the part's name."""
    newest = max((folder for folder in SCHEMAS.iterdir() if re.fullmatch(r"v[1-9][0-9]*", folder.name)), key=lambda folder: int(folder.name[1:]))
    return {path.stem: {"path": path.relative_to(REPOSITORY_ROOT).as_posix(), **json.loads(path.read_text(encoding="utf-8"))} for path in sorted((newest / "parts").glob("*.json"))}


def texts(value: object) -> list[str]:
    """Every string in a JSON value."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for inner in value.values() for text in texts(inner)]
    if isinstance(value, list):
        return [text for inner in value for text in texts(inner)]
    return []


def named_paths(catalogue: dict) -> list[str]:
    """Every path of this repository that the catalogue names, in its prose and in its path keys."""
    paths = {match for text in texts(catalogue) for match in PATH.findall(text)}
    for entry in catalogue["parts"]:
        paths.update([*entry["workflows"], *entry["steps"], *(item for item in (entry["configuration"], entry["consumer_kit"]) if item)])
    return sorted(paths)


def shared_ci_meanings(kit: str) -> list[str]:
    """The ``Meaning`` cell of each ``shared-ci`` row of a vocabulary table in the pipeline kit's README."""
    return [cells[3].strip() for line in kit.splitlines() if line.startswith("| `shared-ci` |") and len(cells := line.split("|")) == 5]


class CatalogueFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.catalogue = json.loads(CATALOGUE.read_text(encoding="utf-8"))
        self.entries = {entry["name"]: entry for entry in self.catalogue["parts"]}


class DecisionRuleTests(CatalogueFixture):
    def setUp(self) -> None:
        super().setUp()
        self.steps = self.catalogue["decision_rule"]["steps"]

    def test_the_rule_has_four_steps_in_order_each_with_its_condition_and_its_action(self) -> None:
        self.assertEqual([1, 2, 3, 4], [step["step"] for step in self.steps])
        for step in self.steps:
            with self.subTest(step=step["step"]):
                self.assertEqual({"step", "when", "then"}, set(step))
                self.assertTrue(step["when"].strip() and step["then"].strip())

    def test_the_steps_are_those_of_the_spec(self) -> None:
        for number, when, then in (
            (1, ("A part exists", "its inputs suffice"), ("Switch the part on", ".github/ci-config.yml")),
            (2, ("A part exists", "its inputs do not suffice"),
             ("request", "free job", "custom", "the missing input needs write permission, a secret or another trigger", "temporary", "local-workflows")),
            (3, ("No part exists", "read permission suffices"), ("free job", "custom", "request")),
            (4, ("No part exists", "write permission", "a secret", "trigger"), ("request", "temporary", "local-workflows")),
        ):
            step = self.steps[number - 1]
            for text in when:
                with self.subTest(step=number, when=text):
                    self.assertIn(text, step["when"])
            for text in then:
                with self.subTest(step=number, then=text):
                    self.assertIn(text, step["then"])

    def test_the_rule_asks_for_the_first_step_that_holds_and_for_no_judgement_of_other_repositories(self) -> None:
        about = self.catalogue["decision_rule"]["about"]
        self.assertIn("first step whose condition holds", about)
        self.assertIn("another repository", about)

    def test_a_temporary_project_or_script_for_a_missing_setting_belongs_to_step_two(self) -> None:
        about = self.catalogue["decision_rule"]["about"]
        self.assertIn("inputs suffice when the settings in its schema fragment can state what the repository needs", about)
        self.assertIn("A temporary project or script that compensates for a missing setting belongs to step 2", about)
        action = self.steps[1]["then"]
        self.assertIn("open shared-ci request", action)
        self.assertIn("register it under workarounds", action)
        self.assertIn("<part>.<setting>", action)

    def test_a_part_without_a_language_is_named_after_the_platform_it_serves(self) -> None:
        about = self.catalogue["decision_rule"]["about"]
        self.assertIn("<ecosystem>-<phase>", about)
        self.assertIn("platform", about)
        self.assertIn("github-release", about)
        self.assertIn("github-release", self.entries)

    def test_the_free_job_that_the_rule_names_has_a_page(self) -> None:
        self.assertIn("free job", self.entries["custom"]["purpose"])
        self.assertIn("decision rule", self.entries["custom"]["applies"])


class RegisterTests(CatalogueFixture):
    def setUp(self) -> None:
        super().setUp()
        self.register = self.catalogue["local_workflows"]

    def test_a_temporary_entry_names_the_request_and_the_part_it_waits_for(self) -> None:
        for text in ("workflow", "request", "waits-for", "the part it waits for", "steps 2 and 4", "<part>.<setting>", "the setting that the part lacks"):
            with self.subTest(text=text):
                self.assertIn(text, self.register["temporary"])

    def test_a_permanent_entry_names_a_closed_request_that_was_declined(self) -> None:
        for text in ("workflow", "declined-request", "closed", "declined"):
            with self.subTest(text=text):
                self.assertIn(text, self.register["permanent"])

    def test_the_register_keys_are_those_of_the_schema(self) -> None:
        schema = json.loads((SCHEMAS / "v1" / "base.json").read_text(encoding="utf-8"))
        temporary, permanent = schema["$defs"]["local-workflow"]["oneOf"]
        for key in temporary["required"]:
            with self.subTest(temporary=key):
                self.assertIn(key, self.register["temporary"])
        for key in permanent["required"]:
            with self.subTest(permanent=key):
                self.assertIn(key, self.register["permanent"])

    def test_the_checks_state_the_named_issue_and_the_switch_over(self) -> None:
        checks = self.register["checks"]
        for text in ("exists at v1", "knows the setting", "whose author is not Dependabot fails", "switch the part on", "remove the temporary workflow", "close the request", "notice"):
            with self.subTest(text=text):
                self.assertIn(text, checks)


class RequestTests(CatalogueFixture):
    def test_a_request_is_an_issue_in_the_consumer_with_the_label_shared_ci(self) -> None:
        requests = self.catalogue["requests"]
        self.assertEqual("shared-ci", requests["label"])
        self.assertIn("own repository", requests["where"])
        self.assertIn("nothing into CrankyAnt/SharedWorkflows", requests["where"])
        self.assertIn("general terms", requests["triage"])
        self.assertIn("docs/agents/triage-labels.md", requests["triage"])
        self.assertIn("closes the request", requests["closing"])

    def test_the_label_s_description_fits_github_s_limit_and_its_colour_matches_the_kit(self) -> None:
        requests = self.catalogue["requests"]
        self.assertLessEqual(len(requests["label_description"]), 100)
        kit = (REPOSITORY_ROOT / "actions/pipeline/consumer-kit/README.md").read_text(encoding="utf-8")
        self.assertIn(f"| `shared-ci` | `{requests['label_colour']}` |", kit)

    def test_the_kit_s_vocabulary_row_holds_the_label_s_description_character_for_character(self) -> None:
        requests = self.catalogue["requests"]
        kit = (REPOSITORY_ROOT / "actions/pipeline/consumer-kit/README.md").read_text(encoding="utf-8")
        self.assertEqual([requests["label_description"]], shared_ci_meanings(kit))
        changed = kit.replace(f"| {requests['label_description']} |", f"| {requests['label_description']}. |")
        self.assertNotEqual([requests["label_description"]], shared_ci_meanings(changed), "a row that differs fails")

    def test_the_triage_states_the_part_s_final_name_and_the_entry_follows_it(self) -> None:
        requests = self.catalogue["requests"]
        self.assertIn("final name", requests["triage"])
        self.assertIn("comment on the request", requests["triage"])
        self.assertIn("final name of the setting", requests["triage"])
        self.assertIn("waits-for equal to", requests["triage"])
        self.assertIn("<part>.<setting>", requests["content"])

    def test_triage_can_ask_for_a_missing_fact_and_link_equivalent_requests_to_one_issue(self) -> None:
        triage = self.catalogue["requests"]["triage"]
        for text in ("cannot establish it from its own investigation", "asks the consumer for that specific fact",
                     "in a comment on the request and leaves it open", "Equivalent requests can link to the same public issue"):
            with self.subTest(text=text):
                self.assertIn(text, triage)

    def test_the_consumer_agent_closes_a_fault_request_without_switch_over_after_verifying_the_fix(self) -> None:
        self.assertIn("For a fault that needs no switch-over, the consumer agent verifies the fix at v1 and closes the request.",
                      self.catalogue["requests"]["closing"])

    def test_the_triage_closes_a_declined_request_as_not_planned_with_the_decline_in_a_comment(self) -> None:
        closing = self.catalogue["requests"]["closing"]
        for text in ("triage of CrankyAnt/SharedWorkflows", "closes", "not planned", "comment", "permanent entry"):
            with self.subTest(text=text):
                self.assertIn(text, closing)

    def test_a_corrected_title_runs_only_title_and_description_checks(self) -> None:
        route = self.catalogue["routes"]["corrected_title"]
        self.assertIn("edited", route)
        self.assertIn("title", route)


class PageTests(CatalogueFixture):
    def test_github_release_points_to_the_release_guide_in_its_consumer_kit(self) -> None:
        release = self.entries["github-release"]
        guide = f"{release['consumer_kit']}/docs/agents/release.md"
        self.assertIn(guide, release["needs"])
        self.assertTrue((REPOSITORY_ROOT / guide).is_file())

    def setUp(self) -> None:
        super().setUp()
        self.fragments = current_fragments()

    def test_every_entry_has_the_same_keys_and_a_name_of_its_own(self) -> None:
        self.assertEqual(len(self.catalogue["parts"]), len(self.entries), "two entries share a name")
        for name, entry in self.entries.items():
            with self.subTest(entry=name):
                self.assertEqual(ENTRY_KEYS, set(entry))
                self.assertIn(entry["audience"], AUDIENCES)

    def test_every_part_of_the_configuration_file_has_a_page_under_its_name_that_names_its_fragment(self) -> None:
        self.assertTrue(self.fragments)
        for part, fragment in self.fragments.items():
            with self.subTest(part=part):
                self.assertIn(part, self.entries, "the part has no page")
                self.assertEqual(fragment["path"], self.entries[part]["configuration"])

    def test_no_other_entry_states_a_configuration(self) -> None:
        for name, entry in self.entries.items():
            if name not in self.fragments:
                with self.subTest(entry=name):
                    self.assertIsNone(entry["configuration"])

    def test_a_page_names_its_key_and_every_required_setting_of_its_fragment(self) -> None:
        for part, fragment in self.fragments.items():
            needs = self.entries[part]["needs"]
            with self.subTest(part=part):
                if fragment.get("always"):
                    self.assertIn("always runs", needs)
                    if "configuration" not in fragment:
                        continue
                self.assertIn(f"parts.{part}", needs)
                self.assertIn(fragment["path"], needs)
                for setting in fragment["configuration"].get("required", []):
                    with self.subTest(part=part, setting=setting):
                        self.assertRegex(needs, rf"(?<![\w-]){re.escape(setting)}(?![\w-])")

    def test_the_page_of_repository_hygiene_names_both_exclusions_and_no_longer_says_it_takes_no_settings(self) -> None:
        page = self.entries["repository-hygiene"]
        for setting in ("coverage-exclude", "link-exclude"):
            with self.subTest(setting=setting):
                self.assertIn(setting, page["needs"])
                self.assertIn(setting, self.fragments["repository-hygiene"]["configuration"]["properties"])
        for text in (page["purpose"], page["needs"]):
            self.assertNotRegex(text, r"takes no settings|has no settings|nothing under parts")

    def test_the_entry_pipeline_names_enabled_auto_merge_under_needs(self) -> None:
        self.assertIn("whose auto-merge is enabled", self.entries["Pipeline"]["needs"])

    def test_a_page_names_the_shared_workflow_of_a_part_outside_the_pipeline(self) -> None:
        for part, fragment in self.fragments.items():
            with self.subTest(part=part):
                expected = [f".github/workflows/{fragment['workflow']}"] if "workflow" in fragment else []
                if part == "github-release":
                    expected += [".github/workflows/release-stage.yml", ".github/workflows/release-verifier.yml"]
                self.assertEqual(expected, self.entries[part]["workflows"])
                self.assertEqual([], self.entries[part]["required_checks"], "the pipeline's verdict is the one required check")

    def test_a_page_names_nothing_that_exists_only_in_this_repository(self) -> None:
        for part in self.fragments:
            text = json.dumps(self.entries[part])
            for own in ("tests/", "python_tests", "dotnet_build", "dotnet_test", "dotnet_console", "node_test", "maintaining.md", "validate.yml"):
                with self.subTest(part=part, own=own):
                    self.assertNotIn(own, text)

    def test_an_entry_that_no_consumer_adopts_says_so(self) -> None:
        for name, entry in self.entries.items():
            with self.subTest(entry=name):
                management = any(wf in entry["workflows"] for wf in (".github/workflows/sync.yml", ".github/workflows/measurement.yml"))
                self.assertEqual("management repository" if management else "consumer", entry["audience"])


class RunsTests(CatalogueFixture):
    def test_every_part_describes_what_it_runs(self) -> None:
        for name, entry in self.entries.items():
            with self.subTest(part=name):
                self.assertTrue(entry.get("runs", "").strip())

    def test_described_static_commands_match_the_implementation(self) -> None:
        # Read command arrays from the implementation, not a second copy of their arguments.
        cases = (
            ("actions/python-language-step/python_language_step.py", "main", "Python language step", "ruff", ("check", "format")),
            ("actions/python-tests/python_tests.py", "test", "python-test", "python", ("pytest", "unittest")),
            ("actions/node-test/node_test.py", "install_build_and_test", "node-test", "npm", ("ci", "run", "test")),
            ("actions/powershell-test/run.py", "run_scripts", "powershell-test", "pwsh", ("-NoProfile",)),
        )
        for path, function, name, executable, markers in cases:
            tree = ast.parse((REPOSITORY_ROOT / path).read_text(encoding="utf-8"))
            body = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function)
            arrays = [node.elts for node in ast.walk(body) if isinstance(node, ast.List)]
            for marker in markers:
                with self.subTest(part=name, command=marker):
                    matches = []
                    for elements in arrays:
                        literals = [element.value for element in elements if isinstance(element, ast.Constant) and isinstance(element.value, str)]
                        if marker in literals:
                            start = literals.index(marker)
                            if executable == "python" and start and literals[start - 1] == "-m":
                                start -= 1
                            if executable == "pwsh" and start and literals[start - 1] == "pwsh":
                                start -= 1
                            command = literals[start:]
                            if executable == "pwsh":
                                command.append("<script>")
                            elif executable == "ruff":
                                command.insert(0, executable)
                            elif executable in ("npm", "python"):
                                command.insert(0, executable)
                            matches.append(" ".join(command))
                    described = self.entries[name]["runs"]
                    self.assertEqual(1, len(matches), (name, marker, matches))
                    self.assertIn(f"`{matches[0]}`", described)
                    if name == "Python language step":
                        self.assertIn(f"`{matches[0]}`", self.entries["python-verify"]["runs"])

    def test_the_free_job_command_matches_the_workflow(self) -> None:
        _, workflow = read_workflow(REPOSITORY_ROOT / ".github/workflows/pipeline.yml")
        job = workflow["jobs"]["custom"]
        command = job["steps"][-1]["run"].replace('"$SCRIPT"', "<script>")
        self.assertIn(f"`{command}`", self.entries["custom"]["runs"])
        fallback = re.search(r"\['runner-label'\] \|\| '([^']+)'", job["runs-on"])
        self.assertIsNotNone(fallback)
        self.assertIn("runner defaults to " + fallback.group(1), self.entries["custom"]["runs"])

    def test_python_workflow_project_defaults_match_descriptions(self) -> None:
        _, workflow = read_workflow(REPOSITORY_ROOT / ".github/workflows/pipeline.yml")
        for name in ("python-test", "python-verify"):
            steps = {step["name"]: step for step in workflow["jobs"][name]["steps"] if "name" in step}
            language = steps["Run the Python language step"]["with"]
            directories = [steps["Install the dependencies"]["env"]["WORKING_DIRECTORY"], language["root"]]
            if name == "python-test":
                directories.append(steps["Run the tests"]["env"]["WORKING_DIRECTORY"])
            for directory in directories:
                fallback = re.fullmatch(r"\$\{\{ matrix.project\['working-directory'\] \|\| '([^']+)' \}\}", directory)
                self.assertIsNotNone(fallback, (name, directory))
                self.assertIn(f"project directory, `{fallback.group(1)}` by default", self.entries[name]["runs"])
            self.assertEqual("${{ matrix.project['format-check'] == true }}", language["format-check"])
        self.assertIn("off by default", self.entries["python-verify"]["runs"])
        _, action = read_workflow(REPOSITORY_ROOT / "actions/python-language-step/action.yml")
        self.assertEqual(".", action["inputs"]["root"]["default"])
        self.assertEqual("false", action["inputs"]["format-check"]["default"])

    def test_python_dependency_commands_and_defaults_match_both_descriptions(self) -> None:
        module = runpy.run_path(str(REPOSITORY_ROOT / "actions/python-tests/python_tests.py"))
        install = module["install_command"]
        self.assertIsNone(install("", Path("python")))
        for value, replacement in (("requirements.txt", "<requirements.txt>"), ("dev", "<extra>")):
            actual = " ".join(install(value, Path("python"))).replace(value, replacement)
            for name in ("python-test", "python-verify"):
                self.assertIn(f"`{actual}`", self.entries[name]["runs"])
        for name in ("python-test", "python-verify"):
            self.assertIn("Without install, nothing is installed", self.entries[name]["runs"])

    def test_mypy_commands_match_both_descriptions_for_both_targets(self) -> None:
        module = runpy.run_path(str(REPOSITORY_ROOT / "actions/python-language-step/python_language_step.py"))
        defaults = module["build_parser"]().parse_args([])
        self.assertEqual(Path("."), defaults.root)
        self.assertFalse(defaults.format_check)
        self.assertIn("`.` by default", self.entries["Python language step"]["runs"])
        self.assertIn("false by default", self.entries["Python language step"]["runs"])
        main = module["main"]
        for config, suffix in (("[mypy]\n", " ."), ("[mypy]\nfiles = src\n", "")):
            calls = []
            directory = temporary_support.Directory()
            self.addCleanup(directory.cleanup)
            root = Path(directory.name)
            (root / "mypy.ini").write_text(config, encoding="utf-8")
            with mock.patch("shutil.which", side_effect=lambda name: name), mock.patch("subprocess.run", side_effect=lambda command, **kwargs: calls.append(command) or subprocess.CompletedProcess(command, 0)), redirect_stdout(io.StringIO()):
                self.assertEqual(0, main(["--root", str(root)]))
            self.assertEqual(2, len(calls))
            command = " ".join(calls[1]).replace(sys.executable, "<python>")
            self.assertEqual("mypy --python-executable <python>" + suffix, command)
            for name in ("Python language step", "python-verify"):
                self.assertIn(f"`{command}`", self.entries[name]["runs"])


class NodeRunsTests(CatalogueFixture):
    def test_version_install_and_default_match_the_description(self) -> None:
        spec = importlib.util.spec_from_file_location("catalogue_node_test", REPOSITORY_ROOT / "actions/node-test/node_test.py")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
        description = self.entries["node-test"]["runs"]
        for wanted in ("11.6.2", None):
            calls = []
            versions = iter(("24.0.0", "10.0.0", "11.6.2"))
            def command(arguments, **kwargs):
                calls.append(arguments)
                return subprocess.CompletedProcess(arguments, 0, stdout=next(versions) if "--version" in arguments else "")
            project = module.Project(Path("."), None, wanted, None, True)
            with mock.patch("shutil.which", side_effect=lambda name: name), mock.patch("subprocess.run", side_effect=command), redirect_stdout(io.StringIO()):
                self.assertEqual(0, module.install_build_and_test(project, "."))
            expected = [["node", "--version"], ["npm", "--version"]]
            if wanted:
                expected += [["npm", "install", "--global", "npm@11.6.2"], ["npm", "--version"]]
            expected += [["npm", "ci"], ["npm", "run", "build"], ["npm", "test"]]
            self.assertEqual(expected, calls)
            for call in calls:
                shown = " ".join(call).replace("11.6.2", "<version>")
                self.assertIn(f"`{shown}`", description)
        self.assertIn("otherwise keeps the installed npm", description)


class DotnetRunsTests(CatalogueFixture):
    def setUp(self) -> None:
        super().setUp()
        self.description = self.entries["dotnet-test"]["runs"]
        with mock.patch.object(sys, "path", [str(REPOSITORY_ROOT / "actions/dotnet-test"), *sys.path]):
            self.module = runpy.run_path(str(REPOSITORY_ROOT / "actions/dotnet-test/dotnet_test.py"))
        directory = temporary_support.Directory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "test.csproj").write_text("<Project />", encoding="utf-8")

    def invoke(self, mode: tuple[str, ...] = (), options: tuple[str, ...] = (), *, executed: str = "1", failure: str = "") -> tuple[int, list[list[str]]]:
        calls = []
        report = f'<TestRun><Counters executed="{executed}" /></TestRun>' if executed != "bad XML" else executed

        answers = {"--version": "11.0.100", "--list-sdks": "10.0.101 [/sdks]\n11.0.100 [/sdks]"}
        program = str(Path("/sdks/10.0.101/dotnet.dll"))

        def command(arguments, **kwargs):
            if arguments[1] in answers:
                return subprocess.CompletedProcess(arguments, 0, answers[arguments[1]])
            self.assertEqual(program, arguments[1], "the older SDK, which matches, and not the newest")
            arguments = [arguments[0], *arguments[2:]]
            calls.append(arguments)
            if arguments[1] == "test":
                results = Path(arguments[arguments.index("--results-directory") + 1])
                (results / "test.trx").write_text(report, encoding="utf-8")
            return subprocess.CompletedProcess(arguments, int(arguments[1] == failure))

        with (mock.patch.dict(os.environ, {"RUNNER_TEMP": str(self.root)}),
              mock.patch("shutil.which", return_value="dotnet"),
              mock.patch("subprocess.run", side_effect=command),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            code = self.module["main"](["--root", str(self.root), "--sdk-version", "10.0.x", "--project", "test.csproj", *mode, *options])
        return code, calls

    def test_commands_defaults_and_options_match_both_described_paths(self) -> None:
        for mode in ((), ("--console-runner",)):
            for options in ((), ("--configuration", "Release", "--msbuild-properties", '{"Variant": "Fault"}')):
                code, calls = self.invoke(mode, options)
                self.assertEqual(0, code)
                self.assertEqual(["build", "run" if mode else "test"], [call[1] for call in calls])
                for call in calls:
                    arguments = call[:]
                    if "--results-directory" in arguments:
                        arguments[arguments.index("--results-directory") + 1] = "<results>"
                    if options:
                        self.assertEqual(["--property:Configuration=Release", "--property:Variant=Fault"], arguments[-2:])
                        arguments = arguments[:-2]
                    self.assertIn("`" + " ".join(arguments).replace("test.csproj", "<project>") + "`", self.description)
        for text in ("Without configuration no configuration argument is passed", "Without msbuild-properties no other property arguments are passed", "`--property:Configuration=<configuration>`",
                     "`--property:<name>=<value>`"):
            self.assertIn(text, self.description)

    def test_success_conditions_match_both_described_paths(self) -> None:
        self.assertIn("the TRX reports must be readable and count at least one executed test", self.description)
        self.assertIn("The build and program must exit zero and no test count is checked.", self.description)
        for mode, executed, failure, expected in (((), "0", "", 1), ((), "bad XML", "", 1), ((), "1", "test", 1),
                                                   (("--console-runner",), "0", "", 0), (("--console-runner",), "1", "run", 1),
                                                   (("--console-runner",), "1", "build", 1)):
            with self.subTest(mode=mode, executed=executed, failure=failure):
                self.assertEqual(expected, self.invoke(mode, executed=executed, failure=failure)[0])


class LinkTests(CatalogueFixture):
    def test_every_path_that_the_catalogue_names_is_tracked(self) -> None:
        paths = named_paths(self.catalogue)
        self.assertIn("actions/pipeline/schema/v1/ci-config.schema.json", paths)
        self.assertIn("actions/pipeline/schema/v1/setups.json", paths)
        # docs/agents/ci.md and docs/agents/triage-labels.md are files of a consumer; the first has its template in the kit.
        consumer_files = {"docs/agents/ci.md": "actions/pipeline/consumer-kit/docs/agents/ci.md", "docs/agents/triage-labels.md": None}
        looked_up = [consumer_files.get(path, path) for path in paths]
        tracked = tracked_files(REPOSITORY_ROOT, [path for path in looked_up if path])
        for path in looked_up:
            if path:
                with self.subTest(path=path):
                    self.assertTrue(is_tracked(path, tracked), "the catalogue names a path that this repository does not hold")

    def test_a_path_that_does_not_exist_is_found(self) -> None:
        catalogue = {"about": "See actions/pipeline/missing.json.", "parts": []}
        self.assertEqual(["actions/pipeline/missing.json"], named_paths(catalogue))
        self.assertFalse(is_tracked("actions/pipeline/missing.json", tracked_files(REPOSITORY_ROOT, ["actions/pipeline/missing.json"])))


class IntakeRuleTests(unittest.TestCase):
    def test_this_repository_s_triage_collects_the_requests_of_the_owner_s_other_repositories(self) -> None:
        section = ISSUE_TRACKER.read_text(encoding="utf-8").split("\n## Repository vocabularies and intake rules\n", 1)[1].split("\n## ", 1)[0]
        for text in ("`shared-ci`", "open", "the owner's other repositories", "the owner's own login",
                     "is:issue is:open label:shared-ci user:CrankyAnt",
                     "gh search issues --owner CrankyAnt --label shared-ci --state open", "general terms", "final part name",
                     "close it as not planned", "ground and the applicable next step", "`waits-for`"):
            with self.subTest(text=text):
                self.assertIn(text, section)
        self.assertNotIn("None.", section)


if __name__ == "__main__":
    unittest.main()
