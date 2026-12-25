"""Policy checks over the full recording, a part of the automation workflow: its two-weekly gate, its call of the suite
jobs in the full-recording mode, and the closing job that joins the results and proposes the list changes through the
updater App, as a pull request that merges itself. The contract of the suite jobs is tests/test_ci_policy_suite_jobs.py."""

from __future__ import annotations

import re
import unittest

from tests.ci_policy_support import REPOSITORY_ROOT, action_pin_pattern, condition_holds, read_workflow

WORKFLOWS = REPOSITORY_ROOT / ".github" / "workflows"
FULL_RECORDING = WORKFLOWS / "automation.yml"
CALLER = WORKFLOWS / "automation-caller.yml"
PART = "full-recording"
JOBS, CLOSE = "full-recording-jobs", "full-recording-close"
APPLY_STEP = "Join the results, apply the removals and write the duration estimates"
ON_DEFAULT_BRANCH = "github.ref_name == github.event.repository.default_branch"
VERIFY_TOKEN = {"description": "For full-recording, mint the token of the updater App even without a change to propose, to verify its private key",
                "required": "false", "type": "boolean", "default": "false"}
SUITES = "${{ needs.full-recording.outputs.suites }}"
PLANNED = "fromJSON(needs.plan.outputs.plan).parts['full-recording']"


def step_index(steps: list[dict], text: str) -> int:
    return next(index for index, step in enumerate(steps) if text in str(step.get("run", "")))


def named(steps: list[dict], name: str) -> dict:
    return next(step for step in steps if step.get("name") == name)


class FullRecordingWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text, self.workflow = read_workflow(FULL_RECORDING)
        self.jobs = {name: job for name, job in self.workflow["jobs"].items() if name.startswith(PART)}

    def test_it_runs_on_the_caller_s_weekly_schedule_and_by_hand_and_no_closing_job_cancels_another(self) -> None:
        _, caller = read_workflow(CALLER)
        self.assertEqual([{"cron": "17 3 * * 1"}], caller["on"]["schedule"])
        self.assertEqual(VERIFY_TOKEN, caller["on"]["workflow_dispatch"]["inputs"]["verify-token"])
        self.assertEqual(f"${{{{ (github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && github.event.inputs.part == 'full-recording')) "
                         f"&& {PLANNED}.run }}}}", self.jobs[PART]["if"])
        self.assertEqual({"group": "${{ github.workflow }}-full-recording-${{ github.ref }}", "cancel-in-progress": "false"}, self.jobs[CLOSE]["concurrency"])

    def test_the_schedule_records_every_two_weeks_in_the_plan_so_full_recording_starts_only_with_work(self) -> None:
        plan = self.jobs[PART]
        self.assertNotIn("week", [step.get("id") for step in plan["steps"]], "week parity is decided in the plan job, not by starting full-recording")
        self.assertNotIn("run", plan["outputs"])
        self.assertNotIn("if", self.jobs[JOBS], "full-recording-jobs runs whenever full-recording succeeds")
        self.assertEqual("${{ !cancelled() && needs.full-recording.result == 'success' }}", self.jobs[CLOSE]["if"])

    def test_the_plan_shards_every_entry_file_with_the_full_mode_of_select(self) -> None:
        steps = self.jobs[PART]["steps"]
        select = steps[step_index(steps, "suite_selection.py")]
        self.assertEqual("select", select["id"])
        self.assertEqual("$/actions/suite-selection", next(step for step in steps if step.get("id") == "selection")["uses"])
        self.assertEqual('python3 "$SELECTION/suite_selection.py" select --root . --suites "$SUITES" --full "$@" '
                         '--json-output "$GITHUB_OUTPUT" --summary "$GITHUB_STEP_SUMMARY"', select["run"].splitlines()[-1].strip())
        self.assertIn('export PYTHONPYCACHEPREFIX="$RUNNER_TEMP/repo-pycache"\n', select["run"])
        self.assertIn('pinned="$(python3 "$SELECTION/../pipeline/plan.py" setting --part suite-selection --setting pinned-tools)"\n', select["run"],
                      "the full recording gives the pinned tools that the suite selection's configuration names")
        self.assertIn('for tool in $pinned; do set -- "$@" --pinned-tool "$tool" --pins "$SELECTION/../repository-hygiene/pins.json"; done\n',
                      select["run"])
        self.assertEqual({"SELECTION": "${{ steps.selection.outputs.path }}", "SUITES": f"${{{{ {PLANNED}.config.suites }}}}"}, select["env"])
        self.assertEqual({"suites": f"${{{{ {PLANNED}.config.suites }}}}",
                          "validation-workflow": f"${{{{ {PLANNED}.config.validation-workflow }}}}",
                          "shards": "${{ steps.select.outputs.shards }}", "windows": "${{ steps.select.outputs.windows }}",
                          "jobs": "${{ steps.select.outputs.jobs }}",
                          "shared-digests": "${{ steps.digest.outputs.shared-digests }}"}, self.jobs[PART]["outputs"])

    def test_job_order_and_runner_labels(self) -> None:
        self.assertEqual([PART, JOBS, CLOSE], list(self.jobs))
        self.assertEqual("plan", self.jobs[PART]["needs"])
        self.assertEqual(PART, self.jobs[JOBS]["needs"])
        self.assertEqual(f"[{PART}, {JOBS}]", self.jobs[CLOSE]["needs"])
        self.assertEqual({PART: "ubuntu-26.04", CLOSE: "ubuntu-slim"}, {name: job["runs-on"] for name, job in self.jobs.items() if "runs-on" in job})
        self.assertNotIn("runs-on", self.jobs[JOBS], "the suite jobs take their runner labels from the suite list")

    def test_every_job_holds_contents_read_and_no_checkout_persists_credentials(self) -> None:
        self.assertIn("\npermissions: {}\n\n", self.text)
        for name, job in self.jobs.items():
            with self.subTest(job=name):
                self.assertEqual({"contents": "read"}, job["permissions"])
                if name == JOBS:
                    continue
                checkouts = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
                self.assertEqual(1, len(checkouts))
                self.assertEqual("false", checkouts[0]["with"]["persist-credentials"])
                if name == CLOSE:
                    self.assertEqual(f"${{{{ {ON_DEFAULT_BRANCH} && github.event.repository.default_branch || '' }}}}", checkouts[0]["with"]["ref"],
                                     "on the default branch close applies to its tip, elsewhere to the run's own commit")
                else:
                    self.assertNotIn("ref", checkouts[0]["with"], "every recording job records the run's own commit")

    def test_the_actions_are_pinned_and_the_recording_step_is_used_by_local_path(self) -> None:
        text = self.text[self.text.index(f"\n  {PART}:\n"):]
        external = sorted({uses.split("@")[0] for uses in re.findall(r"(?m)^\s*(?:- )?uses: ([^$\s]\S*)", text)})
        self.assertEqual(["actions/cache/restore", "actions/cache/save", "actions/checkout", "actions/create-github-app-token", "actions/download-artifact", "actions/upload-artifact"], external)
        for action in external:
            pinned = len(re.findall(action_pin_pattern(action).replace(r"^[ \t]*- uses: ", r"^[ \t]*(?:- )?uses: "), text))
            self.assertEqual(text.count(f"uses: {action}@"), pinned, f"every use of {action} is pinned to a SHA with its version")
        self.assertEqual([], re.findall(r"uses: \./", self.text))


def storing_steps_that_run(steps: list[dict], *, branch: str = "main", found: str = "record", stored: str = "true", failing: str = "") -> list[str]:
    """The ids of the storing steps that run, or the name of the report, when the step ``failing`` fails."""
    values = {f"steps.{step['id']}.outcome": "skipped" for step in steps if "id" in step}
    values |= {"github.ref_name": branch, "github.event.repository.default_branch": "main",
               "steps.default-record.outputs.cache-matched-key": "", "steps.store.outputs.stored": ""}
    ran = []
    for step in steps:
        if not condition_holds(step["if"], values):
            continue
        key = step.get("id") or step["name"]
        ran.append(key)
        values[f"steps.{key}.outcome"] = "failure" if key == failing else "success"
        if key == "default-record" and key != failing:
            values["steps.default-record.outputs.cache-matched-key"] = found
        if key == "store" and key != failing:
            values["steps.store.outputs.stored"] = stored
    return ran


class StoredPassesTests(unittest.TestCase):
    """The steps of the closing job that add the recording's passes to the default-branch record."""

    REPORT = "Report that the passes of the recording could not be stored"
    STORING = ["same-digests", "default-record", "earlier-passes", "store", "cache-record", "cached-record"]

    def setUp(self) -> None:
        self.jobs = read_workflow(FULL_RECORDING)[1]["jobs"]
        steps = self.jobs[CLOSE]["steps"]
        first = next(index for index, step in enumerate(steps) if step.get("id") == self.STORING[0])
        self.steps = steps[first:steps.index(named(steps, APPLY_STEP))]
        self.by_id = {step["id"]: step for step in self.steps if "id" in step}

    def test_only_a_recording_on_the_default_branch_with_a_record_to_add_to_stores_its_passes(self) -> None:
        for case, state, expected in (
            ("the default branch", {}, self.STORING),
            ("another branch", {"branch": "topic"}, []),
            ("no default-branch record", {"found": ""}, self.STORING[:2]),
            ("no pass to add", {"stored": "false"}, self.STORING[:4]),
        ):
            with self.subTest(case=case):
                self.assertEqual(expected, storing_steps_that_run(self.steps, **state))

    def test_a_storing_step_that_fails_is_reported_and_leaves_the_recording_as_it_was(self) -> None:
        digest = next(step for step in self.jobs[PART]["steps"] if step.get("id") == "digest")
        for step in (digest, *self.steps):
            with self.subTest(step=step["name"]):
                self.assertEqual(("true", "1"), (step["continue-on-error"], step["timeout-minutes"]))
        for index, failing in enumerate(self.STORING):
            with self.subTest(failing=failing):
                self.assertEqual([*self.STORING[:index + 1], self.REPORT], storing_steps_that_run(self.steps, failing=failing))

    def test_the_passes_are_stored_under_the_entry_they_were_added_to_and_the_plan_restores_them_only_with_it(self) -> None:
        matched = "full-recording-passes-${{ steps.default-record.outputs.cache-matched-key }}-"
        plan = {step["id"]: step for step in read_workflow(WORKFLOWS / "pipeline.yml")[1]["jobs"]["plan"]["steps"] if "id" in step}
        plan_steps = read_workflow(WORKFLOWS / "pipeline.yml")[1]["jobs"]["plan"]["steps"]
        with_passes = named(plan_steps, "Restore that record with the passes of a full recording")
        self.assertEqual(plan_steps.index(plan["default-record"]) + 1, plan_steps.index(with_passes))
        self.assertEqual("steps.default-record.outputs.cache-matched-key != ''", with_passes["if"])
        for newest, passes in ((plan["default-record"], with_passes), (self.by_id["default-record"], self.by_id["earlier-passes"])):
            self.assertEqual("default-branch-record-", newest["with"]["restore-keys"])
            self.assertEqual(matched, passes["with"]["restore-keys"])
            self.assertEqual(newest["with"]["path"], passes["with"]["path"])
        saved = self.by_id["cache-record"]["with"]
        self.assertEqual({"path": plan["default-record"]["with"]["path"], "key": matched + "${{ github.run_id }}-${{ github.run_attempt }}"}, saved)
        self.assertEqual({**saved, "lookup-only": "true", "fail-on-cache-miss": "true"}, self.by_id["cached-record"]["with"])

    def test_the_passes_are_keyed_with_the_digests_that_the_recording_started_with_and_only_when_none_moved(self) -> None:
        digests = "${{ needs.full-recording.outputs.shared-digests }}"
        self.assertEqual(digests, self.by_id["same-digests"]["env"]["DIGESTS"])
        self.assertIn('digests.py" --expect "$DIGESTS"', self.by_id["same-digests"]["run"])
        self.assertEqual((digests, "${{ github.sha }}"), tuple(self.by_id["store"]["env"][name] for name in ("DIGESTS", "RECORDED")))


class ClosingJobTests(unittest.TestCase):
    def setUp(self) -> None:
        text, workflow = read_workflow(FULL_RECORDING)
        self.text = text[text.index(f"\n  {CLOSE}:\n"):]
        self.job = workflow["jobs"][CLOSE]
        self.steps = self.job["steps"]

    def test_it_joins_every_result_applies_it_and_uploads_the_joined_result(self) -> None:
        download = next(step for step in self.steps if str(step.get("uses", "")).startswith("actions/download-artifact@"))
        self.assertEqual({"pattern": "full-recording-*", "path": "${{ runner.temp }}/full-recording"}, download["with"])
        apply = named(self.steps, APPLY_STEP)
        # One downloaded artifact lands directly in the download folder, several each in a folder named after it.
        self.assertIn("shopt -s globstar nullglob\n", apply["run"])
        self.assertEqual({"SUITES": SUITES}, self.job["env"])
        self.assertIn('files=("$RUNNER_TEMP"/full-recording/**/full-recording.json)', apply["run"])
        self.assertIn('python3 "$RECORDING/recording.py" apply --suites "$SUITES" "${expected[@]}" "$@" --summary "$GITHUB_STEP_SUMMARY" --github-output "$GITHUB_OUTPUT" "${files[@]}"',
                      apply["run"])
        upload = next(step for step in self.steps if str(step.get("uses", "")).startswith("actions/upload-artifact@"))
        self.assertLess(self.steps.index(apply), self.steps.index(upload))
        self.assertEqual("full-recording-joined", upload["with"]["name"])
        self.assertEqual(SUITES + "\n${{ runner.temp }}/full-recording-report.md", upload["with"]["path"])

    def test_only_a_run_on_the_default_branch_with_changes_proposes_and_only_the_suite_list_may_change(self) -> None:
        upload = next(step for step in self.steps if str(step.get("uses", "")).startswith("actions/upload-artifact@"))
        proposing = self.steps[self.steps.index(upload) + 1:]
        self.assertTrue(proposing)
        for step in proposing:
            if step.get("id") in ("stopped", "app-token", "verified"):
                continue
            if step.get("id") == "auto-merge":
                self.assertEqual(f"steps.changes.outputs.changed == 'true' && steps.apply.outputs.unreasoned-whole-tree != 'true' && {ON_DEFAULT_BRANCH}",
                                 step["if"], step.get("name"))
                continue
            self.assertEqual(f"steps.changes.outputs.changed == 'true' && {ON_DEFAULT_BRANCH}", step["if"], step.get("name"))
        changes = named(self.steps, "Check the changed files")
        self.assertIn('if [ "$path" != "$SUITES" ]; then echo "Unexpected changed file: $path" >&2; exit 1; fi', changes["run"])
        self.assertIn('git add -- "$SUITES"', named(self.steps, "Commit the recorded lists")["run"])

    def test_the_pull_request_is_made_by_the_updater_app_with_contents_and_pull_requests_write(self) -> None:
        token = next(step for step in self.steps if str(step.get("uses", "")).startswith("actions/create-github-app-token@"))
        self.assertEqual({"client-id": "${{ vars.PUBLICATION_CHECKS_APP_CLIENT_ID }}",
                          "private-key": "${{ secrets.PUBLICATION_CHECKS_APP_PRIVATE_KEY }}",
                          "permission-contents": "write", "permission-pull-requests": "write"}, token["with"])
        self.assertEqual("app-token", token["id"])
        push = named(self.steps, "Push the review branch")
        pull_request = named(self.steps, "Create or update the review pull request")
        for step in (push, pull_request):
            self.assertEqual("${{ steps.app-token.outputs.token }}", step["env"]["GH_TOKEN"])
        self.assertIn('branch="chore/update-recorded-lists"', push["run"])
        self.assertIn('--force-with-lease="refs/heads/$branch:$remote_tip"', push["run"])
        self.assertIn('gh pr create --repo "$GITHUB_REPOSITORY" --base "$DEFAULT_BRANCH" --head "$branch"', pull_request["run"])
        self.assertIn('--body-file "$RUNNER_TEMP/full-recording-report.md"', pull_request["run"])
        self.assertNotIn("github.token", self.text, "no step pushes or opens the pull request with the workflow token")
        scan = named(self.steps, "Scan the commit before pushing")
        self.assertLess(self.steps.index(scan), self.steps.index(push))
        install = named(self.steps, "Install the pinned Gitleaks")
        self.assertEqual("$/actions/repository-hygiene", next(step for step in self.steps if step.get("id") == "hygiene")["uses"])
        self.assertIn('python3 "$HYGIENE/install_tools.py" --pins "$HYGIENE/pins.json" --platform linux-x64 --tool gitleaks', install["run"])

    def test_the_pull_request_is_asked_to_merge_itself_once_its_required_checks_have_passed(self) -> None:
        pull_request = named(self.steps, "Create or update the review pull request")
        auto_merge = self.steps[self.steps.index(pull_request) + 1]
        self.assertEqual("auto-merge", auto_merge["id"])
        self.assertEqual(f"steps.changes.outputs.changed == 'true' && steps.apply.outputs.unreasoned-whole-tree != 'true' && {ON_DEFAULT_BRANCH}",
                         auto_merge["if"])
        self.assertEqual({"GH_TOKEN": "${{ steps.app-token.outputs.token }}"}, auto_merge["env"])
        self.assertIn('gh pr merge "chore/update-recorded-lists" --repo "$GITHUB_REPOSITORY" --auto --squash --match-head-commit "$(git rev-parse HEAD)"',
                      auto_merge["run"])

    def test_a_run_by_hand_that_asks_for_the_token_verification_mints_the_token_without_a_change(self) -> None:
        token = next(step for step in self.steps if step.get("id") == "app-token")
        self.assertEqual(f"(steps.changes.outputs.changed == 'true' || github.event.inputs.verify-token == 'true') && {ON_DEFAULT_BRANCH}", token["if"])
        verified = next(step for step in self.steps if step.get("id") == "verified")
        self.assertEqual(self.steps.index(token) + 1, self.steps.index(verified))
        self.assertEqual(f"${{{{ !cancelled() && github.event.inputs.verify-token == 'true' && {ON_DEFAULT_BRANCH} }}}}", verified["if"])
        self.assertEqual("${{ steps.app-token.outcome }}", verified["env"]["OUTCOME"])
        self.assertIn('if [ "$OUTCOME" = success ]; then', verified["run"])
        self.assertIn('elif [ "$OUTCOME" = failure ]; then', verified["run"])
        self.assertIn('>> "$GITHUB_STEP_SUMMARY"', verified["run"])
        # Every step that commits, pushes or opens the pull request still needs a change.
        for name in ("Configure the GitHub App identity", "Commit the recorded lists", "Push the review branch", "Create or update the review pull request"):
            self.assertTrue(named(self.steps, name)["if"].startswith("steps.changes.outputs.changed == 'true' && "), name)

    def test_on_a_moved_default_branch_apply_keeps_the_lists_of_the_entry_files_the_change_selects(self) -> None:
        apply = named(self.steps, APPLY_STEP)
        selection = next(step for step in self.steps if step.get("id") == "selection")
        self.assertEqual("$/actions/suite-selection", selection["uses"])
        self.assertLess(self.steps.index(selection), self.steps.index(apply))
        self.assertEqual({"RECORDING": "${{ steps.recording.outputs.path }}", "SELECTION": "${{ steps.selection.outputs.path }}",
                          "RECORDED": "${{ github.sha }}", "VALIDATION_WORKFLOW": "${{ needs.full-recording.outputs.validation-workflow }}",
                          "SHARDS": "${{ needs.full-recording.outputs.shards }}", "WINDOWS": "${{ needs.full-recording.outputs.windows }}",
                          "REPORT": "${{ runner.temp }}/full-recording-report.md"}, apply["env"])
        self.assertIn('if [ "$head" != "$RECORDED" ]; then', apply["run"])
        self.assertIn('python3 "$SELECTION/suite_selection.py" select --root . --suites "$SUITES" --base "$RECORDED" --head "$head" '
                      '--compare direct --workflow "$VALIDATION_WORKFLOW" "$@" --json-output "$RUNNER_TEMP/moved-selection.txt"', apply["run"])
        self.assertIn('python3 "$SELECTION/../pipeline/plan.py" setting --part suite-selection --setting pinned-tools)" || return\n'
                      '    set --\n'
                      '    for tool in $pinned; do set -- "$@" --pinned-tool "$tool" --pins "$SELECTION/../repository-hygiene/pins.json"; done\n',
                      apply["run"], "the selection of the moved branch knows the pinned tools as the selection of a pull request does")
        self.assertIn("  if select_moved; then\n", apply["run"], "a setting or a selection that fails keeps every stored read")
        self.assertIn('set -- --keep-lists "$RUNNER_TEMP/moved-selection.txt"', apply["run"])
        self.assertIn("set -- --keep-all-lists", apply["run"])

    def test_a_failing_app_step_stops_the_run_and_names_the_question_to_the_user(self) -> None:
        stopped = next(step for step in self.steps if step.get("id") == "stopped")
        self.assertEqual("${{ failure() && (steps.app-token.outcome == 'failure' || steps.push.outcome == 'failure' "
                         "|| steps.pull-request.outcome == 'failure' || steps.auto-merge.outcome == 'failure') }}", stopped["if"])
        self.assertIn("Any App or repository setting is a question to the user", stopped["run"])
        self.assertIn("exit 1", stopped["run"])


if __name__ == "__main__":
    unittest.main()
