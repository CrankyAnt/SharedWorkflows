"""Text contract of the project parts of the pipeline: each is a job with read rights only that runs once per configured
project, or for dotnet-build once per group of projects, takes its values from the plan and runs a shared step of the
pipeline's own revision, and none is a reusable workflow of its own; the pipeline reaches one reusable workflow, the
suite jobs. Each project part is one entry of ``PARTS``, and every check that applies to each part iterates over it."""

from __future__ import annotations

import json
import re
import unittest
from dataclasses import dataclass

from tests.ci_policy_support import REPOSITORY_ROOT, ci_definition, read_workflow, tracked_workflows

WORKFLOWS = REPOSITORY_ROOT / ".github" / "workflows"
PIPELINE_PATH = ".github/workflows/pipeline.yml"
PIPELINE = REPOSITORY_ROOT / PIPELINE_PATH
SURFACE = REPOSITORY_ROOT / "actions" / "repository-hygiene" / "shared-surface.json"
CATALOGUE = REPOSITORY_ROOT / "catalogue.json"
FRAGMENTS = REPOSITORY_ROOT / "actions" / "pipeline" / "schema" / "v1" / "parts"
PYTHON_VERIFY, PYTHON_TEST, DOTNET_BUILD, DOTNET_TEST, NODE_TEST = "python-verify", "python-test", "dotnet-build", "dotnet-test", "node-test"
# The one setting that names a cache and is allowed: it switches off the cache that actions/setup-node restores by itself
# when package.json names packageManager.
NO_PACKAGE_MANAGER_CACHE = "package-manager-cache: false"
# A line that names a cache: the word cache in any case, not as the end of a word such as pycache.
CACHE_WORD = re.compile(r"(?<![A-Za-z])cache", re.IGNORECASE)


@dataclass(frozen=True)
class Part:
    """What the checks of this file need of one project part."""

    shared_steps: list[str]
    """The shared steps that the part's job reaches at the pipeline's own revision, in the job's order."""
    name: str
    """What the job's name holds in its parentheses before the runner label."""
    runner_label: bool
    """Whether a project takes runner-label, which then names the job's runner and ends the job's name."""
    fixture_folder: str
    """The setting of a configured project that names its folder, working-directory, or project for a file in it."""
    paths: list[str]
    """The fixture and the part folders that the part's paths in this repository's configuration file name, each of
    which a check removes to see the part named."""
    cache_lines: tuple[str, ...] = ()
    """The only lines of the part's job that name a cache, each of which switches a cache off."""
    fixture_dependencies: tuple[str, ...] = ()
    """Paths that the job reads beyond the configured projects' own folders and the part folder that it loads."""
    matrix: str = "project"
    """What one job of the matrix runs for: a configured project, or a job into which the plan groups several."""


# The project parts: adding a part to the checks of this file is one entry here. node-test reaches its step twice, to
# check the project before Node is installed and to run its npm commands after.
PARTS = {
    PYTHON_VERIFY: Part(shared_steps=["actions/python-tests", "actions/python-language-step"],
                        name="${{ matrix.project['working-directory'] || '.' }}, ${{ matrix.project['python-version'] }}", runner_label=False,
                        fixture_folder="working-directory",
                        paths=["tests/fixtures/python_tests/", "actions/python-language-step/", "actions/python-tests/"]),
    PYTHON_TEST: Part(shared_steps=["actions/python-tests", "actions/python-language-step"],
                      name="${{ matrix.project['working-directory'] || '.' }}, ${{ matrix.project['python-version'] }}", runner_label=True,
                      fixture_folder="working-directory",
                      paths=["tests/fixtures/python_tests/", "actions/python-language-step/", "actions/python-tests/"]),
    DOTNET_BUILD: Part(shared_steps=["actions/dotnet-build"], name="${{ matrix.job['sdk-version'] }}", runner_label=True,
                       fixture_folder="project", fixture_dependencies=("actions/dotnet-test/msbuild.py",), matrix="job",
                       paths=["tests/fixtures/dotnet_build/", "actions/dotnet-build/", "actions/dotnet-test/msbuild.py"]),
    DOTNET_TEST: Part(shared_steps=["actions/dotnet-test"], name="${{ matrix.project['project'] }}", runner_label=True,
                      fixture_folder="project", fixture_dependencies=("tests/fixtures/dotnet_reference/",),
                      paths=["tests/fixtures/dotnet_test/", "tests/fixtures/dotnet_console/", "tests/fixtures/dotnet_reference/", "actions/dotnet-test/"]),
    NODE_TEST: Part(shared_steps=["actions/node-test", "actions/node-test"], name="${{ matrix.project['working-directory'] }}", runner_label=True,
                    fixture_folder="working-directory", paths=["tests/fixtures/node_test/", "actions/node-test/"], cache_lines=(NO_PACKAGE_MANAGER_CACHE,)),
}
# The pipeline calls one reusable workflow, the suite jobs, and that one calls none: a caller, the pipeline and the suite
# jobs keep the pipeline two levels deep, as the spec states. The suite jobs are a workflow and not jobs of the pipeline
# because the full recording of the automation workflow runs the same jobs, so their steps stand once.
ALLOWED_REUSABLE_WORKFLOWS = 1
SUITE_JOBS = ".github/workflows/suite-jobs.yml"
LOCAL_WORKFLOW = re.compile(r"^(?:\$|\.)/(\.github/workflows/[^/@]+\.ya?ml)$")


def value(setting: str, matrix: str = "project") -> str:
    """The expression by which a job reads one value of its entry in the matrix that the plan gives."""
    return f"matrix.{matrix}['{setting}']"


def matrix_source(part: str) -> str:
    """The expression by which a part reads the entries of its matrix from the plan."""
    entries = "config['projects']" if PARTS[part].matrix == "project" else "jobs"
    return f"${{{{ fromJSON(needs.plan.outputs.plan).parts['{part}'].{entries} }}}}"


def job_uses(text: str, source: str) -> list[str]:
    """The ``uses:`` value of each job of a workflow that calls a reusable workflow."""
    document = ci_definition().read_yaml(text, source)
    jobs = document.get("jobs") if isinstance(document, dict) else None
    return [str(job["uses"]) for job in jobs.values() if isinstance(job, dict) and job.get("uses")] if isinstance(jobs, dict) else []


def reached_reusable_workflows(workflows: dict[str, str], start: str) -> list[str]:
    """The reusable workflows that the jobs of ``start`` call, and those that these call in turn, each once: a workflow of
    this repository by its path, any other by its reference. ``workflows`` maps the path of each workflow to its text."""
    reached: list[str] = []
    pending = [start]
    while pending:
        path = pending.pop(0)
        for reference in job_uses(workflows.get(path, ""), path):
            local = LOCAL_WORKFLOW.match(reference)
            name = local.group(1) if local else reference
            if name not in reached and name != start:
                reached.append(name)
                if local:
                    pending.append(name)
    return reached


class PartJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text, self.pipeline = read_workflow(PIPELINE)
        self.jobs = self.pipeline["jobs"]

    def section(self, part: str) -> str:
        """The text of one job of the pipeline."""
        start = self.text.index(f"\n  {part}:\n")
        following = re.search(r"\n  [a-z][a-z0-9-]*:\n", self.text[start + 1:])
        return self.text[start:start + 1 + following.start()] if following else self.text[start:]

    def steps(self, part: str) -> list[dict]:
        return self.jobs[part]["steps"]

    def test_each_part_has_read_rights_only_takes_no_secret_and_keeps_no_checkout_credentials(self) -> None:
        for part, entry in PARTS.items():
            with self.subTest(part=part):
                self.assertEqual({"contents": "read"}, self.jobs[part]["permissions"])
                section = self.section(part)
                for forbidden in ("secrets.", "github.token", "GITHUB_TOKEN", "inputs.", "vars.", "cache-mode"):
                    self.assertNotIn(forbidden, section)
                caches = [step for step in self.steps(part) if str(step.get("uses", "")).startswith("actions/cache@")]
                self.assertEqual(1, len(caches), "each part restores a dependency cache keyed by its pin or lock hash")
                self.assertTrue(caches[0]["with"].get("key"), "the cache is keyed")
                checkouts = [step for step in self.steps(part) if str(step.get("uses", "")).startswith("actions/checkout@")]
                self.assertEqual(1, len(checkouts))
                self.assertEqual({"ref": "${{ github.event_name == 'repository_dispatch' && github.event.client_payload.sha || '' }}", "persist-credentials": "false"}, {key: str(item) for key, item in checkouts[0]["with"].items()},
                                 "without credentials, at the dispatched commit on a dependabot-merged run")

    def test_each_part_reaches_its_shared_steps_at_the_pipeline_s_own_revision(self) -> None:
        for part, entry in PARTS.items():
            shared = entry.shared_steps
            with self.subTest(part=part):
                uses = [str(step["uses"]) for step in self.steps(part) if "uses" in step]
                self.assertEqual([f"$/{step}" for step in shared], [item for item in uses if not item.startswith("actions/")])
                self.assertNotIn("@v1", self.section(part))
                self.assertNotIn("./", self.section(part))

    def test_each_part_runs_one_job_per_project_of_its_own_configuration_and_a_failing_project_stops_no_other(self) -> None:
        self.assertEqual(sorted(PARTS), sorted(name for name, job in self.jobs.items() if "needs.plan.outputs.plan" in str(job.get("strategy", ""))),
                         "every job whose matrix the plan gives is in the register")
        for part, entry in PARTS.items():
            with self.subTest(part=part):
                self.assertEqual({"fail-fast": "false", "matrix": {entry.matrix: matrix_source(part)}},
                                 {**self.jobs[part]["strategy"], "fail-fast": str(self.jobs[part]["strategy"]["fail-fast"])})
                section = self.section(part)
                self.assertEqual(int(entry.matrix == "project"), section.count(".config["), "a job reads the plan's configuration only for its projects")
                self.assertEqual({part}, set(re.findall(r"\.parts\['([^']+)'\]", section)), "a job reads no other part's values")
                self.assertNotRegex(section, r"run:.*\$\{\{", "no value is written into a command line")

    def test_each_project_s_job_carries_a_name_that_tells_the_projects_apart(self) -> None:
        for part, entry in PARTS.items():
            with self.subTest(part=part):
                runner_label = value("runner-label", entry.matrix)
                label = f"${{{{ {runner_label} && format(', {{0}}', {runner_label}) || '' }}}}"
                configuration = "${{ matrix.project['configuration'] && format(', configuration={0}', matrix.project['configuration']) || '' }}" if part == DOTNET_TEST else ""
                properties = "${{ matrix.project['msbuild-properties'] && format(', MSBuild properties item {0}', strategy.job-index) || '' }}" if part == DOTNET_TEST else ""
                self.assertEqual(f"{part} ({entry.name}{label if entry.runner_label else ''}{configuration}{properties})", self.jobs[part]["name"])
                runner = f"${{{{ {runner_label} || 'ubuntu-26.04' }}}}" if entry.runner_label else "ubuntu-26.04"
                self.assertEqual(runner, self.jobs[part]["runs-on"], "a part that takes runner-label runs there, any other on ubuntu-26.04")

    def test_project_part_jobs_rely_on_workflow_level_concurrency(self) -> None:
        for part in PARTS:
            with self.subTest(part=part):
                self.assertNotIn("concurrency", self.jobs[part])

    def test_python_verify_installs_the_configured_python_and_dependencies_and_runs_the_language_step_from_the_working_directory(self) -> None:
        job = self.jobs[PYTHON_VERIFY]
        self.assertEqual("ubuntu-26.04", job["runs-on"])
        resources, checkout, setup, pip_key, pip_cache, install, language = self.steps(PYTHON_VERIFY)
        self.assertEqual("resources", resources["id"])
        self.assertRegex(setup["uses"], r"^actions/setup-python@[0-9a-f]{40}$")
        self.assertEqual({"python-version": f"${{{{ {value('python-version')} }}}}"}, setup["with"])
        self.assertEqual("pip-key", pip_key["id"])
        self.assertRegex(pip_cache["uses"], r"^actions/cache@[0-9a-f]{40}$")
        self.assertEqual(f"${{{{ {value('working-directory')} || '.' }}}}", install["env"]["WORKING_DIRECTORY"])
        self.assertEqual(f"${{{{ {value('install')} }}}}", install["env"]["INSTALL"])
        self.assertIn('python3 "$RESOURCE_PATH/python_tests.py" install --root "$WORKING_DIRECTORY" --install="$INSTALL"', install["run"])
        self.assertEqual({"root": f"${{{{ {value('working-directory')} || '.' }}}}",
                          "format-check": f"${{{{ {value('format-check')} == true }}}}"}, language["with"])
        self.assertNotIn("if", language, "a failed installation skips the checks")

    def test_python_test_installs_the_configured_python_and_dependencies_and_runs_the_tests_on_the_configured_runner(self) -> None:
        job = self.jobs[PYTHON_TEST]
        self.assertEqual(f"${{{{ {value('runner-label')} || 'ubuntu-26.04' }}}}", job["runs-on"])
        self.assertEqual({"run": {"shell": "bash"}}, job["defaults"], "Windows runs the same commands")
        resources, checkout, setup, pip_key, pip_cache, install, language, tests = self.steps(PYTHON_TEST)
        self.assertEqual({"python-version": f"${{{{ {value('python-version')} }}}}"}, setup["with"])
        self.assertEqual("pip-key", pip_key["id"])
        self.assertRegex(pip_cache["uses"], r"^actions/cache@[0-9a-f]{40}$")
        for step in (install, tests):
            self.assertEqual("${{ runner.os == 'Windows' && 'python' || 'python3' }}", step["env"]["PYTHON"])
            self.assertEqual(f"${{{{ {value('working-directory')} || '.' }}}}", step["env"]["WORKING_DIRECTORY"])
            self.assertIn('PYTHONPYCACHEPREFIX="$RUNNER_TEMP/repo-pycache" "$PYTHON" "$RESOURCE_PATH/python_tests.py" ', step["run"])
        self.assertEqual(f"${{{{ {value('install')} }}}}", install["env"]["INSTALL"])
        self.assertIn('install --root "$WORKING_DIRECTORY" --install="$INSTALL"', install["run"])
        self.assertEqual("$/actions/python-language-step", language["uses"])
        self.assertIn("matrix.project['verify'] == true", language["if"], "combined python-verify projects run in the same job after one install")
        self.assertIn('test --root "$WORKING_DIRECTORY"', tests["run"])
        self.assertIn("steps.install.outcome == 'success'", tests["if"], "a failed installation skips the tests, a failed language step does not")

    def test_dotnet_build_installs_the_sdk_of_its_group_and_builds_all_projects_of_the_group_in_one_step(self) -> None:
        checkout, setup, _, cache, step = self.steps(DOTNET_BUILD)
        self.assertRegex(setup["uses"], r"^actions/setup-dotnet@[0-9a-f]{40}$")
        self.assertEqual({"dotnet-version": f"${{{{ {value('sdk-version', 'job')} }}}}"}, setup["with"])
        self.assertEqual({"sdk-version": f"${{{{ {value('sdk-version', 'job')} }}}}", "projects": f"${{{{ toJSON({value('projects', 'job')}) }}}}"}, step["with"])
        self.assertIn(DOTNET_BUILD, self.jobs["verdict"]["needs"], "the verdict takes the result of the entire matrix")

    def test_dotnet_test_installs_the_configured_sdk_and_builds_and_tests_the_configured_project_on_the_configured_runner(self) -> None:
        job = self.jobs[DOTNET_TEST]
        self.assertEqual(f"${{{{ {value('runner-label')} || 'ubuntu-26.04' }}}}", job["runs-on"])
        checkout, setup, _, cache, step = self.steps(DOTNET_TEST)
        self.assertRegex(setup["uses"], r"^actions/setup-dotnet@[0-9a-f]{40}$")
        self.assertEqual({"dotnet-version": f"${{{{ {value('sdk-version')} }}}}"}, setup["with"])
        self.assertRegex(cache["uses"], r"^actions/cache@[0-9a-f]{40}$")
        self.assertIn(f"${{{{ hashFiles({value('project')}) }}}}", cache["with"]["key"], "the empty cache of a project without packages is no other project's")
        self.assertEqual("$/actions/dotnet-test", step["uses"])
        self.assertEqual({"sdk-version": f"${{{{ {value('sdk-version')} }}}}", "project": f"${{{{ {value('project')} }}}}", "configuration": f"${{{{ {value('configuration')} }}}}",
                          "msbuild-properties": f"${{{{ {value('msbuild-properties')} && toJSON({value('msbuild-properties')}) || '' }}}}",
                          "console-runner": f"${{{{ {value('console-runner')} == true }}}}"}, step["with"])
        self.assertIn(DOTNET_TEST, self.jobs["verdict"]["needs"], "the verdict takes the result of the entire matrix")

    def test_node_test_checks_the_project_installs_the_node_of_its_nvmrc_and_runs_the_npm_commands_on_the_configured_runner(self) -> None:
        job = self.jobs[NODE_TEST]
        self.assertEqual(f"${{{{ {value('runner-label')} || 'ubuntu-26.04' }}}}", job["runs-on"])
        checkout, check, setup, cache, step = self.steps(NODE_TEST)
        directory = f"${{{{ {value('working-directory')} }}}}"
        self.assertEqual("$/actions/node-test", check["uses"])
        self.assertEqual({"command": "check", "working-directory": directory}, check["with"], "a missing .nvmrc fails before setup-node reads it")
        self.assertRegex(setup["uses"], r"^actions/setup-node@[0-9a-f]{40}$")
        self.assertEqual({"node-version-file": f"{directory}/.nvmrc", "package-manager-cache": "false"}, {key: str(item).lower() if isinstance(item, bool) else str(item) for key, item in setup["with"].items()},
                         "the Node version of the project's .nvmrc")
        self.assertRegex(cache["uses"], r"^actions/cache@[0-9a-f]{40}$")
        self.assertEqual("$/actions/node-test", step["uses"])
        self.assertEqual({"command": "test", "working-directory": directory}, step["with"])
        self.assertNotIn("if", step, "a failed check or setup skips the npm commands")

    def test_the_setup_actions_carry_the_pins_of_this_repository_s_other_workflows(self) -> None:
        for action, source in (("actions/setup-python", "suite-jobs.yml"), ("actions/setup-dotnet", "suite-jobs.yml"), ("actions/setup-node", "suite-jobs.yml"),
                               ("actions/checkout", "suite-jobs.yml")):
            with self.subTest(action=action):
                pins = set(re.findall(rf"uses: ({re.escape(action)}@[0-9a-f]{{40}} # v[\d.]+)", self.text))
                self.assertEqual(1, len(pins))
                self.assertIn(pins.pop(), (WORKFLOWS / source).read_text(encoding="utf-8"))


CONFIGURATION = REPOSITORY_ROOT / ".github" / "ci-config.yml"


def fixture_folders(part: str, settings: dict) -> list[str]:
    """The folder of each configured project of a part: its working directory, or the folder of the file it names."""
    folders = []
    setting = PARTS[part].fixture_folder
    for project in settings.get("projects", []):
        folder = project[setting].rpartition("/")[0] if setting == "project" else project.get(setting, "")
        if folder.strip("./"):
            folders.append(folder.rstrip("/") + "/")
    return folders


def loaded_part_folders(job: dict) -> list[str]:
    """The part folders that a job loads through `$/`."""
    folders = []
    for step in job["steps"]:
        uses = str(step.get("uses", ""))
        if uses.startswith("$/actions/"):
            folders.append(uses[2:].rstrip("/") + "/")
    return list(dict.fromkeys(folders))


def missing_paths(part: str, settings: dict, job: dict) -> list[str]:
    """Each path that a change can reach the part's job through and that the part's `paths` do not cover, named with the part."""
    paths = [str(item) for item in settings.get("paths", [])]
    required = dict.fromkeys([*fixture_folders(part, settings), *PARTS[part].fixture_dependencies, *loaded_part_folders(job)])
    return [f"{part}: paths lack {path}" for path in required
            if not any(entry == path or (entry.endswith("/") and path.startswith(entry)) for entry in paths)]


class FixturePartPathsTests(unittest.TestCase):
    """This repository's configuration file runs each project part on its fixture only for a change to its fixture or
    its own part code; shared pipeline and pin inputs come from plan.py."""

    def setUp(self) -> None:
        self.parts = ci_definition().read_yaml(CONFIGURATION.read_text(encoding="utf-8"), str(CONFIGURATION))["parts"]
        self.jobs = read_workflow(PIPELINE)[1]["jobs"]

    def test_the_configuration_file_states_paths_for_each_fixture_part(self) -> None:
        for part in ("custom", *PARTS):
            with self.subTest(part=part):
                self.assertTrue(self.parts[part].get("paths"), f"{part} states no paths")

    def test_the_paths_of_each_fixture_part_select_only_its_fixture_and_its_own_part_code(self) -> None:
        self.assertEqual(["tests/fixtures/custom/"], self.parts["custom"]["paths"])
        for part, entry in PARTS.items():
            with self.subTest(part=part):
                self.assertEqual([], missing_paths(part, self.parts[part], self.jobs[part]))
                self.assertEqual(sorted(entry.paths), sorted(self.parts[part]["paths"]),
                                 f"{part} paths should cover only its fixture and its own part code")

    def test_a_missing_path_is_named_with_its_part(self) -> None:
        for part, path in [(part, path) for part, entry in PARTS.items() for path in entry.paths]:
            with self.subTest(part=part, path=path):
                settings = {**self.parts[part], "paths": [item for item in self.parts[part]["paths"] if item != path]}
                self.assertEqual([f"{part}: paths lack {path}"], missing_paths(part, settings, self.jobs[part]))

    def test_a_folder_that_holds_a_required_path_covers_it(self) -> None:
        settings = {**self.parts[PYTHON_TEST], "paths": ["tests/", "actions/"]}
        self.assertEqual([], missing_paths(PYTHON_TEST, settings, self.jobs[PYTHON_TEST]))


class DotnetBuildStepTests(unittest.TestCase):
    def test_no_variable_of_the_step_reaches_a_build_in_which_msbuild_reads_it_as_a_property(self) -> None:
        (step,) = read_workflow(REPOSITORY_ROOT / "actions" / "dotnet-build" / "action.yml")[1]["runs"]["steps"]
        self.assertEqual("bash", step["shell"])
        self.assertRegex(step["run"], r"^env -u ")
        self.assertEqual(set(step["env"]), set(re.findall(r" -u ([A-Z_]+)", step["run"].partition(' "$PYTHON" ')[0])))


class DotnetTestStepTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text, self.action = read_workflow(REPOSITORY_ROOT / "actions" / "dotnet-test" / "action.yml")

    def test_the_step_runs_its_script_on_the_job_s_python_with_the_project_and_with_the_console_runner_only_when_its_input_says_so(self) -> None:
        self.assertEqual("composite", self.action["runs"]["using"])
        self.assertEqual(["sdk-version", "project", "configuration", "msbuild-properties", "console-runner"], list(self.action["inputs"]))
        for name in ("sdk-version", "project"):
            self.assertEqual("true", str(self.action["inputs"][name]["required"]))
        self.assertEqual("false", str(self.action["inputs"]["configuration"]["required"]).lower())
        self.assertEqual(("false", "false"), (str(self.action["inputs"]["console-runner"]["required"]).lower(), self.action["inputs"]["console-runner"]["default"]),
                         "a caller that names no console-runner builds and tests as before")
        tests, console, unknown = self.action["runs"]["steps"]
        command = ('env -u RESOURCE_PATH -u SDK_VERSION -u PROJECT -u CONFIGURATION -u MSBUILD_PROPERTIES -u PYTHON PYTHONPYCACHEPREFIX="$RUNNER_TEMP/repo-pycache" '
                   '"$PYTHON" "$RESOURCE_PATH/dotnet_test.py" --sdk-version "$SDK_VERSION" --project "$PROJECT" '
                   '--configuration="$CONFIGURATION" --msbuild-properties="$MSBUILD_PROPERTIES"')
        self.assertEqual("inputs.console-runner != 'true' && inputs.console-runner != 'false'", unknown["if"], "another value fails the step")
        self.assertIn("exit 2", unknown["run"])
        self.assertNotIn("dotnet_test.py", unknown["run"])
        for run, condition, line in ((tests, "inputs.console-runner == 'false'", command), (console, "inputs.console-runner == 'true'", command + " --console-runner")):
            with self.subTest(condition=condition):
                self.assertEqual(condition, run["if"], "exactly one of the two steps runs")
                self.assertEqual("bash", run["shell"])
                self.assertEqual({"RESOURCE_PATH": "${{ github.action_path }}", "SDK_VERSION": "${{ inputs.sdk-version }}", "PROJECT": "${{ inputs.project }}",
                                  "CONFIGURATION": "${{ inputs.configuration }}",
                                  "MSBUILD_PROPERTIES": "${{ inputs.msbuild-properties }}",
                                  "PYTHON": "${{ runner.os == 'Windows' && 'python' || 'python3' }}"}, run["env"])
                self.assertEqual(line, run["run"])
                self.assertEqual(set(run["env"]), set(re.findall(r" -u ([A-Z_]+)", run["run"])), "MSBuild reads every variable that reaches the build as a property")

    def test_the_step_installs_no_sdk_and_checks_out_nothing(self) -> None:
        for text in ("uses:", "setup-dotnet", "dotnet-version", "checkout"):
            self.assertNotIn(text, self.text)


class NodeTestStepTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text, self.action = read_workflow(REPOSITORY_ROOT / "actions" / "node-test" / "action.yml")

    def test_the_step_runs_its_script_on_the_job_s_python_with_the_command_and_the_working_directory_of_its_inputs(self) -> None:
        self.assertEqual("composite", self.action["runs"]["using"])
        self.assertEqual(["command", "working-directory"], list(self.action["inputs"]))
        for name in ("command", "working-directory"):
            self.assertEqual("true", str(self.action["inputs"][name]["required"]))
        check, test, unknown = self.action["runs"]["steps"]
        for step, command in ((check, "check"), (test, "test")):
            with self.subTest(command=command):
                self.assertEqual(f"inputs.command == '{command}'", step["if"])
                self.assertEqual("bash", step["shell"])
                self.assertEqual({"RESOURCE_PATH": "${{ github.action_path }}", "WORKING_DIRECTORY": "${{ inputs.working-directory }}",
                                  "PYTHON": "${{ runner.os == 'Windows' && 'python' || 'python3' }}"}, step["env"])
                self.assertEqual(f'PYTHONPYCACHEPREFIX="$RUNNER_TEMP/repo-pycache" "$PYTHON" "$RESOURCE_PATH/node_test.py" {command} --working-directory "$WORKING_DIRECTORY"',
                                 step["run"])
        self.assertEqual("inputs.command != 'check' && inputs.command != 'test'", unknown["if"], "another command fails the step")
        self.assertIn("exit 2", unknown["run"])

    def test_the_step_installs_no_node_and_checks_out_nothing(self) -> None:
        for text in ("uses:", "setup-node", "node-version", "checkout"):
            self.assertNotIn(text, self.text)


class ReusableWorkflowCountTests(unittest.TestCase):
    def test_the_pipeline_reaches_no_more_reusable_workflows_than_the_spec_allows(self) -> None:
        reached = reached_reusable_workflows(tracked_workflows(REPOSITORY_ROOT), PIPELINE_PATH)
        self.assertLessEqual(len(reached), ALLOWED_REUSABLE_WORKFLOWS, f"the pipeline reaches {reached}; a shared part is a job with a shared step")
        self.assertEqual([SUITE_JOBS], reached, "the suite jobs, which call no workflow in turn")
        self.assertEqual([], reached_reusable_workflows(tracked_workflows(REPOSITORY_ROOT), SUITE_JOBS))

    def test_no_part_of_the_pipeline_is_a_reusable_workflow_of_its_own(self) -> None:
        workflows = tracked_workflows(REPOSITORY_ROOT)
        jobs = read_workflow(PIPELINE)[1]["jobs"]
        for part in PARTS:
            with self.subTest(part=part):
                self.assertTrue((FRAGMENTS / f"{part}.json").is_file())
                self.assertNotIn(f".github/workflows/{part}.yml", workflows)
                self.assertNotIn("uses", jobs[part])
                self.assertIn("steps", jobs[part])

    def test_a_workflow_that_a_job_calls_is_counted_whether_it_is_local_or_of_another_repository(self) -> None:
        caller = "on: workflow_call\njobs:\n  plan:\n    runs-on: ubuntu-26.04\n    steps:\n      - uses: $/actions/pipeline\n"
        for reference, counted in (("$/.github/workflows/python-test.yml", ".github/workflows/python-test.yml"),
                                   ("./.github/workflows/python-test.yml", ".github/workflows/python-test.yml"),
                                   ("octo-org/shared/.github/workflows/test.yml@v1", "octo-org/shared/.github/workflows/test.yml@v1")):
            with self.subTest(reference=reference):
                workflows = {PIPELINE_PATH: caller + f"  python-test:\n    needs: plan\n    uses: {reference}\n"}
                self.assertEqual([counted], reached_reusable_workflows(workflows, PIPELINE_PATH))
        self.assertEqual([], reached_reusable_workflows({PIPELINE_PATH: caller}, PIPELINE_PATH), "a step that uses an action is no reusable workflow")

    def test_a_workflow_that_a_called_workflow_calls_in_turn_is_counted_once(self) -> None:
        workflows = {
            PIPELINE_PATH: "on: workflow_call\njobs:\n  one:\n    uses: $/.github/workflows/one.yml\n  two:\n    uses: $/.github/workflows/two.yml\n",
            ".github/workflows/one.yml": "on: workflow_call\njobs:\n  inner:\n    uses: $/.github/workflows/two.yml\n",
            ".github/workflows/two.yml": "on: workflow_call\njobs:\n  inner:\n    uses: $/.github/workflows/three.yml\n  back:\n    uses: $/.github/workflows/pipeline.yml\n",
            ".github/workflows/three.yml": "on: workflow_call\njobs:\n  unit:\n    runs-on: ubuntu-26.04\n",
        }
        self.assertEqual([".github/workflows/one.yml", ".github/workflows/two.yml", ".github/workflows/three.yml"],
                         reached_reusable_workflows(workflows, PIPELINE_PATH))


class CataloguePageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.entries = {entry["name"]: entry for entry in json.loads(CATALOGUE.read_text(encoding="utf-8"))["parts"]}
        self.surface = json.loads(SURFACE.read_text(encoding="utf-8"))["paths"]

    def test_each_part_has_a_catalogue_page_that_names_its_shared_steps_and_its_schema_fragment(self) -> None:
        for part, register in PARTS.items():
            shared = register.shared_steps
            with self.subTest(part=part):
                entry = self.entries[part]
                self.assertEqual(sorted(set(shared)), sorted(entry["steps"]))
                self.assertEqual([], entry["workflows"], "a part of the pipeline is no shared workflow")
                self.assertEqual([], entry["required_checks"], "the pipeline's verdict is the one required check")
                self.assertIsNone(entry["consumer_kit"])
                self.assertIn(f"parts.{part}", entry["needs"])
                self.assertIn(f"actions/pipeline/schema/v1/parts/{part}.json", entry["needs"])
                self.assertTrue((FRAGMENTS / f"{part}.json").is_file())

    def test_each_shared_step_of_the_parts_is_on_the_shared_surface(self) -> None:
        for step in sorted({step for entry in PARTS.values() for step in entry.shared_steps}):
            with self.subTest(step=step):
                self.assertIn(step, self.surface)
                self.assertTrue((REPOSITORY_ROOT / step / "action.yml").is_file())

    def test_a_page_names_nothing_that_exists_only_in_this_repository(self) -> None:
        fixtures = [path.removeprefix("tests/fixtures/").rstrip("/") for entry in PARTS.values() for path in entry.paths if path.startswith("tests/fixtures/")]
        owns = ["tests/", *dict.fromkeys(fixtures), "maintaining.md", "docs/agents"]
        for part in PARTS:
            text = json.dumps(self.entries[part])
            for own in owns:
                with self.subTest(part=part, own=own):
                    self.assertNotIn(own, text)

    def test_the_python_test_page_excludes_a_repository_that_uses_the_suite_selection(self) -> None:
        self.assertIn("suite selection", self.entries[PYTHON_TEST]["applies"])


if __name__ == "__main__":
    unittest.main()
