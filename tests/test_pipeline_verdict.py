"""The verdict of the pipeline on the results of its jobs: when it fails, and what its summary lists."""

from __future__ import annotations

import json
import re
import unittest

from tests.pipeline_fixtures import CONFIGURATION, SCHEMAS, PipelineFixture, hygiene_steps, plan_program


def plan_output(switched_off: tuple[str, ...] = (), added: tuple[str, ...] = (), compared: bool = True,
                parts: dict[str, dict] | None = None) -> dict:
    plan = {"version": 1, "compared": compared, "switched-off": list(switched_off), "local-workflows-added": list(added),
            "parts": {"fixture-floor": {"run": True, "reason": "always runs", "config": {}},
                      "fixture-test": {"run": False, "reason": "no changed path matches its paths", "config": {"paths": ["src/"]}}}
            if parts is None else parts}
    return {"plan": json.dumps(plan)}


def needs(plan: str = "success", outputs: dict | None = None, **jobs: str) -> dict:
    context = {"plan": {"result": plan, "outputs": plan_output() if outputs is None else outputs}}
    context.update({name.replace("_", "-"): {"result": result, "outputs": {}} for name, result in jobs.items()})
    return context


class VerdictTests(PipelineFixture):
    def test_the_fs25_verdict_requires_a_pass_only_when_the_package_check_is_selected(self) -> None:
        self.schemas = SCHEMAS
        self.commit({CONFIGURATION: "version: 1\nparts:\n  fs25-verify:\n    working-directory: Mods/Package\n    files: [modDesc.xml]\n",
                     "Mods/Package/modDesc.xml": "<modDesc/>\n"})
        planned = self.plan()
        self.assertEqual(0, planned.status, planned.summary)
        self.assertTrue(planned.plan["parts"]["fs25-verify"]["run"])
        for result in ("success", "failure", "timed_out", "cancelled", "skipped", None):
            with self.subTest(result=result):
                job = {} if result is None else {"fs25_verify": result}
                outcome = self.verdict(needs(outputs=planned.outputs, repository_hygiene="success", **job))
                self.assertEqual(0 if result == "success" else 1, outcome.status, outcome.summary)
        self.commit({CONFIGURATION: "version: 1\n"})
        unselected = self.plan()
        self.assertEqual(0, unselected.status, unselected.summary)
        self.assertFalse(unselected.plan["parts"]["fs25-verify"]["run"])
        self.assertEqual(0, self.verdict(needs(outputs=unselected.outputs | {"hygiene-result": "success"}, repository_hygiene="success",
                                               fs25_verify="skipped")).status)

    def test_a_failed_or_missing_powershell_job_fails_the_real_plan_s_verdict(self) -> None:
        self.schemas = SCHEMAS
        self.commit({CONFIGURATION: "version: 1\nparts:\n  powershell-test:\n    scripts: [{script: check.ps1, paths: []}]\n",
                     "check.ps1": "exit 0\n"})
        planned = self.plan()
        self.assertEqual(0, planned.status, planned.stdout)
        self.assertTrue(planned.plan["parts"]["powershell-test"]["run"])
        for job, status, diagnostic in (
            ({}, 1, "`powershell-test` never started"),
            ({"powershell_test": "failure"}, 1, "`powershell-test` ended failure"),
            ({"powershell_test": "success"}, 0, "| `powershell-test` | ran | success |"),
        ):
            with self.subTest(job=job):
                outcome = self.verdict(needs(outputs=planned.outputs, repository_hygiene="success", **job))
                self.assertEqual(status, outcome.status, outcome.stdout)
                self.assertIn(diagnostic, outcome.summary)

    def test_a_started_verdict_passes_when_the_plan_succeeded_and_every_started_part_succeeded(self) -> None:
        path = self.directory / "needs.json"
        path.write_text(json.dumps(needs(fixture_floor="success", fixture_test="skipped")), encoding="utf-8")
        outcome = self.start_program("verdict", "--needs", str(path))
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr)
        self.assertIn("Verdict: passed", outcome.stdout)
        self.assertIn("**Passed.**", outcome.summary)
        self.assertIn("| `fixture-test` | skipped |", outcome.summary)

    def test_a_part_that_did_not_run_leaves_the_verdict_green(self) -> None:
        self.assertEqual(0, self.verdict(needs(fixture_floor="success", fixture_test="skipped", fixture_build="skipped")).status)

    def test_the_verdict_counts_the_dotnet_matrix_result_when_the_same_project_runs_with_and_without_properties(self) -> None:
        self.schemas = SCHEMAS
        for part, job in (("dotnet-build", "dotnet_build"), ("dotnet-test", "dotnet_test")):
            with self.subTest(part=part):
                self.commit({CONFIGURATION: f"""\
                    version: 1
                    parts:
                      {part}:
                        projects:
                          - {{sdk-version: "10.0.x", project: Shop.csproj, configuration: Release}}
                          - {{sdk-version: "10.0.x", project: Shop.csproj, configuration: Release, msbuild-properties: {{FixtureVariant: "Fault Tests"}}}}
                    """})
                planned = self.plan()
                self.assertEqual(0, planned.status, planned.summary)
                passed = self.verdict(needs(outputs=planned.outputs, repository_hygiene="success", **{job: "success"}))
                self.assertEqual(0, passed.status, passed.summary)
                failed = self.verdict(needs(outputs=planned.outputs, repository_hygiene="success", **{job: "failure"}))
                self.assertEqual(1, failed.status)
                self.assertIn(f"`{part}` ended failure", failed.summary)

    def test_a_failed_or_skipped_plan_fails_the_verdict(self) -> None:
        for result in ("failure", "skipped", "cancelled"):
            with self.subTest(plan=result):
                outcome = self.verdict(needs(plan=result, outputs={}, fixture_floor="success"))
                self.assertEqual(1, outcome.status)
                self.assertIn(f"**Failed.** `plan` ended {result}.", outcome.summary)

    def test_a_failed_light_check_in_a_plan_that_wrote_its_plan_is_named_and_the_planned_checks_are_still_judged(self) -> None:
        both_planned = plan_output(parts={
            "fixture-floor": {"run": True, "reason": "always runs", "config": {}},
            "fixture-test": {"run": True, "reason": "src/a.py changed", "config": {"paths": ["src/"]}},
        })
        outputs = {**both_planned, "light-links": "failure", "light-branch": "success", "light-coverage": "skipped"}
        outcome = self.verdict(needs(plan="failure", outputs=outputs, fixture_floor="success", fixture_test="failure"))
        self.assertEqual(1, outcome.status)
        self.assertIn("**Failed.** `plan` ended failure; the light check of relative links in tracked Markdown in `plan` failed; "
                      "`fixture-test` ended failure.", outcome.summary)
        self.assertIn("| `fixture-floor` | ran |", outcome.summary)
        outcome = self.verdict(needs(plan="failure", outputs=outputs, fixture_floor="success", fixture_test="success"))
        self.assertEqual(1, outcome.status, "a failed light check fails the verdict when every part passed")
        self.assertIn("**Failed.** `plan` ended failure; the light check of relative links in tracked Markdown in `plan` failed.", outcome.summary)

    def test_the_passed_checks_name_what_ran_and_passed_or_took_over_a_pass_and_no_check_that_was_skipped(self) -> None:
        linters_passed = hygiene_steps(actionlint="success", zizmor="success", reuse="success")
        every = {"light-coverage": "success", "light-links": "success", "language-steps": '{"python":"run"}'}
        nothing = {"light-coverage": "skipped", "light-links": "skipped", "language-steps": '{"python":"skip"}'}
        linters = {"hygiene:actionlint": 12, "hygiene:reuse": 12, "hygiene:zizmor": 12}
        for label, plan, job, suites, expected in (
                ("everything passed", every, linters_passed, "success", linters | {"hygiene:markdown": 12, "hygiene:packages": 12, "language:python": 12}),
                ("nothing that a check reads changed", nothing, hygiene_steps(actionlint="skipped", zizmor="skipped", reuse="skipped"), "skipped", {}),
                ("failed checks", every | {"light-links": "failure"}, hygiene_steps(actionlint="success", zizmor="failure", reuse="success"), "failure",
                 {"hygiene:actionlint": 12, "hygiene:packages": 12, "hygiene:reuse": 12}),
                ("passes taken over", nothing | {"hygiene-taken-over": '{"markdown":7}', "language-steps-taken-over": '{"python":8}'}, {}, "success",
                 {"hygiene:markdown": 7, "language:python": 8}),
                ("a check in the planning job", nothing | linters_passed, {}, "skipped", linters),
                ("no outputs", {}, {}, "skipped", {})):
            with self.subTest(label):
                needs_file, output = self.directory / "needs.json", self.directory / "passed-checks.json"
                needs_file.write_text(json.dumps({"plan": {"result": "success", "outputs": plan}, "repository-hygiene": {"result": "success", "outputs": job},
                                                  "suite-selection-jobs": {"result": suites, "outputs": {}}}), encoding="utf-8")
                self.assertEqual(0, plan_program.main(["passed-checks", "--needs", str(needs_file), "--run-id", "12", "--output", str(output)]))
                self.assertEqual(expected, json.loads(output.read_text(encoding="utf-8")))

    def test_the_verdict_needs_a_pass_of_the_hygiene_checks_from_the_job_that_the_plan_names(self) -> None:
        def in_plan(result: str, **outputs: str) -> dict:
            return needs(plan=result, outputs=planned("plan") | outputs, repository_hygiene="skipped")

        def beside(result: str | None, **steps: str) -> dict:
            context = needs(outputs=planned("repository-hygiene"))
            return context if result is None else context | {"repository-hygiene": {"result": result, "outputs": hygiene_steps(**steps)}}

        def planned(job: str) -> dict:
            return plan_output(parts={"repository-hygiene": {"run": True, "reason": "always runs", "config": {}, "job": job}})

        failed = {"hygiene-result": "failure", **hygiene_steps(actionlint="failure", zizmor="success", gitleaks="failure")}
        named = ("actionlint", "gitleaks", "repository-hygiene")
        for case, context, failures in (
                ("passed in plan", in_plan("success", **{"hygiene-result": "success"}), ()),
                ("passed beside", beside("success", gitleaks="success"), ()),
                ("failed in plan", in_plan("failure", **failed), ("plan", *named)),
                ("failed beside", beside("failure", actionlint="failure", gitleaks="failure"), named),
                ("plan failed before hygiene", in_plan("failure", **{"hygiene-result": "skipped"}), ("plan", "repository-hygiene")),
                ("plan ran no hygiene", in_plan("success", **{"hygiene-result": "skipped"}), ("repository-hygiene",)),
                ("plan reported none", in_plan("success"), ("repository-hygiene",)),
                ("plan timed out", in_plan("cancelled"), ("plan",)),
                ("the job never reported", beside(None), ("repository-hygiene",)),
                ("the job was skipped", beside("skipped"), ("repository-hygiene",)),
                ("the job passed but the plan put hygiene in plan", in_plan("success") | {"repository-hygiene": {"result": "success", "outputs": {}}},
                 ("repository-hygiene",))):
            with self.subTest(case):
                outcome = self.verdict(context)
                self.assertEqual(1 if failures else 0, outcome.status, outcome.summary)
                reasons = next((line for line in outcome.summary.splitlines() if line.startswith("**Failed.**")), "")
                self.assertEqual(failures, tuple(re.findall(r"`([^`]+)`", reasons)))

    def test_only_a_failed_text_check_counts_as_a_text_failure_wherever_hygiene_ran(self) -> None:
        for job in ("plan", "repository-hygiene"):
            for case, outcomes, light, text_only in (
                    ("title", {"title": "failure", "gitleaks": "success"}, "success", True),
                    ("title and references", {"title": "failure", "gitleaks": "success"}, "failure", True),
                    ("title and commits", {"title": "failure", "commits": "failure"}, "success", False),
                    ("title and an installation", {"title": "failure", "install-zizmor": "failure", "zizmor": "skipped"}, "success", False),
                    ("the credential scan", {"title": "success", "gitleaks": "failure"}, "success", False),
                    ("no outcomes", {}, "success", False)):
                with self.subTest(case, job=job):
                    outputs = plan_output(parts={"repository-hygiene": {"run": True, "reason": "always runs", "config": {}, "job": job}})
                    outputs["light-pr-references"] = light
                    steps = hygiene_steps(**outcomes)
                    context = needs(plan="failure" if job == "plan" or light == "failure" else "success", outputs=outputs)
                    if job == "plan":
                        outputs |= {"hygiene-result": "failure", **steps}
                    context["repository-hygiene"] = {"result": "skipped" if job == "plan" else "failure", "outputs": {} if job == "plan" else steps}
                    path, output = self.directory / "needs.json", self.directory / "verdict-output"
                    output.unlink(missing_ok=True)
                    path.write_text(json.dumps(context), encoding="utf-8")
                    self.assertEqual(1, self.run_program("verdict", "--needs", str(path), "--github-output", str(output)).status)
                    self.assertEqual(text_only, output.exists())

    def test_a_failed_light_check_in_a_plan_that_gave_no_plan_output_is_named_and_fails_the_verdict(self) -> None:
        outcome = self.verdict(needs(plan="failure", outputs={"plan": "", "light-branch": "failure"}))
        self.assertEqual(1, outcome.status)
        self.assertIn("**Failed.** `plan` ended failure; the light check of the pull request branch in `plan` failed.", outcome.summary)
        self.assertIn("The `plan` job gave no plan", outcome.summary)

    def test_a_needs_context_without_the_plan_job_fails_the_verdict(self) -> None:
        outcome = self.verdict({"fixture-floor": {"result": "success", "outputs": {}}})
        self.assertEqual(1, outcome.status)
        self.assertIn("the needs context has no `plan` job", outcome.summary)

    def test_a_started_part_that_failed_or_was_cancelled_fails_the_verdict_and_is_named(self) -> None:
        both_planned = plan_output(parts={
            "fixture-floor": {"run": True, "reason": "always runs", "config": {}},
            "fixture-test": {"run": True, "reason": "src/a.py changed", "config": {"paths": ["src/"]}},
        })
        for result in ("failure", "cancelled"):
            with self.subTest(part=result):
                outcome = self.verdict(needs(outputs=both_planned, fixture_floor="success", fixture_test=result))
                self.assertEqual(1, outcome.status)
                self.assertIn(f"**Failed.** `fixture-test` ended {result}.", outcome.summary)
        outcome = self.verdict(needs(plan="failure", outputs={}, fixture_floor="failure", fixture_test="cancelled"))
        self.assertIn("**Failed.** `plan` ended failure; `fixture-floor` ended failure; `fixture-test` ended cancelled.", outcome.summary)

    def test_a_missing_or_invalid_plan_output_fails_the_verdict(self) -> None:
        cases = (
            {},
            {"plan": ""},
            {"plan": "{"},
            {"plan": "[]"},
            {"plan": "{}"},
            {"plan": '{"parts": []}'},
            {"plan": '{"parts": {"fixture-floor": "bad"}}'},
            {"plan": '{"parts": {"fixture-floor": {"run": "yes"}}}'},
            {"plan": '{"parts": {"fixture-floor": {"run": false, "reused": "yes"}}}'},
        )
        for outputs in cases:
            with self.subTest(outputs=outputs):
                outcome = self.verdict(needs(plan="success", outputs=outputs, fixture_floor="success"))
                self.assertEqual(1, outcome.status)
                self.assertIn("`plan`", outcome.summary)
                self.assertIn("**Failed.**", outcome.summary)

    def test_an_unplanned_check_that_ran_anyway_does_not_count_in_the_verdict(self) -> None:
        for result in ("failure", "cancelled", "timed_out", "success"):
            with self.subTest(unplanned_part_result=result):
                outcome = self.verdict(needs(fixture_floor="success", fixture_test=result))
                self.assertEqual(0, outcome.status, outcome.stdout + outcome.summary)
                self.assertIn("Verdict: passed", outcome.stdout)
        extra_failed = self.verdict(needs(fixture_floor="success", fixture_test="skipped", fixture_extra="failure"))
        self.assertEqual(0, extra_failed.status, extra_failed.stdout + extra_failed.summary)

    def test_a_started_verdict_fails_with_status_1_on_a_failed_part(self) -> None:
        path = self.directory / "needs.json"
        path.write_text(json.dumps(needs(fixture_floor="failure")), encoding="utf-8")
        outcome = self.start_program("verdict", "--needs", str(path))
        self.assertEqual(1, outcome.status)
        self.assertIn("Verdict: failed: `fixture-floor` ended failure", outcome.stdout)

    def test_a_planned_check_that_ended_skipped_fails_the_verdict_and_is_named(self) -> None:
        outcome = self.verdict(needs(fixture_floor="skipped", fixture_test="skipped"))
        self.assertEqual(1, outcome.status)
        self.assertIn("`fixture-floor` ended skipped", outcome.stdout)
        self.assertIn("**Failed.** `fixture-floor` ended skipped.", outcome.summary)

    def test_a_planned_check_that_timed_out_or_never_started_fails_the_verdict_and_is_named(self) -> None:
        timed_out = self.verdict(needs(fixture_floor="timed_out", fixture_test="skipped"))
        self.assertEqual(1, timed_out.status)
        self.assertIn("`fixture-floor` ended timed_out", timed_out.stdout)
        self.assertIn("**Failed.** `fixture-floor` ended timed_out.", timed_out.summary)

        missing = self.verdict(needs(fixture_test="skipped"))
        self.assertEqual(1, missing.status)
        self.assertIn("`fixture-floor` never started", missing.stdout)
        self.assertIn("**Failed.** `fixture-floor` never started.", missing.summary)

        for empty_result in ("", None):
            with self.subTest(result=empty_result):
                context = needs(fixture_test="skipped")
                context["fixture-floor"] = {"result": empty_result, "outputs": {}}
                never_started = self.verdict(context)
                self.assertEqual(1, never_started.status)
                self.assertIn("`fixture-floor` never started", never_started.stdout)
                self.assertIn("**Failed.** `fixture-floor` never started.", never_started.summary)

    def test_suite_selection_jobs_must_succeed_when_suites_are_selected_and_count_as_not_run_otherwise(self) -> None:
        suite_plan = plan_output(parts={
            "repository-hygiene": {"run": True, "reason": "always runs", "config": {}},
            "suite-selection": {"run": True, "reason": "switched on", "config": {"suites": "tests/suites.json"}},
        })
        selected_outputs = {"shards": json.dumps([{"shard": 1, "entries": ["tests/a.py"]}]), "windows": "[]"}
        passed = needs(outputs=suite_plan, repository_hygiene="success", suite_selection_jobs="success")
        passed["suite-selection"] = {"result": "success", "outputs": selected_outputs}
        self.assertEqual(0, self.verdict(passed).status)

        for job_result, expected in (("skipped", "`suite-selection-jobs` ended skipped"),
                                     ("timed_out", "`suite-selection-jobs` ended timed_out"),
                                     ("failure", "`suite-selection-jobs` ended failure"),
                                     ("cancelled", "`suite-selection-jobs` ended cancelled")):
            with self.subTest(job_result=job_result):
                context = needs(outputs=suite_plan, repository_hygiene="success", suite_selection_jobs=job_result)
                context["suite-selection"] = {"result": "success", "outputs": selected_outputs}
                outcome = self.verdict(context)
                self.assertEqual(1, outcome.status)
                self.assertIn(expected, outcome.summary)

        missing_jobs = needs(outputs=suite_plan, repository_hygiene="success")
        missing_jobs["suite-selection"] = {"result": "success", "outputs": {"shards": "[]", "windows": '[{"shard":1,"entries":["tests/w.py"]}]'}}
        outcome = self.verdict(missing_jobs)
        self.assertEqual(1, outcome.status)
        self.assertIn("`suite-selection-jobs` never started", outcome.summary)

        none_selected = needs(outputs=suite_plan, repository_hygiene="success", suite_selection_jobs="skipped")
        none_selected["suite-selection"] = {"result": "success", "outputs": {"shards": "[]", "windows": "[]"}}
        self.assertEqual(0, self.verdict(none_selected).status)

        unplanned_jobs_ran = needs(outputs=suite_plan, repository_hygiene="success", suite_selection_jobs="failure")
        unplanned_jobs_ran["suite-selection"] = {"result": "success", "outputs": {"shards": "[]", "windows": "[]"}}
        self.assertEqual(0, self.verdict(unplanned_jobs_ran).status)

        bad_outputs = needs(outputs=suite_plan, repository_hygiene="success", suite_selection_jobs="skipped")
        bad_outputs["suite-selection"] = {"result": "success", "outputs": {"shards": "{"}}
        bad = self.verdict(bad_outputs)
        self.assertEqual(1, bad.status)
        self.assertIn("`suite-selection`", bad.summary)

        missing_outputs = needs(outputs=suite_plan, repository_hygiene="success", suite_selection_jobs="skipped")
        missing_outputs["suite-selection"] = {"result": "success", "outputs": {}}
        missing_out = self.verdict(missing_outputs)
        self.assertEqual(1, missing_out.status)
        self.assertIn("`suite-selection`", missing_out.summary)

        unplanned_selection = plan_output(parts={
            "repository-hygiene": {"run": True, "reason": "always runs", "config": {}},
            "suite-selection": {"run": False, "reason": "switched off", "config": {}},
        })
        ignored = needs(outputs=unplanned_selection, repository_hygiene="success", suite_selection="failure",
                        suite_selection_jobs="failure")
        self.assertEqual(0, self.verdict(ignored).status)

    def test_suite_selection_inside_plan_evaluates_suite_selection_jobs_from_plan_outputs(self) -> None:
        suite_plan = plan_output(parts={
            "repository-hygiene": {"run": True, "reason": "always runs", "config": {}},
            "suite-selection": {"run": True, "reason": "1 Linux shard", "config": {"suites": "tests/suites.json"}},
        })
        plan_with_shards = {**suite_plan, "shards": json.dumps([{"shard": 1, "entries": ["tests/a.py"]}]), "windows": "[]"}
        passed = needs(outputs=plan_with_shards, repository_hygiene="success", suite_selection_jobs="success")
        outcome = self.verdict(passed)
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.summary)
        self.assertIn("| `suite-selection-jobs` | ran | success | 1 Linux shard |", outcome.summary)

        skipped_jobs = needs(outputs=plan_with_shards, repository_hygiene="success", suite_selection_jobs="skipped")
        failed = self.verdict(skipped_jobs)
        self.assertEqual(1, failed.status)
        self.assertIn("`suite-selection-jobs` ended skipped", failed.summary)

        taken_plan = plan_output(parts={
            "repository-hygiene": {"run": True, "reason": "always runs", "config": {}},
            "suite-selection": {"run": False, "reused": True, "reason": "2 passed units taken over", "config": {"suites": "tests/suites.json"}},
        })
        taken_context = needs(outputs={**taken_plan, "shards": "[]", "windows": "[]"},
                              repository_hygiene="success", suite_selection_jobs="skipped")
        taken_over = self.verdict(taken_context)
        self.assertEqual(0, taken_over.status, taken_over.stdout + taken_over.summary)
        self.assertIn("| `suite-selection` | taken over | not run | 2 passed units taken over |", taken_over.summary)

    def test_an_unreadable_needs_context_is_an_error_of_its_own(self) -> None:
        path = self.directory / "needs.json"
        path.write_text("[", encoding="utf-8")
        self.assertEqual(2, self.run_program("verdict", "--needs", str(path)).status)


class VerdictSummaryTests(PipelineFixture):
    def test_the_summary_lists_every_part_switched_off_and_every_local_workflow_registered_compared_with_the_base(self) -> None:
        outputs = plan_output(switched_off=("fixture-build", "fixture-test"), added=(".github/workflows/monitor.yml", ".github/workflows/nightly.yml"))
        for context in (needs(outputs=outputs, fixture_floor="success"), needs(outputs=outputs, fixture_floor="failure")):
            summary = self.verdict(context).summary
            self.assertIn("Parts switched off compared with the base:\n\n- `fixture-build`\n- `fixture-test`\n", summary)
            self.assertIn("Local workflows registered compared with the base:\n\n- `.github/workflows/monitor.yml`\n- `.github/workflows/nightly.yml`\n", summary)

    def test_the_summary_says_so_when_nothing_is_switched_off_or_registered(self) -> None:
        summary = self.verdict(needs(fixture_floor="success")).summary
        self.assertIn("No part is switched off compared with the base.", summary)
        self.assertIn("No local workflow is registered compared with the base.", summary)

    def test_the_summary_says_so_when_the_base_could_not_be_compared_or_the_plan_gave_no_plan(self) -> None:
        self.assertIn("could not be compared with the base", self.verdict(needs(outputs=plan_output(compared=False), fixture_floor="success")).summary)
        for outputs in ({}, {"plan": ""}, {"plan": "{"}, {"plan": "[]"}):
            with self.subTest(outputs=outputs):
                self.assertIn("The `plan` job gave no plan", self.verdict(needs(plan="failure", outputs=outputs)).summary)

    def test_the_summary_lists_every_check_with_ran_skipped_or_taken_over_and_its_reason(self) -> None:
        outputs = plan_output(parts={
            "fixture-floor": {"run": True, "reason": "always runs", "config": {}},
            "fixture-test": {"run": False, "reason": "no changed path matches its paths", "config": {"paths": ["src/"]}},
            "fixture-build": {"run": False, "reused": True, "reason": "the tree equals a passed tested tree", "config": {}},
        })
        summary = self.verdict(needs(outputs=outputs, fixture_floor="success", fixture_test="skipped", fixture_build="skipped")).summary
        self.assertIn("| Check | Outcome | Result | Reason |", summary)
        self.assertIn("| `fixture-floor` | ran | success | always runs |", summary)
        self.assertIn("| `fixture-test` | skipped | not run | no changed path matches its paths |", summary)
        self.assertIn("| `fixture-build` | taken over | not run | the tree equals a passed tested tree |", summary)
        self.assertIn("| `plan` | success |", summary)
        self.assertIn("| `fixture-floor` | success |", summary)

    def test_the_summary_lists_suite_selection_jobs_as_ran_skipped_or_taken_over_with_its_reason(self) -> None:
        suite_plan = plan_output(parts={
            "repository-hygiene": {"run": True, "reason": "always runs", "config": {}},
            "suite-selection": {"run": True, "reason": "switched on", "config": {"suites": "tests/suites.json"}},
        })
        for label, sel_outputs, jobs_result, expected_row in (
            ("ran", {"shards": json.dumps([{"shard": 1}]), "windows": "[]"}, "success",
             "| `suite-selection-jobs` | ran | success | 1 Linux shard |"),
            ("ran-on-both", {"shards": json.dumps([{"shard": 1}]), "windows": json.dumps([{"shard": 1}, {"shard": 2}])}, "success",
             "| `suite-selection-jobs` | ran | success | 1 Linux shard and 2 Windows shards |"),
            ("skipped", {"shards": "[]", "windows": "[]"}, "skipped",
             "| `suite-selection-jobs` | skipped | not run | no suites selected |"),
            ("carried", {"shards": "[]", "windows": "[]", "reused": json.dumps({"a": {"run_id": 7}, "b": {"run_id": 7}}), "reused-units": "{}"}, "skipped",
             "| `suite-selection-jobs` | skipped | not run | no suites selected |"),
            ("ran-and-taken-over", {"shards": json.dumps([{"shard": 1}]), "windows": "[]", "reused": json.dumps({"a": {"run_id": 7}, "b": {"run_id": 7}}),
                                    "reused-units": json.dumps({"a": {"run_id": 7}})}, "success",
             "| `suite-selection-jobs` | ran | success | 1 Linux shard; 1 passed unit taken over |"),
            ("taken-over", {"shards": "[]", "windows": "[]", "reused": json.dumps({"a": {"run_id": 7}, "b": {"run_id": 7}}),
                            "reused-units": json.dumps({"a": {"run_id": 7}})}, "skipped",
             "| `suite-selection-jobs` | taken over | not run | 1 passed unit taken over |"),
        ):
            with self.subTest(case=label):
                context = needs(outputs=suite_plan, repository_hygiene="success", suite_selection_jobs=jobs_result)
                context["suite-selection"] = {"result": "success", "outputs": sel_outputs}
                outcome = self.verdict(context)
                self.assertEqual(0, outcome.status, outcome.stdout + outcome.summary)
                self.assertIn(expected_row, outcome.summary)

    def test_the_summary_lists_the_hygiene_checks_and_language_steps_whose_pass_the_run_took_over(self) -> None:
        taken_over = {"hygiene-taken-over": json.dumps({"zizmor": 41, "reuse": 42}), "language-steps-taken-over": json.dumps({"python": 43})}
        summary = self.verdict(needs(outputs=plan_output() | taken_over, fixture_floor="success", fixture_test="success")).summary
        for name, run in (("hygiene:zizmor", 41), ("hygiene:reuse", 42), ("language:python", 43)):
            self.assertIn(f"| `{name}` | taken over | not run | takes over the pass of run {run} |", summary)

    def test_the_verdict_lists_what_the_plan_of_a_real_change_found(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-build: {}\n"})
        head = self.commit({CONFIGURATION: "version: 1\nlocal-workflows:\n  - workflow: .github/workflows/monitor.yml\n    declined-request: 9\n"})
        planned = self.plan("--base", base, "--head", head)
        summary = self.verdict({"plan": {"result": "success", "outputs": planned.outputs}, "fixture-floor": {"result": "success", "outputs": {}}}).summary
        self.assertIn("Parts switched off compared with the base:\n\n- `fixture-build`\n", summary)
        self.assertIn("Local workflows registered compared with the base:\n\n- `.github/workflows/monitor.yml`\n", summary)

    def test_the_dotnet_verify_verdict_requires_a_pass_when_planned_and_ignores_it_when_skipped(self) -> None:
        self.schemas = SCHEMAS
        base = self.commit({CONFIGURATION: 'version: 1\nparts:\n  dotnet-verify:\n    sdk-version: "10.0.x"\n', "App.cs": "class A {}\n", "README.md": "1\n"})
        changed_cs = self.commit({"App.cs": "class A { }\n"})
        planned = self.plan("--base", base, "--head", changed_cs)
        self.assertTrue(planned.plan["parts"]["dotnet-verify"]["run"])
        self.assertEqual(0, self.verdict(needs(outputs=planned.outputs, repository_hygiene="success", dotnet_verify="success")).status)
        for bad in ("failure", "skipped", "cancelled"):
            with self.subTest(result=bad):
                self.assertEqual(1, self.verdict(needs(outputs=planned.outputs, repository_hygiene="success", dotnet_verify=bad)).status)
        self.assertEqual(1, self.verdict(needs(outputs=planned.outputs, repository_hygiene="success")).status, "missing planned job fails verdict")

        unrelated = self.commit({"README.md": "2\n"})
        skipped_plan = self.plan("--base", changed_cs, "--head", unrelated)
        self.assertFalse(skipped_plan.plan["parts"]["dotnet-verify"]["run"])
        self.assertEqual(0, self.verdict(needs(outputs=skipped_plan.outputs | {"hygiene-result": "success"}, repository_hygiene="success", dotnet_verify="skipped")).status)


if __name__ == "__main__":
    unittest.main()
