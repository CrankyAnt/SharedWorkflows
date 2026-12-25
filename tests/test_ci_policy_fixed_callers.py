"""Text contract of the fixed callers: each template, and each previous version that hygiene still accepts, starts only
on the events of its trigger class, calls its one shared workflow at v1 and passes secrets by name; and a caller of the
pipeline, the previous version included, lets every job of the pipeline start."""

from __future__ import annotations

import json
import re
import unittest

from tests.ci_policy_support import REPOSITORY_ROOT, ci_definition, expression_value, read_workflow, tracked_files, workflow_triggers

KIT = "actions/pipeline/consumer-kit"
RECORD = REPOSITORY_ROOT / KIT / "fixed-callers.json"
CI_GUIDE = "docs/agents/ci.md"  # the CI guide, which the record names by its path in the kit
PIPELINE = REPOSITORY_ROOT / ".github" / "workflows" / "pipeline.yml"
SHARED = "CrankyAnt/SharedWorkflows/.github/workflows/"
# The trigger classes of the spec: per fixed caller its events and the shared workflow it calls. The read class gets
# read permissions only, and the release class exactly the rights with which the release part publishes and attests.
CLASSES = {
    "ci.yml": {"class": "read", "events": {"pull_request", "push", "repository_dispatch"}, "calls": "pipeline.yml"},
    "automation.yml": {"class": "write", "events": {"workflow_run", "schedule", "workflow_dispatch", "issues"}, "calls": "automation.yml"},
    "release.yml": {"class": "release", "events": {"push", "workflow_dispatch"}, "calls": "release.yml",
                    "rights": {"attestations": "write", "checks": "read", "contents": "write", "id-token": "write"}},
}
APP_KEY = "PUBLICATION_CHECKS_APP_PRIVATE_KEY"
NEXUS_KEY = "NEXUSMODS_API_KEY"
RELEASE_APP_KEY = ("${{ github.event_name == 'workflow_dispatch' && github.ref_type == 'branch' && "
                   "github.ref_name == github.event.repository.default_branch && secrets.PUBLICATION_CHECKS_APP_PRIVATE_KEY || '' }}")
LEVELS = {"none": 0, "read": 1, "write": 2}


def caller_problems(name: str, text: str) -> list[str]:
    """Each way the text of a fixed caller breaks the rules of its trigger class."""
    rules = CLASSES[name]
    problems = []
    if "pull_request_target" in text:
        problems.append(f"{name} names pull_request_target")
    document = ci_definition().read_yaml(text, name)
    jobs = document.get("jobs") if isinstance(document.get("jobs"), dict) else {}
    outside = sorted(workflow_triggers(text, name) - rules["events"])
    problems += [f"{name} starts on {event}, which is outside the {rules['class']} class" for event in outside]
    missing = sorted(rules["events"] - workflow_triggers(text, name))
    problems += [f"{name} does not start on {event}" for event in missing]
    if document.get("permissions") != "{}":
        problems.append(f"{name} does not set permissions: {{}} at the top")
    job_id = name.removesuffix(".yml")
    if list(jobs) != [job_id]:
        problems.append(f"{name} does not hold the one job {job_id}")
    for job_name, job in jobs.items():
        if job.get("uses") != f"{SHARED}{rules['calls']}@v1":
            problems.append(f"{name}: the job {job_name} does not call {rules['calls']} at v1")
        if "steps" in job or "runs-on" in job:
            problems.append(f"{name}: the job {job_name} runs steps of its own")
        if job.get("secrets") == "inherit":
            problems.append(f"{name}: the job {job_name} inherits every secret")
        elif isinstance(job.get("secrets"), dict):
            problems += [f"{name}: the secret {secret} is not passed under its own name" for secret, value in job["secrets"].items()
                         if value != (RELEASE_APP_KEY if name == "release.yml" and secret == APP_KEY else f"${{{{ secrets.{secret} }}}}")]
        if not isinstance(job.get("permissions"), dict):
            problems.append(f"{name}: the job {job_name} states no permissions")
        elif rules["class"] == "read":
            problems += [f"{name}: the job {job_name} holds {scope}: {level} in the read class"
                         for scope, level in job["permissions"].items() if level != "read"]
        elif "rights" in rules:
            if job["permissions"] != rules["rights"]:
                rights = ", ".join(f"{scope}: {level}" for scope, level in rules["rights"].items())
                problems.append(f"{name}: the job {job_name} does not hold exactly {rights}")
    return problems


def reach_problems(caller: dict, pipeline: dict) -> list[str]:
    """Each way a caller of the pipeline keeps a job of the pipeline from starting: an event it does not run on, or a
    permission of a job that the caller's job does not grant."""
    on = caller.get("on") if isinstance(caller.get("on"), dict) else {}
    problems = [f"the caller does not run on {event}" for event in ("pull_request", "push", "repository_dispatch") if event not in on]
    if "repository_dispatch" in on and on["repository_dispatch"] != {"types": "[dependabot-merged]"}:
        problems.append("the caller runs on other dispatches than dependabot-merged")
    callers = [job for job in caller.get("jobs", {}).values() if str(job.get("uses", "")).endswith("/pipeline.yml@v1")]
    if len(callers) != 1:
        return [*problems, "the caller does not call the pipeline at v1 in one job"]
    granted = callers[0].get("permissions") or {}
    for name, job in pipeline["jobs"].items():
        for scope, level in (job.get("permissions") or {}).items():
            if LEVELS[str(granted.get(scope, "none"))] < LEVELS[str(level)]:
                problems.append(f"the job {name} needs {scope}: {level}, which the caller does not grant")
    return problems


def previous_versions() -> dict[str, str]:
    """The text of each previous caller version that the record names, by the caller's file name."""
    record = json.loads(RECORD.read_text(encoding="utf-8"))
    return {name: (REPOSITORY_ROOT / KIT / "previous" / name).read_text(encoding="utf-8") for name in record["previous"] if name != CI_GUIDE}


class TemplateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.templates = {name: (REPOSITORY_ROOT / KIT / name).read_text(encoding="utf-8") for name in CLASSES}

    def test_the_kit_holds_exactly_the_three_fixed_callers(self) -> None:
        tracked = tracked_files(REPOSITORY_ROOT, [KIT])
        self.assertEqual(sorted(f"{KIT}/{name}" for name in CLASSES), sorted(path for path in tracked if path.endswith(".yml") and "/previous/" not in path))

    def test_every_template_follows_the_rules_of_its_trigger_class(self) -> None:
        for name, text in self.templates.items():
            with self.subTest(template=name):
                self.assertEqual([], caller_problems(name, text))

    def test_every_previous_version_follows_the_rules_of_its_trigger_class(self) -> None:
        for name, text in previous_versions().items():
            with self.subTest(previous=name):
                self.assertEqual([], caller_problems(name, text))

    def test_the_record_names_only_fixed_files_whose_previous_version_is_tracked_and_differs_from_the_template(self) -> None:
        record = json.loads(RECORD.read_text(encoding="utf-8"))
        self.assertEqual({"previous", "sync-branch"}, set(record))
        tracked = tracked_files(REPOSITORY_ROOT, [f"{KIT}/previous"])
        self.assertEqual(sorted(f"{KIT}/previous/{name}" for name in record["previous"]), sorted(tracked))
        for name, promoted in record["previous"].items():
            with self.subTest(previous=name):
                self.assertIn(name, (*CLASSES, CI_GUIDE), "the record names a fixed caller by its file name and the CI guide by its path")
                self.assertRegex(promoted, r"^\d{4}-\d{2}-\d{2}$")
                self.assertNotEqual((REPOSITORY_ROOT / KIT / name).read_text(encoding="utf-8"), (REPOSITORY_ROOT / KIT / "previous" / name).read_text(encoding="utf-8"))

    def test_the_read_caller_runs_on_pull_requests_pushes_to_main_and_the_dispatch_after_a_dependabot_merge(self) -> None:
        _, caller = read_workflow(REPOSITORY_ROOT / KIT / "ci.yml")
        self.assertEqual({"pull_request": {"types": "[opened, synchronize, reopened, edited]"}, "push": {"branches": "[main]"}, "repository_dispatch": {"types": "[dependabot-merged]"}}, caller["on"])
        self.assertEqual({"actions": "read", "contents": "read", "issues": "read", "pull-requests": "read"}, caller["jobs"]["ci"]["permissions"])

    def test_both_fixed_pipeline_callers_group_pull_requests_never_cancel_pushes_dispatches_or_edits(self) -> None:
        def evaluate(template: str, context: dict) -> str:
            return re.sub(r"\$\{\{\s*(.+?)\s*\}\}", lambda match: str(expression_value(match[1], context)), template)

        for label, path in (("template", REPOSITORY_ROOT / KIT / "ci.yml"), ("own", REPOSITORY_ROOT / ".github" / "workflows" / "ci.yml")):
            with self.subTest(caller=label):
                _, caller = read_workflow(path)
                concurrency = caller.get("concurrency")
                self.assertIsInstance(concurrency, dict, f"{label} ci.yml must define workflow-level concurrency")
                group_expr, cancel_expr = str(concurrency["group"]), str(concurrency["cancel-in-progress"])
                for action in ("opened", "synchronize", "reopened"):
                    pr12_a = {"github": {"workflow": "CI", "event_name": "pull_request", "run_id": "700",
                                         "event": {"action": action, "pull_request": {"number": 12}}}}
                    pr12_b = {"github": {"workflow": "CI", "event_name": "pull_request", "run_id": "701",
                                         "event": {"action": action, "pull_request": {"number": 12}}}}
                    pr13 = {"github": {"workflow": "CI", "event_name": "pull_request", "run_id": "702",
                                       "event": {"action": action, "pull_request": {"number": 13}}}}
                    self.assertEqual(evaluate(group_expr, pr12_a), evaluate(group_expr, pr12_b))
                    self.assertNotEqual(evaluate(group_expr, pr12_a), evaluate(group_expr, pr13))
                    self.assertTrue(expression_value(cancel_expr, pr12_a), f"a newer {action} cancels the older run")
                edited_a = {"github": {"workflow": "CI", "event_name": "pull_request", "run_id": "703",
                                       "event": {"action": "edited", "pull_request": {"number": 12}}}}
                edited_b = {"github": {"workflow": "CI", "event_name": "pull_request", "run_id": "704",
                                       "event": {"action": "edited", "pull_request": {"number": 12}}}}
                self.assertNotEqual(evaluate(group_expr, pr12_a), evaluate(group_expr, edited_a),
                                    "an edited run must not share a group with a code run of the same pull request")
                self.assertNotEqual(evaluate(group_expr, edited_a), evaluate(group_expr, edited_b),
                                    "each edited run gets a group of its own")
                self.assertFalse(expression_value(cancel_expr, edited_a), "an edited title or description cancels no code run")
                for event in ("push", "repository_dispatch"):
                    run_a = {"github": {"workflow": "CI", "event_name": event, "run_id": "800", "event": {}}}
                    run_b = {"github": {"workflow": "CI", "event_name": event, "run_id": "801", "event": {}}}
                    self.assertNotEqual(evaluate(group_expr, run_a), evaluate(group_expr, run_b), f"{event} gets its own group")
                    self.assertNotEqual(evaluate(group_expr, run_a), evaluate(group_expr, pr12_a))
                    self.assertFalse(expression_value(cancel_expr, run_a), f"{event} is never cancelled")

    def test_both_fixed_pipeline_callers_name_the_dispatched_commit_in_the_run_title_and_leave_other_titles_to_github(self) -> None:
        commit = "b" * 40
        for path in (REPOSITORY_ROOT / KIT / "ci.yml", REPOSITORY_ROOT / ".github" / "workflows" / "ci.yml"):
            _, caller = read_workflow(path)
            for event, payload, expected in (
                ("repository_dispatch", {"client_payload": {"sha": commit}}, f"dependabot-merged {commit}"),
                ("push", {"after": commit}, ""),
                ("pull_request", {"pull_request": {"number": 12}}, ""),
            ):
                with self.subTest(caller=path, event=event):
                    context = {"github": {"event_name": event, "event": payload}}
                    title = re.sub(r"\$\{\{\s*(.+?)\s*\}\}", lambda match: str(expression_value(match[1], context) or ""), str(caller["run-name"]))
                    self.assertEqual(expected, title, "GitHub gives a run with an empty run-name its own title")

    def test_the_write_caller_runs_on_the_automation_events_and_only_on_opened_issues(self) -> None:
        text, caller = read_workflow(REPOSITORY_ROOT / KIT / "automation.yml")
        self.assertEqual({"workflows": "[CI]", "types": "[completed]"}, caller["on"]["workflow_run"])
        self.assertEqual({"types": "[opened]"}, caller["on"]["issues"])
        self.assertEqual(["part", "run-id", "verify-token"], list(caller["on"]["workflow_dispatch"]["inputs"]))
        self.assertEqual(1, text.count("- cron: "))

    def test_the_release_caller_runs_on_tag_pushes_only_and_by_hand(self) -> None:
        _, caller = read_workflow(REPOSITORY_ROOT / KIT / "release.yml")
        self.assertEqual({"push", "workflow_dispatch"}, set(caller["on"]))
        self.assertEqual({"tags": '["**"]'}, caller["on"]["push"])
        inputs = caller["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(["tag"], list(inputs))
        self.assertEqual(("string", "false"), (inputs["tag"]["type"], inputs["tag"]["required"]))
        release = caller["jobs"]["release"]
        self.assertEqual(CLASSES["release.yml"]["rights"], release["permissions"])
        self.assertEqual({"tag": "${{ inputs.tag || '' }}"}, release["with"])
        self.assertEqual({APP_KEY: RELEASE_APP_KEY, NEXUS_KEY: f"${{{{ secrets.{NEXUS_KEY} }}}}"}, release["secrets"])

    def test_the_release_caller_supplies_the_app_key_only_on_a_default_branch_dispatch(self) -> None:
        _, caller = read_workflow(REPOSITORY_ROOT / KIT / "release.yml")
        expression = caller["jobs"]["release"]["secrets"][APP_KEY]
        for event, ref_type, ref, expected in (("workflow_dispatch", "branch", "trunk", "app-key"),
                                                ("workflow_dispatch", "branch", "feature", ""),
                                                ("workflow_dispatch", "tag", "trunk", ""),
                                                ("push", "tag", "trunk", "")):
            with self.subTest(event=event, ref_type=ref_type, ref=ref):
                context = {"github": {"event_name": event, "ref_type": ref_type, "ref_name": ref,
                                      "event": {"repository": {"default_branch": "trunk"}}}, "secrets": {APP_KEY: "app-key"}}
                self.assertEqual(expected, expression_value(expression, context))

    def test_a_caller_that_breaks_a_rule_is_named(self) -> None:
        ci, automation = self.templates["ci.yml"], self.templates["automation.yml"]
        cases = (
            ("ci.yml", ci.replace("  pull_request:\n", "  pull_request:\n  pull_request_target:\n"),
             ["ci.yml names pull_request_target", "ci.yml starts on pull_request_target, which is outside the read class"]),
            ("ci.yml", ci.replace("  push:\n", "  workflow_dispatch:\n  push:\n"), ["ci.yml starts on workflow_dispatch, which is outside the read class"]),
            ("ci.yml", ci.replace("      issues: read\n", "      issues: write\n"), ["ci.yml: the job ci holds issues: write in the read class"]),
            ("ci.yml", ci.replace("@v1", "@main"), ["ci.yml: the job ci does not call pipeline.yml at v1"]),
            ("ci.yml", ci.replace("permissions: {}\n", "permissions: read-all\n"), ["ci.yml does not set permissions: {} at the top"]),
            ("automation.yml", automation.replace("  workflow_dispatch:\n", "  workflow_dispatch:\n  pull_request:\n"),
             ["automation.yml starts on pull_request, which is outside the write class"]),
            ("automation.yml", automation[:automation.index("  workflow_dispatch:\n")] + automation[automation.index("  issues:\n"):],
             ["automation.yml does not start on workflow_dispatch"]),
            ("release.yml", self.templates["release.yml"].replace("  workflow_dispatch:\n", "  schedule:\n    - cron: \"0 0 * * *\"\n  workflow_dispatch:\n"),
             ["release.yml starts on schedule, which is outside the release class"]),
            ("release.yml", self.templates["release.yml"].replace("      id-token: write\n", ""),
             ["release.yml: the job release does not hold exactly attestations: write, checks: read, contents: write, id-token: write"]),
            ("release.yml", self.templates["release.yml"].replace("      contents: write\n", "      contents: write\n      packages: write\n"),
             ["release.yml: the job release does not hold exactly attestations: write, checks: read, contents: write, id-token: write"]),
        )
        for name, text, problems in cases:
            with self.subTest(problems=problems):
                self.assertEqual(problems, caller_problems(name, text))

    def test_a_caller_that_inherits_secrets_or_renames_one_is_named(self) -> None:
        automation = self.templates["automation.yml"]
        start = automation.index("    secrets:\n")
        end = automation.index("    uses:", start)
        inherited = automation[:start] + "    secrets: inherit\n" + automation[end:]
        self.assertEqual(["automation.yml: the job automation inherits every secret"], caller_problems("automation.yml", inherited))
        renamed = automation[:start] + "    secrets:\n      TOKEN: ${{ secrets.OTHER }}\n" + automation[end:]
        self.assertEqual(["automation.yml: the secret TOKEN is not passed under its own name"], caller_problems("automation.yml", renamed))


class ReachTests(unittest.TestCase):
    """A consumer whose caller equals the template, or the previous version, still starts every job of the pipeline."""

    def setUp(self) -> None:
        self.pipeline = read_workflow(PIPELINE)[1]
        self.template = (REPOSITORY_ROOT / KIT / "ci.yml").read_text(encoding="utf-8")

    def test_the_template_and_the_previous_version_of_the_read_caller_let_every_job_of_the_pipeline_start(self) -> None:
        versions = {"template": self.template, **{f"previous {name}": text for name, text in previous_versions().items() if name == "ci.yml"}}
        for label, text in versions.items():
            with self.subTest(version=label):
                self.assertEqual([], reach_problems(ci_definition().read_yaml(text, label), self.pipeline))

    def test_this_repository_s_own_caller_lets_every_job_of_the_pipeline_start(self) -> None:
        _, caller = read_workflow(REPOSITORY_ROOT / ".github" / "workflows" / "ci.yml")
        granted = caller["jobs"]["ci"]["permissions"]
        _, template = read_workflow(REPOSITORY_ROOT / KIT / "ci.yml")
        self.assertEqual(template["jobs"]["ci"]["permissions"], granted)

    def test_a_previous_version_that_keeps_a_job_of_the_pipeline_from_starting_is_named(self) -> None:
        older = ci_definition().read_yaml(self.template.replace("      issues: read\n", ""), "an invented older version")
        self.assertEqual(["the job plan needs issues: read, which the caller does not grant"], reach_problems(older, self.pipeline))
        without_push = ci_definition().read_yaml(self.template.replace("  push:\n    branches: [main]\n", ""), "an invented older version")
        self.assertEqual(["the caller does not run on push"], reach_problems(without_push, self.pipeline))
        without_dispatch = ci_definition().read_yaml(self.template.replace("  repository_dispatch:\n    types: [dependabot-merged]\n", ""), "an invented older version")
        self.assertEqual(["the caller does not run on repository_dispatch"], reach_problems(without_dispatch, self.pipeline),
                         "without it, a commit that Dependabot auto-merge merged with the workflow token gets no run on main")
        any_dispatch = ci_definition().read_yaml(self.template.replace("    types: [dependabot-merged]\n", "    types: [dependabot-merged, deploy]\n"), "an invented older version")
        self.assertEqual(["the caller runs on other dispatches than dependabot-merged"], reach_problems(any_dispatch, self.pipeline))
        elsewhere = ci_definition().read_yaml(self.template.replace("pipeline.yml@v1", "pipeline.yml@v0"), "an invented older version")
        self.assertEqual(["the caller does not call the pipeline at v1 in one job"], reach_problems(elsewhere, self.pipeline))


if __name__ == "__main__":
    unittest.main()
