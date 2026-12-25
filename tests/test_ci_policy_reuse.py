"""Policy checks over the push lookup and the cache steps that store and reuse passed results."""

from __future__ import annotations

import fnmatch
import json
import re
import unittest
from pathlib import Path

from tests import temporary_support
from tests.ci_policy_support import REPOSITORY_ROOT, condition_holds, expression_value, hygiene_check_steps, passed_list_steps, read_workflow
from tests.suite_selection_reuse_support import reuse

WORKFLOWS = REPOSITORY_ROOT / ".github" / "workflows"
PREFIX = "suite-results-${{ github.event.pull_request.number }}-run-"
DEFAULT_BRANCH_ONLY = (
    "(github.event_name == 'repository_dispatch'"
    " || (github.event_name == 'push' && github.ref_type == 'branch'"
    " && github.ref_name == github.event.repository.default_branch))"
)
LISTED = (
    "${{ !cancelled() && ((github.event_name == 'pull_request' && (steps.check.outcome == 'success' || steps.check.outputs.additions != ''))"
    f" || ({DEFAULT_BRANCH_ONLY} && steps.check.outcome == 'success')) }}}}"
)
KEPT = "${{ !cancelled() && github.event_name == 'pull_request' && steps.check.outputs.additions != '' }}"
DISPATCH_CHECK = "Check that the dispatched commit is on the default branch"
DISPATCH_IF = "github.event_name == 'repository_dispatch' && github.event.client_payload.sha"
UPLOADED = (
    "${{ !cancelled() && ((github.event_name == 'pull_request' && (steps.check.outcome == 'success' || steps.keep.outcome == 'success'))"
    f" || ({DEFAULT_BRANCH_ONLY} && steps.check.outcome == 'success')) }}}}"
)
DEFAULT_RECORD_SAVE_WITH = {
    "path": "${{ runner.temp }}/default-branch-record/record.json",
    "key": "default-branch-record-${{ github.run_id }}-${{ github.run_attempt }}",
}
MARKER_SAVE_IF = (
    "${{ !cancelled() && steps.install-gitleaks.outcome == 'success'"
    " && steps.gitleaks.outputs.recorded-marker == 'true'"
    f" && {DEFAULT_BRANCH_ONLY} }}}}"
)
MARKER_SAVE_WITH = {
    "path": "${{ runner.temp }}/gitleaks-marker/marker.json",
    "key": "gitleaks-marker-${{ github.run_id }}-${{ github.run_attempt }}",
}


def steps_of(workflow: dict, job: str) -> list[dict]:
    return workflow["jobs"][job]["steps"]


DECISION = "Decide the verdict from the plan and the results of the parts"
TEXT_ONLY = "Record that only the pull request text checks failed"
FAILURE_REPORT = "Report that the passed results could not be stored"


def storing_steps_that_run(steps: list[dict], record: str, *, verdict: str = "success", suite_jobs: str = "success", reads_record: str = "true",
                           additions: str = "", failing: str = "") -> list[str]:
    """The ids, or names, of the steps after the decision that run in a run that was not cancelled, whose ``RECORD`` is
    ``record`` and whose step ``failing`` fails."""
    decision = next(index for index, step in enumerate(steps) if step.get("id") == "verdict")
    values = {f"steps.{step['id']}.outcome": "skipped" for step in steps if "id" in step}
    values |= {"env.RECORD": record, "needs.suite-selection-jobs.result": suite_jobs, "needs.plan.outputs.reads-record": reads_record, "steps.verdict.outcome": verdict,
               "steps.additions.outputs.found": additions, "steps.store.outputs.stored": "", "steps.store-default.outputs.stored": ""}
    ran = []
    for step in steps[decision + 1:]:
        if step["name"] == TEXT_ONLY or not condition_holds(step["if"], values):
            continue
        key = step.get("id") or step["name"]
        ran.append(key)
        values[f"steps.{key}.outcome"] = "failure" if key == failing else "success"
        if key in ("store", "store-default") and key != failing:
            values[f"steps.{key}.outputs.stored"] = "true"
    return ran


class SelectionStepTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text, workflow = read_workflow(WORKFLOWS / "pipeline.yml")
        self.steps = steps_of(workflow, "plan")
        self.outputs = workflow["jobs"]["plan"]["outputs"]

    def test_the_dispatch_check_follows_the_checkout_and_the_push_lookup_starts_a_dispatch_run_from_its_payload(self) -> None:
        checkout_index = next(index for index, step in enumerate(self.steps) if str(step.get("uses", "")).startswith("actions/checkout@"))
        check = self.steps[checkout_index + 1]
        self.assertEqual(DISPATCH_CHECK, check["name"])
        self.assertEqual("github.event_name == 'repository_dispatch'", check["if"])
        self.assertIn('suite_selection.py" check-dispatch --root . --sha "$PAYLOAD" --branch "$BRANCH"', check["run"])
        restore_default = next(step for step in self.steps if step.get("name") == "Restore the default-branch record")
        self.assertTrue(restore_default["uses"].startswith("actions/cache/restore@"))
        lookup = next(step for step in self.steps if step.get("name") == "Look up the tested tree of the pushed commit's pull request")
        self.assertIn('suite_selection.py" lookup --root . --sha "$SHA"', lookup["run"])
        self.assertIn('--branch "$BRANCH" --run-id "$RUN_ID"', lookup["run"])
        self.assertNotIn("default-branch-record", lookup["run"], "an evicted record changes no last passed commit")
        self.assertEqual("${{ github.event.repository.default_branch }}", lookup["env"]["BRANCH"])
        self.assertEqual("${{ github.run_id }}", lookup["env"]["RUN_ID"])
        self.assertEqual("github.event_name == 'push' || github.event_name == 'repository_dispatch'", lookup["if"])
        self.assertEqual("${{ github.event_name == 'repository_dispatch' && github.event.client_payload.sha || github.sha }}", lookup["env"]["SHA"])
        self.assertEqual("${{ github.run_attempt }}", lookup["env"]["RUN_ATTEMPT"])
        select = next(step for step in self.steps if step.get("id") == "select")
        # The record of the run that tested the landing goes from the lookup to the selection, and its digests' comparison
        # starts from the last passed commit that the lookup names.
        record = '"$RUNNER_TEMP/pull-request-record/record.json"'
        self.assertIn(f"--pull-request-record {record}", lookup["run"])
        self.assertIn(f'--lookup "$RUNNER_TEMP/push-lookup.json" --results {record} ', select["run"])
        shared = next(step for step in self.steps if step.get("name") == "Look up the shared CI digests of the default branch")
        self.assertIn(f'--lookup "$RUNNER_TEMP/push-lookup.json" --pull-request-record {record}', shared["run"])
        self.assertEqual("${{ github.token }}", shared["env"]["GITHUB_TOKEN"])

    def test_plan_makes_read_only_cache_lookups_for_default_branch_and_pull_request_records_and_writes_tested_state(self) -> None:
        restores = [step for step in self.steps if str(step.get("uses", "")).startswith("actions/cache/")]
        self.assertTrue(all(step["uses"].startswith("actions/cache/restore@") for step in restores), "plan only reads the stores")
        default_restore = next(step for step in restores if step["with"]["restore-keys"] == "default-branch-record-")
        pr_restore = next(step for step in restores if step["with"]["restore-keys"] == PREFIX)
        self.assertEqual("${{ runner.temp }}/default-branch-record/record.json", default_restore["with"]["path"])
        self.assertTrue(pr_restore["with"]["key"].startswith(PREFIX))
        self.assertEqual("${{ runner.temp }}/suite-results/record.json", pr_restore["with"]["path"])
        select = next(step for step in self.steps if step.get("id") == "select")
        script = select["run"]
        self.assertIn('--results "$RUNNER_TEMP/suite-results/record.json" --default-record "$RUNNER_TEMP/default-branch-record/record.json" --run-attempt "$RUN_ATTEMPT"', script)
        write_state = next(step for step in self.steps if step.get("name") == "Record the tested state of the pull request")
        upload_state = next(step for step in self.steps if step.get("name") == "Upload the tested state of the pull request")
        self.assertIn("github.event_name == 'pull_request'", write_state["if"])
        self.assertIn("edited", write_state["if"])
        self.assertIn("github.event_name == 'pull_request'", upload_state["if"])
        self.assertIn("edited", upload_state["if"])
        self.assertTrue(upload_state["uses"].startswith("actions/upload-artifact@"))
        self.assertEqual("tested-state", upload_state["with"]["name"])

    def test_the_plan_of_the_parts_reads_both_records_and_hands_on_its_keys_and_passes(self) -> None:
        plan = next(step for step in self.steps if step.get("id") == "plan")
        self.assertIn('--lookup "$RUNNER_TEMP/push-lookup.json" --results "$RUNNER_TEMP/pull-request-record/record.json"', plan["run"])
        self.assertIn('--compare "$COMPARE" --results "$RUNNER_TEMP/suite-results/record.json"', plan["run"])
        self.assertIn('--default-record "$RUNNER_TEMP/default-branch-record/record.json" --run-attempt "$RUN_ATTEMPT"', plan["run"])
        self.assertEqual("${{ github.run_attempt }}", plan["env"]["RUN_ATTEMPT"])
        restore = next(step for step in self.steps if step.get("name") == "Restore the passed results of the pull request")
        self.assertIn("github.run_attempt == 1 && steps.initial-plan.outputs.reads-record == 'true'", restore["if"])
        for output in ("part-keys", "reused-parts", "reads-record"):
            self.assertEqual(f"${{{{ steps.plan.outputs.{output} }}}}", self.outputs.get(output))

    def test_the_plan_outputs_carry_the_units_and_the_reused_results(self) -> None:
        for output in ("units", "reused", "reused-units", "ignore-rules"):
            with self.subTest(output=output):
                self.assertEqual(f"${{{{ steps.select.outputs.{output} }}}}", self.outputs.get(output))


class StoreStepTests(unittest.TestCase):
    def test_the_pipeline_stores_results_and_the_gitleaks_marker_and_beside_it_only_the_full_recording_stores(self) -> None:
        for path in sorted(WORKFLOWS.glob("*.yml")):
            if path.name not in ("pipeline.yml", "automation.yml"):
                with self.subTest(workflow=path.name):
                    self.assertNotIn("actions/cache/save", path.read_text(encoding="utf-8"))
        pipeline_text, pipeline = read_workflow(WORKFLOWS / "pipeline.yml")
        self.assertEqual(2, pipeline_text.count("uses: actions/cache/save"))
        pipeline_saves = {
            job: [step for step in body.get("steps", ()) if str(step.get("uses", "")).startswith("actions/cache/save@")]
            for job, body in pipeline["jobs"].items()
            if any(str(step.get("uses", "")).startswith("actions/cache/save@") for step in body.get("steps", ()))
        }
        self.assertEqual({"verdict"}, set(pipeline_saves))
        self.assertEqual([{
            "path": "${{ runner.temp }}/suite-results/record.json",
            "key": PREFIX + "${{ github.run_id }}-${{ github.run_attempt }}",
        }, DEFAULT_RECORD_SAVE_WITH], [step["with"] for step in pipeline_saves["verdict"]],
            "the pipeline stores under the keys that the plan restores")
        wf_steps = hygiene_check_steps()
        [marker_save] = [step for step in wf_steps if str(step.get("uses", "")).startswith("actions/cache/save@")]
        gitleaks = next(step for step in wf_steps if step.get("id") == "gitleaks")
        self.assertLess(wf_steps.index(gitleaks), wf_steps.index(marker_save))
        self.assertEqual("Store the default-branch Gitleaks scan marker", marker_save["name"])
        self.assertEqual(MARKER_SAVE_IF, marker_save["if"])
        self.assertEqual(MARKER_SAVE_WITH, marker_save["with"])

    def test_a_run_writes_the_record_of_its_pull_request_or_of_the_default_branch(self) -> None:
        record = read_workflow(WORKFLOWS / "pipeline.yml")[1]["jobs"]["verdict"]["env"]["RECORD"]
        planned = {"plan": "written", "units": "{}", "reused": "{}"}
        for case, event, ref_type, ref_name, outputs, expected in (
            ("pull request", "pull_request", "branch", "12/merge", planned, "pull-request"),
            ("pull request that took every unit over", "pull_request", "branch", "12/merge", {**planned, "units": ""}, "pull-request"),
            ("pull request without a plan", "pull_request", "branch", "12/merge", {**planned, "plan": ""}, ""),
            ("pull request without a selection", "pull_request", "branch", "12/merge", {"plan": "written", "units": "", "reused": ""}, "pull-request"),
            ("edited pull request", "pull_request edited", "branch", "12/merge", planned, ""),
            ("default-branch push", "push", "branch", "main", planned, "default-branch"),
            ("default-branch push without a selection", "push", "branch", "main", {"plan": "written", "units": "", "reused": ""}, "default-branch"),
            ("dispatch run", "repository_dispatch", "branch", "main", planned, "default-branch"),
            ("push to another branch", "push", "branch", "topic", planned, ""),
            ("tag named as the default branch", "push", "tag", "main", planned, ""),
        ):
            with self.subTest(case=case):
                name, _, action = event.partition(" ")
                self.assertEqual(expected, expression_value(record, {
                    "github": {"event_name": name, "ref_type": ref_type, "ref_name": ref_name, "event": {"action": action, "repository": {"default_branch": "main"}}},
                    "needs": {"plan": {"outputs": outputs}},
                }))

    def test_the_verdict_job_stores_after_its_decision_what_the_verdict_allows(self) -> None:
        steps = steps_of(read_workflow(WORKFLOWS / "pipeline.yml")[1], "verdict")
        fetch = ["selection", "passed", "additions-artifacts", "additions"]
        written = ["store", "cache-record", "cached-record", "upload-record"]
        default = ["store-default", "cache-default-record", "cached-default-record"]
        for case, record, state, expected in (
            ("green pull request", "pull-request", {}, [*fetch, *written]),
            ("red pull request", "pull-request", {"verdict": "failure", "suite_jobs": "failure"}, [*fetch, *written]),
            ("pull request with additions", "pull-request", {"verdict": "failure", "suite_jobs": "failure", "additions": "true"},
             [*fetch, "entry-times", "tested-tree", *written]),
            ("pull request that took every unit over", "pull-request", {"suite_jobs": "skipped"}, ["selection", *written]),
            ("pull request without suites and parts", "pull-request", {"suite_jobs": "skipped", "reads_record": "false"}, ["selection", "store", "upload-record"]),
            ("pull request without a decision", "pull-request", {"verdict": "skipped"}, []),
            ("green default branch", "default-branch", {}, ["selection", "passed", *default]),
            ("green default branch without suite jobs", "default-branch", {"suite_jobs": "skipped"}, ["selection", *default]),
            ("red default branch", "default-branch", {"verdict": "failure", "suite_jobs": "failure"}, []),
            ("neither record", "", {}, []),
        ):
            with self.subTest(case=case):
                self.assertEqual(expected, storing_steps_that_run(steps, record, **state))

    def test_a_storing_step_that_fails_is_reported_and_stores_no_partial_record(self) -> None:
        steps = steps_of(read_workflow(WORKFLOWS / "pipeline.yml")[1], "verdict")
        saves = {"cache-record", "upload-record", "cache-default-record"}
        for record, additions in (("pull-request", "true"), ("default-branch", "")):
            for failing in storing_steps_that_run(steps, record, additions=additions):
                with self.subTest(record=record, failing=failing):
                    ran = storing_steps_that_run(steps, record, additions=additions, failing=failing)
                    self.assertEqual(FAILURE_REPORT, ran[-1])
                    if failing in ("cached-record", "cached-default-record"):
                        continue
                    if failing not in saves:
                        self.assertEqual(set(), saves & set(ran), "a record without all its passes replaces no earlier one")
                    elif record == "pull-request":
                        self.assertLessEqual({"cache-record", "upload-record"}, set(ran), "each copy is stored on its own")

    def test_no_storing_step_can_turn_the_verdict_red_or_run_before_it(self) -> None:
        _, pipeline = read_workflow(WORKFLOWS / "pipeline.yml")
        steps = steps_of(pipeline, "verdict")
        names = [step["name"] for step in steps]
        self.assertEqual(["Load the plan program from this workflow revision", DECISION, TEXT_ONLY], names[:3])
        for step in steps[3:]:
            with self.subTest(step=step["name"]):
                self.assertEqual("true", str(step.get("continue-on-error")).lower())
                self.assertEqual("1", str(step.get("timeout-minutes")))
        for step in steps[:3]:
            self.assertNotIn("continue-on-error", step)
        limit = json.loads((REPOSITORY_ROOT / "actions" / "pipeline" / "timeouts.json").read_text(encoding="utf-8"))["verdict"]
        for record, additions in (("pull-request", "true"), ("default-branch", "")):
            minutes = len(storing_steps_that_run(steps, record, additions=additions)) + 1
            self.assertGreater(limit, minutes, "storing steps and their report that all reach their limit leave the job time for its decision")

    def test_store_keys_the_passed_units_under_the_run_s_additions_in_a_checkout_of_the_tested_tree(self) -> None:
        _, pipeline = read_workflow(WORKFLOWS / "pipeline.yml")
        steps = {step["id"]: step for step in steps_of(pipeline, "verdict") if "id" in step}
        self.assertEqual({"pattern": "suite-results-${{ needs.plan.outputs.attempt }}-*", "path": "${{ runner.temp }}/suite-results/passed"}, steps["passed"]["with"])
        self.assertEqual({"pattern": "recording-additions-*", "path": "${{ runner.temp }}/suite-results/additions"}, steps["additions-artifacts"]["with"],
                         "the artifacts that the additions workflow applies")
        self.assertIn("-name additions.json", steps["additions"]["run"])
        self.assertEqual({"pattern": "recording-entry-times-*", "path": "${{ runner.temp }}/suite-results/additions/entry-times"}, steps["entry-times"]["with"])
        checkout = steps["tested-tree"]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual("false", str(checkout["with"]["persist-credentials"]).lower(), "the tested tree of the run, without a token")
        self.assertIn(checkout["with"].get("ref", ""), ("", "${{ github.event_name == 'repository_dispatch' && github.event.client_payload.sha || '' }}"),
                      "the commit that select checked out")
        store = steps["store"]
        self.assertEqual("${{ steps.additions.outputs.found }}", store["env"]["ADDITIONS"])
        self.assertIn('if [ "$ADDITIONS" = true ]; then set -- --additions "$RUNNER_TEMP/suite-results/additions" --root .; else set --; fi',
                      store["run"])
        self.assertIn('--run-id "$RUN_ID" --commit "$COMMIT" --tree "$TREE" --digests "$DIGESTS" "$@" --output', store["run"])
        self.assertIn('--needs "$RUNNER_TEMP/needs.json" --selection-job plan ', store["run"], "the needs context that the verdict read")

    def test_both_records_get_the_checks_that_the_plan_program_reads_from_the_needs_context(self) -> None:
        _, pipeline = read_workflow(WORKFLOWS / "pipeline.yml")
        steps = {step["id"]: step for step in steps_of(pipeline, "verdict") if "id" in step}
        for name in ("store", "store-default"):
            with self.subTest(step=name):
                collect, store = [line for line in steps[name]["run"].splitlines() if "python3" in line]
                self.assertIn('plan.py" passed-checks --needs "$RUNNER_TEMP/needs.json" --run-id "$RUN_ID" --output "$RUNNER_TEMP/passed-checks.json"', collect)
                self.assertIn('--checks "$RUNNER_TEMP/passed-checks.json" ', store)
        for job in ("plan", "repository-hygiene"):
            self.assertEqual("${{ steps.hygiene-checks.outputs.steps }}", pipeline["jobs"][job]["outputs"]["hygiene-steps"])
        self.assertLessEqual({"actionlint", "zizmor", "reuse"}, {step["id"] for step in hygiene_check_steps()})
        plan = pipeline["jobs"]["plan"]["outputs"]
        self.assertEqual(("${{ steps.changes.outputs.taken-over }}", "${{ steps.select.outputs.language-steps-taken-over }}"),
                         (plan["hygiene-taken-over"], plan["language-steps-taken-over"]))

    def test_a_record_that_the_cache_did_not_take_fails_a_storing_step(self) -> None:
        # actions/cache/save ends successfully when it saved nothing.
        _, pipeline = read_workflow(WORKFLOWS / "pipeline.yml")
        steps = {step["id"]: step for step in steps_of(pipeline, "verdict") if "id" in step}
        for save, check in (("cache-record", "cached-record"), ("cache-default-record", "cached-default-record")):
            with self.subTest(save=save):
                self.assertTrue(steps[check]["uses"].startswith("actions/cache/restore@"))
                self.assertEqual({**steps[save]["with"], "lookup-only": "true", "fail-on-cache-miss": "true"},
                                 {name: value if isinstance(value, str) else str(value).lower() for name, value in steps[check]["with"].items()})

    def test_a_pull_request_run_uploads_the_record_that_it_caches(self) -> None:
        _, pipeline = read_workflow(WORKFLOWS / "pipeline.yml")
        steps = {step["id"]: step for step in steps_of(pipeline, "verdict") if "id" in step}
        upload = steps["upload-record"]
        self.assertTrue(upload["uses"].startswith("actions/upload-artifact@"))
        self.assertEqual(steps["cache-record"]["with"]["path"], upload["with"]["path"])
        self.assertEqual("30", str(upload["with"]["retention-days"]))
        self.assertFalse(upload["with"]["name"].startswith(("suite-results-", "recording-")), "no download of a run's passes or additions takes the record")


def outside_the_full_recording(workflow: dict) -> dict:
    """The suite jobs as a pull-request or push run reads them: without the condition that keeps a step out of the full
    recording."""
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            if "if" in step:
                step["if"] = str(step["if"]).replace("!inputs.full && ", "")
    return workflow


class SuiteJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text, workflow = read_workflow(WORKFLOWS / "suite-jobs.yml")
        self.workflow = outside_the_full_recording(workflow)

    def test_each_job_that_runs_units_uploads_its_passed_entry_files_after_its_check_without_those_with_additions(self) -> None:
        for job, name, keep, expected_env in (
                ("linux", "suite-results-${{ inputs.plan-attempt }}-linux-shard-${{ matrix.shard.shard }}-attempt-${{ github.run_attempt }}",
                 'PYTHONPYCACHEPREFIX="$RUNNER_TEMP/repo-pycache" python3 "$RECORDING/recording.py" keep --additions "$ADDITIONS" "$RUNNER_TEMP/suite-results/passed.json"',
                 {"RECORDING": "${{ steps.recording.outputs.path }}", "ADDITIONS": "${{ steps.check.outputs.additions }}"}),
                ("windows", "suite-results-${{ inputs.plan-attempt }}-windows-shard-${{ matrix.shard.shard }}-attempt-${{ github.run_attempt }}",
                 'python "$env:RECORDING\\recording.py" keep --additions "$env:ADDITIONS" "$env:RUNNER_TEMP\\suite-results\\passed.json"\n'
                 "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }",
                 {"RECORDING": "${{ steps.recording.outputs.path }}", "ADDITIONS": "${{ steps.check.outputs.additions }}",
                  "PYTHONPYCACHEPREFIX": "${{ runner.temp }}\\repo-pycache"})):
            with self.subTest(job=job):
                steps = steps_of(self.workflow, job)
                check = next(index for index, step in enumerate(steps) if step.get("id") == "check")
                kept = next(index for index, step in enumerate(steps) if step.get("id") == "keep")
                upload = next(index for index, step in enumerate(steps) if step.get("name") == "Upload the entry files that passed")
                self.assertLess(check, kept)
                self.assertEqual(kept + 1, upload)
                self.assertEqual(KEPT, steps[kept]["if"])
                self.assertEqual(expected_env, steps[kept]["env"])
                self.assertEqual(keep, steps[kept]["run"])
                self.assertEqual(UPLOADED, steps[upload]["if"])
                self.assertEqual(name, steps[upload]["with"]["name"])
                self.assertEqual("${{ runner.temp }}/suite-results/passed.json", steps[upload]["with"]["path"])
        linux = steps_of(self.workflow, "linux")
        listing = next(step for step in linux if step.get("name") == "List the entry files that passed")
        self.assertEqual(LISTED, listing["if"])
        self.assertIn('"$RUNNER_TEMP/entry-logs/$index.status"', listing["run"])
        self.assertEqual(linux.index(listing) + 1, next(index for index, step in enumerate(linux) if step.get("id") == "keep"))

    def test_a_check_that_passed_uploads_every_pass_one_with_additions_the_kept_passes_and_a_recording_error_none(self) -> None:
        listed = {"linux": ["List the entry files that passed"], "windows": ["List the entry files that passed"]}
        for job in ("linux", "windows"):
            steps = steps_of(self.workflow, job)
            upload = "Upload the entry files that passed"
            for case, (outcome, additions, keep), expected in (
                    ("the check passed", ("success", "", "success"), [upload]),
                    ("additions", ("failure", "additions_json", "success"), ["keep", upload]),
                    ("additions whose keep failed", ("failure", "additions_json", "failure"), ["keep"]),
                    ("a recording error", ("failure", "", "success"), []),
                    ("no check", ("skipped", "", "success"), [])):
                with self.subTest(job=job, case=case):
                    ran = passed_list_steps(steps, outcome, additions, keep)
                    self.assertEqual((listed[job] if expected else []) + expected, ran)
            for case, (event, ref_name, outcome, additions), expected in (
                    ("default-branch push passed", ("push", "main", "success", ""), [upload]),
                    ("default-branch dispatch passed", ("repository_dispatch", "main", "success", ""), [upload]),
                    ("default-branch push with additions", ("push", "main", "failure", "additions_json"), []),
                    ("non-default branch push passed", ("push", "topic", "success", ""), [])):
                with self.subTest(job=job, case=case):
                    ran = passed_list_steps(steps, outcome, additions, event_name=event, ref_name=ref_name)
                    self.assertEqual((listed[job] if expected else []) + expected, ran)


class RunAttemptTests(unittest.TestCase):
    """Which passes the record of a run holds after some of its jobs ran again, over the conditions and the artifact names
    of the workflows. As GitHub does it, a job keeps its outputs until it runs again, and a job that runs again also
    starts every job that needs it."""

    UNITS = {"a" * 64: ("unit", "test_a.py"), "b" * 64: ("unit", "test_b.py")}
    A, B = UNITS.values()

    def setUp(self) -> None:
        _, self.pipeline = read_workflow(WORKFLOWS / "pipeline.yml")
        _, self.jobs = read_workflow(WORKFLOWS / "suite-jobs.yml")

    @staticmethod
    def rendered(text: str, context: dict) -> str:
        return re.sub(r"\$\{\{.*?\}\}", lambda found: str(expression_value(found.group(0), context)), text)

    def lists_of(self, system: str, shard: int, plan_attempt: str, attempt: str, passed: list | None) -> list[tuple[str, list]]:
        """The passed lists that a shard uploads in ``attempt``; ``passed`` is None when it ends before its last upload."""
        steps = {step.get("name"): step for step in steps_of(self.jobs, system)}
        context = {"github": {"run_attempt": attempt}, "inputs": {"full": False, "plan-attempt": plan_attempt}, "matrix": {"shard": {"shard": shard}}}
        first, last = steps["Upload the empty passed list"], steps["Upload the entry files that passed"]
        again = expression_value(steps["Write an empty passed list for a shard that runs again"]["if"], context)
        uploads = [(first, [])] if expression_value(first["if"], {"steps": {"again": {"outcome": "success" if again else "skipped"}}}) else []
        if passed is not None:
            uploads.append((last, passed))
        return [(self.rendered(step["with"]["name"], context), items) for step, items in uploads]

    def test_a_shard_that_runs_again_uploads_its_empty_list_before_its_entry_files_run(self) -> None:
        for system in ("linux", "windows"):
            with self.subTest(system=system):
                steps = steps_of(self.jobs, system)
                emptied, uploaded = (next(index for index, step in enumerate(steps) if step.get("name") == name)
                                     for name in ("Write an empty passed list for a shard that runs again", "Upload the empty passed list"))
                entries = next(index for index, step in enumerate(steps) if " exec --entry " in str(step.get("run", "")))
                self.assertLess(emptied, uploaded)
                self.assertLess(uploaded, entries)

    def test_the_record_holds_a_pass_only_from_the_newest_attempt_that_ran_the_unit(self) -> None:
        one, both = [self.A], [self.A, self.B]
        for case, runs, expected in (
                ("one attempt", [("1", "1", 1, both)], both),
                ("every job again, and the unit fails", [("1", "1", 1, both), ("2", "2", 1, [self.B])], [self.B]),
                ("every job again, and the unit fails in another shard",
                 [("1", "1", 1, one), ("1", "1", 2, [self.B]), ("2", "2", 1, [self.B]), ("2", "2", 2, [])], [self.B]),
                ("every job again on fewer shards, and the unit fails", [("1", "1", 1, [self.B]), ("1", "1", 2, one), ("2", "2", 1, [self.B])], [self.B]),
                ("every job again, and the unit's shard reaches its time limit", [("1", "1", 1, both), ("2", "2", 1, None)], []),
                ("only the failed shard again", [("1", "1", 1, one), ("1", "1", 2, []), ("1", "2", 2, [self.B])], both),
                ("only the failed shard again, where the other unit now fails", [("1", "1", 1, one), ("1", "2", 1, [self.B])], [self.B]),
                ("only the failed shard again, which reaches its time limit", [("1", "1", 1, one), ("1", "1", 2, [self.B]), ("1", "2", 2, None)], one),
                ("only the failed shard again until its tenth attempt, where the other unit fails", [("1", "1", 1, one), ("1", "9", 1, both), ("1", "10", 1, [self.B])], [self.B]),
                ("the failed shard again after every job", [("1", "1", 1, both), ("2", "2", 1, one), ("2", "2", 2, []), ("2", "3", 2, [self.B])], both)):
            for system in ("linux", "windows"):
                with self.subTest(case, system=system), temporary_support.Directory() as directory:
                    uploaded: dict[str, list] = {}
                    for plan_attempt, attempt, shard, passed in runs:
                        for name, items in self.lists_of(system, shard, plan_attempt, attempt, passed):
                            self.assertNotIn(name, uploaded, "an artifact of a run is never replaced, whichever attempt uploaded it")
                            uploaded[name] = items
                    outputs = {"attempt": self.rendered(self.pipeline["jobs"]["plan"]["outputs"]["attempt"], {"github": {"run_attempt": runs[-1][0]}}),
                               "units": json.dumps({key: {"suite": suite, "entries": [entry]} for key, (suite, entry) in self.UNITS.items()})}
                    needs = {"plan": {"result": "success", "outputs": outputs}}
                    download = next(step for step in steps_of(self.pipeline, "verdict") if step.get("id") == "passed")
                    pattern = self.rendered(download["with"]["pattern"], {"needs": needs})
                    for name in fnmatch.filter(uploaded, pattern):
                        folder = Path(directory) / name
                        folder.mkdir()
                        (folder / "passed.json").write_text(json.dumps([{"suite": suite, "entry": entry} for suite, entry in uploaded[name]]), encoding="utf-8")
                    record = reuse.store(needs, reuse.read_passed(Path(directory))[0], 7, "c" * 40, "d" * 40, None, "plan")
                    self.assertEqual(sorted(expected), sorted(self.UNITS[key] for key in record.passed))


if __name__ == "__main__":
    unittest.main()
