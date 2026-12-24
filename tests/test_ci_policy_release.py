"""Policy of the release workflow and its caller. The workflow isolates consumer code from publication rights
and the updater App key. Publication requires a successful plan and verification of the files it will publish."""

from __future__ import annotations

import json
import re
import unittest

from tests.ci_policy_support import REPOSITORY_ROOT, ci_definition, read_workflow, tracked_files
from tests.test_ci_policy_pipeline import SETUP_ACTIONS, needed, read_class_problems

WORKFLOWS = REPOSITORY_ROOT / ".github" / "workflows"
RELEASE = WORKFLOWS / "release.yml"
RELEASE_STAGE = WORKFLOWS / "release-stage.yml"
RELEASE_VERIFIER = WORKFLOWS / "release-verifier.yml"
PIPELINE = WORKFLOWS / "pipeline.yml"
CALLER = WORKFLOWS / "release-caller.yml"
TEMPLATE = REPOSITORY_ROOT / "actions" / "pipeline" / "consumer-kit" / "release.yml"
PREVIOUS_TEMPLATE = TEMPLATE.parent / "previous" / TEMPLATE.name
PART = "github-release"
NEXUS_PART = "nexus-release"
PLAN, FILES = "plan", "github-release-files"
STAGE, LOCAL, NEXUS = "stage-local-release", "publish-local-release", "nexus-release"
PART_PLAN = f"fromJSON(needs.plan.outputs.plan).parts['{PART}']"
NEXUS_PLAN = f"fromJSON(needs.plan.outputs.plan).parts['{NEXUS_PART}']"
STAGE_PLAN = f"fromJSON(inputs.plan).parts['{PART}']"
HOSTED_RUNS = f"${{{{ {PART_PLAN}.run }}}}"
LOCAL_RUNS = f"${{{{ {PART_PLAN}['local-build'] }}}}"
VERIFIER_CONFIGURED = f"${{{{ {STAGE_PLAN}.verifier != '' }}}}"
PUBLISHING_RIGHTS = {"attestations": "write", "checks": "read", "contents": "write", "id-token": "write"}
LOCAL_RIGHTS = {"checks": "read", "contents": "write"}
APP_KEY = "PUBLICATION_CHECKS_APP_PRIVATE_KEY"
NEXUS_KEY = "NEXUSMODS_API_KEY"
TRANSPORT_KEY = "RELEASE_TRANSPORT_KEY"
LEVELS = {"none": 0, "read": 1, "write": 2}


def steps_of(job: dict) -> list[dict]:
    return job.get("steps") or []


def cache_problems(workflow: dict) -> list[str]:
    """Each way a job of the workflow restores or saves a cache: a cache action, a cache input of another action, or a
    cache mode."""
    problems = [f"the workflow requests cache-mode {workflow['cache-mode']}"] if "cache-mode" in workflow else []
    for name, job in workflow.get("jobs", {}).items():
        if "cache-mode" in job:
            problems.append(f"{name} requests cache-mode {job['cache-mode']}")
        for step in steps_of(job):
            action = str(step.get("uses", "")).split("@", 1)[0]
            if action == "actions/cache" or action.startswith("actions/cache/"):
                problems.append(f"{name} uses {action}")
            problems += [f"{name} sets the input {key} of {action}" for key in (step.get("with") or {}) if "cache" in key.lower()]
    return problems


def secret_problems(text: str, workflow: dict) -> list[str]:
    """A secret outside its declared step, or a token outside its declared step."""
    problems = []
    declarations = workflow["on"]["workflow_call"].get("secrets")
    if declarations != {APP_KEY: {"required": "false"}, NEXUS_KEY: {"required": "false"}}:
        problems.append("the workflow accepts only the optional updater App key and Nexus Mods API key")
    if re.findall(r"\bsecrets\.([\w-]+)", text) != [APP_KEY, NEXUS_KEY]:
        problems.append("the workflow uses only the updater App key and Nexus Mods API key, each once")
    for name, job in workflow.get("jobs", {}).items():
        for index, step in enumerate(steps_of(job)):
            contents = json.dumps(step)
            label = step.get('name') or step.get('uses')
            allowed_app = name == LOCAL and str(step.get("uses", "")).startswith("actions/create-github-app-token@")
            allowed_nexus = name == NEXUS and index == len(steps_of(job)) - 1 and f"secrets.{APP_KEY}" not in contents
            if "secrets." in contents and not (allowed_app or allowed_nexus):
                problems.append(f"{name}: the step {label} holds a secret outside its declared step")
            holds = any(word in contents for word in ("github.token", "GITHUB_TOKEN"))
            if holds and (name == FILES or name in (PART, LOCAL, NEXUS) and index != len(steps_of(job)) - 1):
                problems.append(f"{name}: the step {label} holds the run's token")
    return problems


def reach_problems(caller: dict, release: dict) -> list[str]:
    """Each permission of a job of the release workflow that the caller's one job does not grant."""
    jobs = list(caller.get("jobs", {}).values())
    granted = (jobs[0].get("permissions") or {}) if len(jobs) == 1 else {}
    return [f"the job {name} needs {scope}: {level}, which the caller does not grant" for name, job in release["jobs"].items()
            for scope, level in (job.get("permissions") or {}).items() if LEVELS[str(granted.get(scope, "none"))] < LEVELS[str(level)]]


class WorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text, self.workflow = read_workflow(RELEASE)
        self.jobs = self.workflow["jobs"]

    def test_the_workflow_is_only_called_with_an_optional_tag_and_named_secrets(self) -> None:
        self.assertEqual({"workflow_call"}, set(self.workflow["on"]))
        contract = self.workflow["on"]["workflow_call"]
        self.assertEqual({"type": "string", "required": "false"}, contract["inputs"]["tag"])
        self.assertEqual({APP_KEY: {"required": "false"}, NEXUS_KEY: {"required": "false"}}, contract["secrets"])

    def test_hosted_local_and_nexus_release_jobs_are_separate(self) -> None:
        self.assertEqual({PLAN, FILES, PART, STAGE, LOCAL, NEXUS}, set(self.jobs))
        self.assertEqual([STAGE], [name for name, job in self.jobs.items() if "uses" in job])

    def test_without_a_decision_to_publish_only_the_plan_runs(self) -> None:
        self.assertNotIn("if", self.jobs[PLAN])
        self.assertNotIn("needs", self.jobs[PLAN])
        self.assertEqual({"plan": "${{ steps.plan.outputs.plan || steps.preflight.outputs.plan }}"}, self.jobs[PLAN]["outputs"])
        self.assertEqual(([PLAN], HOSTED_RUNS), (needed(self.jobs[FILES]), self.jobs[FILES]["if"]))
        self.assertEqual(([PLAN, FILES], HOSTED_RUNS), (needed(self.jobs[PART]), self.jobs[PART]["if"]),
                         "both required jobs must succeed before the plan can start the publishing job")
        self.assertEqual(([PLAN], LOCAL_RUNS), (needed(self.jobs[STAGE]), self.jobs[STAGE]["if"]))
        for name in (FILES, PART, STAGE, LOCAL):
            self.assertNotRegex(self.jobs[name]["if"], r"always\(\)|cancelled\(\)|failure\(\)")

    def test_the_plan_decides_before_cloning_and_only_clones_when_a_tag_matches_a_release_part(self) -> None:
        plan = self.jobs[PLAN]
        self.assertEqual({"checks": "read", "contents": "read"}, plan["permissions"])
        preflight, checkout, step = plan["steps"][1], plan["steps"][2], plan["steps"][3]
        self.assertEqual("preflight", preflight["id"])
        self.assertEqual("${{ github.sha }}", preflight["env"]["SHA"])
        self.assertTrue(str(checkout["uses"]).startswith("actions/checkout@"))
        self.assertEqual("${{ steps.preflight.outputs.match == 'true' }}", checkout["if"], "no clone starts for a tag that no release part matches")
        self.assertEqual({"ref": "${{ steps.preflight.outputs.checkout || github.sha }}", "fetch-depth": "0", "persist-credentials": "false"}, checkout["with"])
        self.assertEqual("${{ steps.preflight.outputs.match == 'true' }}", step["if"])
        for stage, command in ((preflight, "preflight"), (step, "plan")):
            self.assertLessEqual({"RESOURCE_PATH": "${{ steps.resources.outputs.path }}", "GITHUB_TOKEN": "${{ github.token }}",
                                  "REF": "${{ github.ref }}", "DEFAULT_BRANCH": "${{ github.event.repository.default_branch || 'main' }}",
                                  "EVENT_NAME": "${{ github.event_name }}", "TAG": "${{ inputs.tag }}"}.items(), stage["env"].items())
            self.assertIn('--event-name "$EVENT_NAME" --dispatch-tag "$TAG"', stage["run"])
            self.assertIn(f'release.py" {command} ', stage["run"])
            self.assertIn('--default-branch "$DEFAULT_BRANCH"', stage["run"])
        self.assertNotIn("continue-on-error", json.dumps(plan), "a tag without a valid signature fails the run")

    def test_the_program_comes_from_the_workflow_s_own_revision(self) -> None:
        jobs = [*self.jobs.values(), *read_workflow(RELEASE_STAGE)[1]["jobs"].values(), *read_workflow(RELEASE_VERIFIER)[1]["jobs"].values()]
        loaded = [step["uses"] for job in jobs for step in steps_of(job) if str(step.get("uses", "")).startswith("$/")]
        self.assertEqual(["$/actions/pipeline"] * 6, loaded)
        self.assertEqual([], [name for name in (FILES,) if any(str(step.get("uses", "")).startswith("$/") for step in steps_of(self.jobs[name]))])


class CacheAndSecretTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text, self.workflow = read_workflow(RELEASE)

    def test_no_job_restores_or_saves_a_cache(self) -> None:
        for text, workflow in ((self.text, self.workflow), read_workflow(RELEASE_STAGE), read_workflow(RELEASE_VERIFIER)):
            self.assertEqual([], cache_problems(workflow))
            self.assertNotIn("cache", text.lower().replace("pycache", ""), "apart from Python's bytecode directory, the workflow names no cache")

    def test_a_job_that_restores_a_cache_is_named(self) -> None:
        jobs = self.workflow["jobs"]
        for change, problem in (
            ({"uses": "actions/cache@" + "a" * 40, "with": {"path": "x", "key": "y"}}, f"{FILES} uses actions/cache"),
            ({"uses": "actions/cache/restore@" + "a" * 40}, f"{FILES} uses actions/cache/restore"),
            ({"uses": "actions/setup-python@" + "a" * 40, "with": {"python-version": "3.14", "cache": "pip"}}, f"{FILES} sets the input cache of actions/setup-python"),
            ({"uses": "actions/setup-dotnet@" + "a" * 40, "with": {"cache-dependency-path": "x"}}, f"{FILES} sets the input cache-dependency-path of actions/setup-dotnet"),
        ):
            with self.subTest(problem=problem):
                changed = {**self.workflow, "jobs": {**jobs, FILES: {**jobs[FILES], "steps": [*jobs[FILES]["steps"], change]}}}
                self.assertEqual([problem], cache_problems(changed))
        self.assertEqual([f"{PART} requests cache-mode write"], cache_problems({**self.workflow, "jobs": {**jobs, PART: {**jobs[PART], "cache-mode": "write"}}}))
        self.assertEqual(["the workflow requests cache-mode read"], cache_problems({**self.workflow, "cache-mode": "read"}))

    def test_only_the_app_token_step_receives_the_private_key(self) -> None:
        self.assertEqual([], secret_problems(self.text, self.workflow))
        steps = self.workflow["jobs"][LOCAL]["steps"]
        app, publish = steps[-2:]
        self.assertTrue(str(app["uses"]).startswith("actions/create-github-app-token@"))
        self.assertEqual({"client-id": "${{ vars.PUBLICATION_CHECKS_APP_CLIENT_ID }}",
                          "private-key": f"${{{{ secrets.{APP_KEY} }}}}",
                          "permission-administration": "read"}, app["with"])
        self.assertEqual("${{ steps.app-token.outputs.token }}", publish["env"]["RELEASE_ADMIN_TOKEN"])
        self.assertEqual("${{ github.token }}", publish["env"]["GITHUB_TOKEN"])
        self.assertEqual(1, self.text.count("steps.app-token.outputs.token"))

    def test_a_secret_or_a_token_in_the_files_job_or_earlier_publishing_step_is_named(self) -> None:
        jobs = self.workflow["jobs"]
        self.assertEqual(["the workflow uses only the updater App key and Nexus Mods API key, each once"],
                         secret_problems(self.text + "          KEY: ${{ secrets.RELEASE_KEY }}\n", self.workflow))
        leaking_secret = {"name": "A step with the App key", "run": "echo key", "env": {"KEY": f"${{{{ secrets.{APP_KEY} }}}}"}}
        changed = {**self.workflow, "jobs": {**jobs, FILES: {**jobs[FILES], "steps": [*jobs[FILES]["steps"], leaking_secret]}}}
        self.assertEqual([f"{FILES}: the step A step with the App key holds a secret outside its declared step"],
                         secret_problems(self.text, changed))
        leaking_nexus = {"name": "A step with Nexus key", "run": "echo key", "env": {"KEY": f"${{{{ secrets.{NEXUS_KEY} }}}}"}}
        changed_nexus = {**self.workflow, "jobs": {**jobs, PART: {**jobs[PART], "steps": [jobs[PART]["steps"][0], leaking_nexus, *jobs[PART]["steps"][1:]]}}}
        self.assertEqual([f"{PART}: the step A step with Nexus key holds a secret outside its declared step"],
                         secret_problems(self.text, changed_nexus))
        leaking = {"name": "A step with the token", "run": "gh api user", "env": {"GH_TOKEN": "${{ github.token }}"}}
        changed = {**self.workflow, "jobs": {**jobs, FILES: {**jobs[FILES], "steps": [*jobs[FILES]["steps"], leaking]}}}
        self.assertEqual([f"{FILES}: the step A step with the token holds the run's token"], secret_problems(self.text, changed))
        first = {**jobs[PART]["steps"][1], "with": {"github-token": "${{ github.token }}"}}
        changed = {**self.workflow, "jobs": {**jobs, PART: {**jobs[PART], "steps": [jobs[PART]["steps"][0], first, *jobs[PART]["steps"][2:]]}}}
        self.assertEqual([f"{PART}: the step actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 holds the run's token"], secret_problems(self.text, changed))


class FilesJobTests(unittest.TestCase):
    """The job that collects the files runs the repository's script, when the part names one, with the limits of the free
    job, at the commit that the verified tag names."""

    def setUp(self) -> None:
        _, self.workflow = read_workflow(RELEASE)
        self.job = self.workflow["jobs"][FILES]
        self.steps = self.job["steps"]

    def test_the_job_has_the_limits_of_the_free_job(self) -> None:
        self.assertEqual([], read_class_problems(FILES, self.job, self.workflow))
        self.assertEqual({"contents": "read"}, self.job["permissions"])

    def test_the_job_runs_on_the_runner_of_the_plan_and_checks_out_the_commit_of_the_verified_tag_without_credentials(self) -> None:
        self.assertEqual(f"${{{{ {PART_PLAN}.runner }}}}", self.job["runs-on"])
        checkout = self.steps[0]
        self.assertTrue(str(checkout["uses"]).startswith("actions/checkout@"))
        self.assertEqual({"ref": f"${{{{ {PART_PLAN}.commit }}}}", "persist-credentials": "false"}, checkout["with"])

    def test_the_job_installs_the_named_setups_as_the_free_job_does(self) -> None:
        free = read_workflow(PIPELINE)[1]["jobs"]["custom"]["steps"][1:-1]
        expected = json.loads(json.dumps(free).replace("parts['custom']", f"parts['{PART}']"))
        self.assertEqual(expected, self.steps[1:1 + len(free)])
        self.assertEqual(sorted(action for action, _ in SETUP_ACTIONS.values()), sorted({str(step["uses"]).split("@", 1)[0] for step in expected}))

    def test_the_script_runs_only_when_the_part_names_one_and_its_path_reaches_the_shell_as_a_value(self) -> None:
        script = self.steps[-3]
        self.assertEqual({"name": "Run the script of the repository that writes the files", "if": f"${{{{ {PART_PLAN}.script != '' }}}}", "shell": "bash",
                          "env": {"SCRIPT": f"${{{{ {PART_PLAN}.script }}}}"}, "run": 'bash -- "$SCRIPT"'}, script)
        readers = [name for name, job in self.workflow["jobs"].items() if re.search(r"parts\['github-release'\]\.(?:config\.)?script", json.dumps(job))]
        self.assertEqual([FILES], readers, "only the job with the limits of the free job reads the script")
        for holder in (self.job, *self.steps):
            self.assertNotIn("continue-on-error", holder)

    def test_the_named_files_leave_the_job_as_one_artifact_that_must_hold_them(self) -> None:
        collect, upload = self.steps[-2], self.steps[-1]
        self.assertEqual({"FILES": f"${{{{ {PART_PLAN}.files }}}}", "COLLECTED": "${{ runner.temp }}/release-files"}, collect["env"])
        self.assertEqual("bash", collect["shell"])
        self.assertIn('mkdir -- "$COLLECTED"\n', collect["run"], "a preexisting staging directory must stop collection")
        self.assertTrue(str(upload["uses"]).startswith("actions/upload-artifact@"))
        self.assertEqual({"name": "release-files", "path": "${{ runner.temp }}/release-files/", "if-no-files-found": "error",
                          "include-hidden-files": f"${{{{ {PART_PLAN}.kind != '' }}}}", "retention-days": "1"}, upload["with"])


class PublishingJobTests(unittest.TestCase):
    """The job that publishes holds the writing rights and runs no code of the repository: it takes the files as an
    artifact, attests them and publishes them with the program of the workflow's own revision."""

    def setUp(self) -> None:
        self.text, self.workflow = read_workflow(RELEASE)
        self.job = self.workflow["jobs"][PART]
        self.steps = self.job["steps"]

    def test_the_hosted_publishing_job_holds_only_the_rights_needed_for_hosted_publication(self) -> None:
        self.assertEqual(PUBLISHING_RIGHTS, self.job["permissions"])
        self.assertEqual({"checks": "read", "contents": "read"}, self.workflow["jobs"][PLAN]["permissions"])
        self.assertEqual({"contents": "read"}, self.workflow["jobs"][FILES]["permissions"])

    def test_the_job_runs_no_code_of_the_repository(self) -> None:
        self.assertEqual(["Load the release program from this workflow revision", "actions/download-artifact", "Attest the build provenance of the files",
                          "Publish the release with the files"], [step.get("name") or str(step["uses"]).split("@", 1)[0] for step in self.steps])
        self.assertEqual("ubuntu-26.04", self.job["runs-on"])
        self.assertEqual([], [step for step in self.steps if str(step.get("uses", "")).startswith("actions/checkout@")])
        self.assertEqual(1, len([step for step in self.steps if "run" in step]))
        self.assertNotIn(".script", json.dumps(self.job))
        self.assertNotIn(".setups", json.dumps(self.job))

    def test_the_files_are_attested_in_a_public_repository_before_they_are_published(self) -> None:
        download, attest, publish = self.steps[1:]
        self.assertEqual({"name": "release-files", "path": "${{ runner.temp }}/release-files"}, download["with"])
        self.assertTrue(str(attest["uses"]).startswith("actions/attest-build-provenance@"))
        self.assertEqual("${{ !github.event.repository.private }}", attest["if"])
        self.assertEqual({"subject-path": "${{ runner.temp }}/release-files/*"}, attest["with"])
        self.assertNotIn("continue-on-error", json.dumps(self.job), "a failed attestation publishes nothing")
        self.assertNotIn("if", publish)

    def test_the_publishing_step_gets_the_plan_and_the_collected_files(self) -> None:
        publish = self.steps[-1]
        self.assertEqual({"RESOURCE_PATH": "${{ steps.resources.outputs.path }}", "GITHUB_TOKEN": "${{ github.token }}", "PLAN": "${{ needs.plan.outputs.plan }}"}, publish["env"])
        self.assertIn("printf '%s' \"$PLAN\" > \"$RUNNER_TEMP/release-plan.json\"", publish["run"])
        self.assertIn('release.py" publish --plan "$RUNNER_TEMP/release-plan.json" --files "$RUNNER_TEMP/release-files" --summary "$GITHUB_STEP_SUMMARY"', publish["run"])

    def test_named_publications_share_one_group_and_legacy_publications_keep_their_ref_group(self) -> None:
        group = f"${{{{ {PART_PLAN}.kind != '' && 'github-release-kinds' || format('github-release-{{0}}', github.ref) }}}}"
        self.assertEqual({"group": group, "cancel-in-progress": "false"}, self.job["concurrency"])
        self.assertEqual({"group": "github-release-kinds", "cancel-in-progress": "false"}, self.workflow["jobs"][LOCAL]["concurrency"])


class LocalBuildJobTests(unittest.TestCase):
    def setUp(self) -> None:
        _, self.workflow = read_workflow(RELEASE)
        self.jobs = self.workflow["jobs"]
        self.stage_text, self.stage_workflow = read_workflow(RELEASE_STAGE)
        self.stage = self.stage_workflow["jobs"]["stage"]
        self.verify_call = self.stage_workflow["jobs"]["verify"]
        self.verifier_text, self.verifier_workflow = read_workflow(RELEASE_VERIFIER)
        self.verifier = self.verifier_workflow["jobs"]["verify"]

    def test_the_consumer_verifier_only_runs_in_its_read_only_job(self) -> None:
        self.assertEqual((["stage"], VERIFIER_CONFIGURED), (needed(self.verify_call), self.verify_call["if"]))
        self.assertEqual("$/.github/workflows/release-verifier.yml", self.verify_call["uses"])
        self.assertEqual({"contents": "read"}, self.verify_call["permissions"])
        self.assertEqual({"contents": "read"}, self.verifier["permissions"])
        decrypt = self.verifier["steps"][2]
        verifier = {**self.verifier, "steps": [step for step in self.verifier["steps"] if step is not decrypt]}
        self.assertEqual([], read_class_problems("verify", verifier, self.verifier_workflow))
        checkout, script = self.verifier["steps"][-2:]
        self.assertTrue(str(checkout["uses"]).startswith("actions/checkout@"))
        self.assertEqual({"ref": "${{ inputs.commit }}", "persist-credentials": "false"}, checkout["with"])
        self.assertEqual({"VERIFIER": "${{ inputs.verifier }}"}, script["env"])
        self.assertEqual('bash -- "$VERIFIER" "$RUNNER_TEMP/release-files"', script["run"])
        self.assertNotIn("if", script)
        self.assertNotIn("continue-on-error", json.dumps((self.verify_call, self.verifier)))
        self.assertEqual({TRANSPORT_KEY: {"required": "true"}}, self.verifier_workflow["on"]["workflow_call"]["secrets"])
        self.assertEqual([TRANSPORT_KEY], re.findall(r"\bsecrets\.([\w-]+)", self.verifier_text))
        self.assertEqual(f"${{{{ secrets.{TRANSPORT_KEY} }}}}", decrypt["env"][TRANSPORT_KEY])
        self.assertNotIn("github.token", self.verifier_text)
        self.assertNotIn("GITHUB_TOKEN", self.verifier_text)

    def test_publication_passes_only_the_trusted_staging_receipt_and_requires_verification_success(self) -> None:
        stage_call, publish = (self.jobs[name] for name in (STAGE, LOCAL))
        self.assertEqual("$/.github/workflows/release-stage.yml", stage_call["uses"])
        self.assertEqual({"plan": "${{ needs.plan.outputs.plan }}"}, stage_call["with"])
        self.assertEqual(LOCAL_RIGHTS, stage_call["permissions"])
        self.assertNotIn("secrets", stage_call)
        self.assertNotIn("secrets", self.stage_workflow["on"]["workflow_call"])
        self.assertEqual({"receipt": {"value": "${{ jobs.stage.outputs.receipt }}"}}, self.stage_workflow["on"]["workflow_call"]["outputs"])
        self.assertEqual("${{ steps.stage.outputs.receipt }}", self.stage["outputs"]["receipt"])
        self.assertNotIn("outputs", self.verify_call)
        self.assertNotIn("outputs", self.verifier_workflow["on"]["workflow_call"])
        self.assertNotIn("outputs", self.verifier)
        self.assertEqual(([PLAN, STAGE], LOCAL_RUNS), (needed(publish), publish["if"]))
        for job in (self.stage, publish):
            self.assertEqual(LOCAL_RIGHTS, job["permissions"])
            checkout = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
            self.assertEqual({"ref": "refs/heads/${{ github.event.repository.default_branch || 'main' }}", "fetch-depth": "0",
                              "persist-credentials": "false"}, checkout["with"])
            self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual([], [step["uses"] for step in publish["steps"] if "artifact@" in step.get("uses", "")])
        self.assertEqual(f"${{{{ needs.{STAGE}.outputs.receipt }}}}", publish["steps"][-1]["env"]["RECEIPT"])
        self.assertIn('--receipt "$RUNNER_TEMP/release-receipt.json"', publish["steps"][-1]["run"])
        self.assertNotIn(APP_KEY, self.stage_text)
        self.assertNotIn(APP_KEY, self.verifier_text)
        self.assertNotIn(NEXUS_KEY, self.stage_text)
        self.assertNotIn(NEXUS_KEY, self.verifier_text)

    def test_only_the_optional_verifier_receives_the_encrypted_artifact_and_key(self) -> None:
        seal, upload = self.stage["steps"][-2:]
        self.assertEqual(VERIFIER_CONFIGURED, seal["if"])
        self.assertEqual(VERIFIER_CONFIGURED, upload["if"])
        self.assertTrue(str(upload["uses"]).startswith("actions/upload-artifact@"))
        self.assertEqual("${{ runner.temp }}/release-files.tar.enc", upload["with"]["path"])
        self.assertEqual("${{ steps.upload.outputs.artifact-id }}", self.stage["outputs"]["artifact-id"])
        self.assertEqual("${{ steps.seal.outputs.archive-sha256 }}", self.stage["outputs"]["archive-sha256"])
        self.assertEqual("${{ steps.seal.outputs.transport-key }}", self.stage["outputs"]["transport-key"])
        self.assertEqual({"commit": f"${{{{ {STAGE_PLAN}.commit }}}}", "verifier": f"${{{{ {STAGE_PLAN}.verifier }}}}",
                          "receipt": "${{ needs.stage.outputs.receipt }}", "artifact-id": "${{ needs.stage.outputs.artifact-id }}",
                          "archive-sha256": "${{ needs.stage.outputs.archive-sha256 }}"}, self.verify_call["with"])
        self.assertEqual({TRANSPORT_KEY: "${{ needs.stage.outputs.transport-key }}"}, self.verify_call["secrets"])
        _, download, decrypt, _, verify = self.verifier["steps"][:-2]
        self.assertTrue(str(download["uses"]).startswith("actions/download-artifact@"))
        self.assertEqual({"artifact-ids": "${{ inputs.artifact-id }}", "path": "${{ runner.temp }}/encrypted-release-files"}, download["with"])
        self.assertEqual("${{ inputs.archive-sha256 }}", decrypt["env"]["ARCHIVE_SHA256"])
        self.assertEqual("${{ inputs.receipt }}", verify["env"]["RECEIPT"])
        self.assertIn('release.py" verify-staged --receipt "$RUNNER_TEMP/release-receipt.json" --files "$RUNNER_TEMP/release-files"', verify["run"])

class NexusReleaseJobTests(unittest.TestCase):
    """The nexus-release job reads published assets with contents: read, checks out nothing, runs no consumer scripts,
    and is the only place NEXUSMODS_API_KEY reaches."""

    def setUp(self) -> None:
        self.text, self.workflow = read_workflow(RELEASE)
        self.job = self.workflow["jobs"][NEXUS]
        self.steps = self.job["steps"]

    def test_permissions_checkout_and_secret_isolation(self) -> None:
        self.assertEqual({"contents": "read"}, self.job["permissions"])
        self.assertEqual("ubuntu-26.04", self.job["runs-on"])
        self.assertEqual(["Load the release program from this workflow revision", "Upload the published release asset to Nexus Mods"],
                         [step.get("name") or str(step["uses"]).split("@", 1)[0] for step in self.steps])
        self.assertEqual([], [step for step in self.steps if str(step.get("uses", "")).startswith("actions/checkout@")])
        self.assertEqual([], [step for step in self.steps if "uses" in step and not str(step["uses"]).startswith(("$/", "actions/"))])
        self.assertNotIn("continue-on-error", json.dumps(self.job))
        upload = self.steps[-1]
        self.assertEqual({
            "RESOURCE_PATH": "${{ steps.resources.outputs.path }}",
            "GITHUB_TOKEN": "${{ github.token }}",
            "NEXUSMODS_API_KEY": f"${{{{ secrets.{NEXUS_KEY} }}}}",
            "PLAN": "${{ needs.plan.outputs.plan }}",
        }, upload["env"])
        self.assertIn('nexus_release.py" upload --plan "$RUNNER_TEMP/release-plan.json" --summary "$GITHUB_STEP_SUMMARY"', upload["run"])
        self.assertEqual({"group": f"${{{{ format('nexus-release-{{0}}', {NEXUS_PLAN}.tag) }}}}", "cancel-in-progress": "false"}, self.job["concurrency"])
        for other_name, other_job in self.workflow["jobs"].items():
            if other_name != NEXUS:
                self.assertNotIn(NEXUS_KEY, json.dumps(other_job))

    def test_job_condition_gates_on_plan_and_publication_outcome(self) -> None:
        self.assertEqual([PLAN, PART, LOCAL], needed(self.job))
        raw = str(self.job["if"]).strip()
        self.assertTrue(raw.startswith("${{") and raw.endswith("}}"))
        expr = raw[3:-2]

        def evaluates(*, cancelled: bool, plan_res: str, gh_res: str, local_res: str, nexus_run: bool, gh_run: bool, local_build: bool) -> bool:
            rendered = (
                expr.replace("cancelled()", "True" if cancelled else "False")
                .replace("needs.plan.result", repr(plan_res))
                .replace("needs.github-release.result", repr(gh_res))
                .replace("needs.publish-local-release.result", repr(local_res))
                .replace(f"{NEXUS_PLAN}.run", str(nexus_run))
                .replace(f"{PART_PLAN}.run", str(gh_run))
                .replace(f"{PART_PLAN}['local-build']", str(local_build))
                .replace("&&", " and ")
                .replace("||", " or ")
                .replace("!", " not ")
            )
            return bool(eval(rendered, {"__builtins__": {}}, {}))

        cases = (
            ("hosted success", False, "success", "success", "skipped", True, True, False, True),
            ("hosted failed", False, "success", "failure", "skipped", True, True, False, False),
            ("hosted skipped after files failure", False, "success", "skipped", "skipped", True, True, False, False),
            ("local success", False, "success", "skipped", "success", True, False, True, True),
            ("local failed", False, "success", "skipped", "failure", True, False, True, False),
            ("local skipped after stage failure", False, "success", "skipped", "skipped", True, False, True, False),
            ("manual hosted retry", False, "success", "skipped", "skipped", True, False, False, True),
            ("nexus disabled", False, "success", "success", "skipped", False, True, False, False),
            ("plan failed", False, "failure", "skipped", "skipped", True, False, False, False),
            ("cancelled", True, "success", "success", "skipped", True, True, False, False),
        )
        for label, cancelled, plan_res, gh_res, local_res, nexus_run, gh_run, local_build, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(expected, evaluates(cancelled=cancelled, plan_res=plan_res, gh_res=gh_res, local_res=local_res,
                                                     nexus_run=nexus_run, gh_run=gh_run, local_build=local_build))


class CallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text, self.caller = read_workflow(CALLER)
        self.template = TEMPLATE.read_text(encoding="utf-8")
        self.release = read_workflow(RELEASE)[1]

    def test_this_repository_s_caller_differs_from_the_template_only_in_the_local_path(self) -> None:
        self.assertEqual(self.text, self.template.replace("CrankyAnt/SharedWorkflows/.github/workflows/release.yml@v1", "$/.github/workflows/release.yml"))
        for word in ("@v1", "run:", "pull_request_target"):
            self.assertNotIn(word, self.text)

    def test_the_template_and_this_repository_s_caller_let_every_job_of_the_release_workflow_start(self) -> None:
        previous = PREVIOUS_TEMPLATE.read_text(encoding="utf-8")
        for label, text in (("template", self.template), ("caller", self.text), ("previous template", previous)):
            with self.subTest(version=label):
                caller = ci_definition().read_yaml(text, label)
                self.assertEqual([], reach_problems(caller, self.release))
                self.assertEqual(PUBLISHING_RIGHTS, caller["jobs"]["release"]["permissions"], "the caller grants what the release workflow needs")

    def test_a_caller_that_keeps_a_job_from_starting_is_named(self) -> None:
        older = ci_definition().read_yaml(self.template.replace("      id-token: write\n", ""), "an invented older version")
        self.assertEqual([f"the job {PART} needs id-token: write, which the caller does not grant"], reach_problems(older, self.release))
        reading = ci_definition().read_yaml(self.template.replace("      contents: write\n", "      contents: read\n"), "an invented older version")
        self.assertEqual([f"the job {job} needs contents: write, which the caller does not grant" for job in (PART, STAGE, LOCAL)],
                         reach_problems(reading, self.release))

    def test_no_other_workflow_of_this_repository_calls_the_release_workflow(self) -> None:
        callers = [path for path in sorted(tracked_files(REPOSITORY_ROOT, [".github/workflows"]))
                   if "workflows/release.yml" in (REPOSITORY_ROOT / path).read_text(encoding="utf-8")]
        self.assertEqual([".github/workflows/release-caller.yml"], callers)


if __name__ == "__main__":
    unittest.main()
