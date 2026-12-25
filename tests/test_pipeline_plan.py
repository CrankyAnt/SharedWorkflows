"""The plan of the pipeline on fixture consumers: which configuration files it accepts, what it reports as switched off or
newly registered compared with the base, what the plan document holds, and what an edited pull request runs."""

from __future__ import annotations

import http.server
import io
import json
import os
import unittest
import zipfile
from unittest import mock

from tests.pipeline_fixtures import CONFIGURATION, FIXTURE_PARTS, SCHEMAS, PipelineFixture, hygiene_steps
from tests.stand_in_server import StandInServer


class ConfigurationTests(PipelineFixture):
    def test_a_started_plan_of_a_valid_configuration_passes_and_writes_the_plan_as_its_output(self) -> None:
        self.commit({CONFIGURATION: """\
            version: 1
            parts:
              fixture-build: {}
            """})
        outcome = self.start_program("plan")
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr)
        self.assertEqual(1, outcome.plan["version"])
        self.assertEqual({"fixture-test": False, "fixture-build": True, "fixture-floor": True},
                         {name: part["run"] for name, part in outcome.plan["parts"].items()})
        self.assertIn("fixture-build", outcome.summary)

    def test_a_started_plan_of_a_configuration_that_does_not_match_the_schema_fails_with_the_schema_error_in_the_summary(self) -> None:
        self.commit({CONFIGURATION: """\
            version: 1
            parts:
              fixture-test:
                level: medium
            """})
        outcome = self.start_program("plan")
        self.assertEqual(1, outcome.status)
        self.assertNotIn("plan", outcome.outputs)
        for text in (outcome.summary, outcome.stdout):
            self.assertIn("parts.fixture-test.level", text)
            self.assertIn("'low' or 'high'", text)

    def test_each_mismatch_is_named_with_its_place_in_the_file(self) -> None:
        for configuration, expected in (
            ("parts: {}\n", "version: is required"),
            ("version: 1\nextra: true\n", "extra: is not a setting of the configuration file"),
            ("version: 1\nparts:\n  unknown-part: {}\n", "parts.unknown-part: is not a part of this pipeline; its parts are fixture-build, fixture-floor and fixture-test"),
            ("version: 1\nparts:\n  fixture-test:\n    paths: src\n", "parts.fixture-test.paths: expected a list, found a string"),
            ("version: 1\nparts:\n  fixture-test:\n    paths: []\n", "parts.fixture-test.paths: needs at least 1 item"),
            ("version: 1\nparts:\n  fixture-build:\n    paths: [src/]\n", "parts.fixture-build.paths: is not a setting of the part fixture-build"),
            ("version: 1\nlocal-workflows:\n  - workflow: .github/workflows/nightly.yml\n", "local-workflows[0]: is neither"),
            ("version: 1\nlocal-workflows:\n  - workflow: nightly.yml\n    request: 4\n    waits-for: fixture-deploy\n", "local-workflows[0].workflow: does not match"),
            ("version: 1\nparts: [\n", "line 2"),
            ("- version\n", "expected a mapping, found a list"),
        ):
            with self.subTest(configuration=configuration):
                self.commit({CONFIGURATION: configuration})
                outcome = self.plan()
                self.assertEqual(1, outcome.status)
                self.assertIn(expected, outcome.summary)

    def test_a_repository_without_a_configuration_file_fails_and_is_told_the_smallest_valid_file(self) -> None:
        self.commit({"README.md": "A consumer.\n"})
        outcome = self.plan()
        self.assertEqual(1, outcome.status)
        self.assertIn(".github/ci-config.yml does not exist", outcome.summary)
        self.assertIn("version: 1", outcome.summary)

    def test_a_part_stated_without_a_value_is_switched_on(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-build:\n"})
        outcome = self.plan()
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertTrue(outcome.plan["parts"]["fixture-build"]["run"])
        self.assertEqual({}, outcome.plan["parts"]["fixture-build"]["config"])


class VersionTests(PipelineFixture):
    def test_the_current_and_the_previous_schema_version_are_accepted_and_any_other_version_fails(self) -> None:
        self.schemas = self.schema_folder("three-versions", versions=(1, 2, 3))
        for version, accepted in ((3, True), (2, True), (1, False), (4, False), (0, False)):
            with self.subTest(version=version):
                self.commit({CONFIGURATION: f"version: {version}\nparts:\n  fixture-build: {{}}\n"})
                outcome = self.plan()
                self.assertEqual(0 if accepted else 1, outcome.status, outcome.summary)
                if accepted:
                    self.assertEqual(version, outcome.plan["version"])
                else:
                    self.assertIn(f"version: {version} is not a version this pipeline reads; it reads the versions 3 and 2", outcome.summary)

    def test_a_configuration_of_the_previous_version_is_checked_against_the_previous_schema(self) -> None:
        self.schemas = self.schema_folder("two-versions", versions=(1, 2))
        fragment = self.schemas / "v2" / "parts" / "fixture-build.json"
        fragment.write_text(fragment.read_text(encoding="utf-8").replace('"properties": {}', '"properties": {"target": {"type": "string"}}'), encoding="utf-8")
        for version, accepted in ((2, True), (1, False)):
            with self.subTest(version=version):
                self.commit({CONFIGURATION: f"version: {version}\nparts:\n  fixture-build:\n    target: all\n"})
                outcome = self.plan()
                self.assertEqual(0 if accepted else 1, outcome.status, outcome.summary)
        self.assertIn("parts.fixture-build.target: is not a setting of the part fixture-build", outcome.summary)

    def test_with_one_schema_version_only_that_version_is_accepted(self) -> None:
        self.commit({CONFIGURATION: "version: 0\n"})
        outcome = self.plan()
        self.assertEqual(1, outcome.status)
        self.assertIn("version: 0 is not a version this pipeline reads; it reads the version 1", outcome.summary)

    def test_a_version_that_is_no_number_fails_as_a_version(self) -> None:
        self.commit({CONFIGURATION: "version: latest\n"})
        outcome = self.plan()
        self.assertEqual(1, outcome.status)
        self.assertIn("version: latest is not a version this pipeline reads", outcome.summary)


class SharedWorkflowPlanTests(PipelineFixture):
    """The plan of another shared workflow than the pipeline, asked for with ``--shared-workflow``: it decides on the
    parts whose fragment names that workflow, and on those alone."""

    PARTS = {**FIXTURE_PARTS,
             "fixture-merge": {"description": "An invented part of another shared workflow.", "workflow": "automation.yml",
                               "configuration": {"type": "object", "additionalProperties": False, "properties": {"list": {"type": "string"}}}},
             "fixture-label": {"description": "A second invented part of that workflow.", "workflow": "automation.yml",
                               "configuration": {"type": "object", "additionalProperties": False, "properties": {}}}}
    STATED = "version: 1\nparts:\n  fixture-build: {}\n  fixture-merge:\n    list: lists/suites.json\n"

    def setUp(self) -> None:
        super().setUp()
        self.schemas = self.schema_folder("other", versions=(1,), parts=self.PARTS)

    def test_the_pipeline_s_plan_leaves_out_a_part_of_another_workflow_that_the_configuration_states(self) -> None:
        self.commit({CONFIGURATION: self.STATED})
        outcome = self.plan("--workflow", "CI", "--event", "push", "--run-id", "7")
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual(["fixture-build", "fixture-floor", "fixture-test"], list(outcome.plan["parts"]))
        self.assertNotIn("fixture-merge", outcome.summary)

    def test_the_plan_of_the_named_workflow_decides_on_its_parts_alone(self) -> None:
        self.commit({CONFIGURATION: self.STATED})
        outcome = self.plan("--shared-workflow", "automation.yml", "--workflow", "Automation", "--event", "schedule", "--run-id", "7")
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual({"fixture-label": {"run": False, "reason": "switched off", "config": {}},
                          "fixture-merge": {"run": True, "reason": "switched on", "config": {"list": "lists/suites.json"}}}, outcome.plan["parts"])
        self.assertNotIn("fixture-floor", outcome.summary, "a part that always runs in the pipeline does not run in another workflow")

    def test_a_setting_that_a_part_of_another_workflow_does_not_have_fails_both_plans(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-merge:\n    lists: x\n"})
        for arguments in ((), ("--shared-workflow", "automation.yml")):
            with self.subTest(arguments=arguments):
                outcome = self.plan(*arguments)
                self.assertEqual(1, outcome.status)
                self.assertIn("parts.fixture-merge.lists: is not a setting of the part fixture-merge", outcome.summary)

    def test_a_part_of_another_workflow_that_is_switched_off_compared_with_the_base_is_named_by_both_plans(self) -> None:
        base = self.commit({CONFIGURATION: self.STATED})
        head = self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-build: {}\n"})
        for arguments in ((), ("--shared-workflow", "automation.yml")):
            with self.subTest(arguments=arguments):
                self.assertEqual(["fixture-merge"], self.plan("--base", base, "--head", head, *arguments).plan["switched-off"])

    def test_a_fragment_that_names_no_workflow_file_or_always_runs_in_another_workflow_fails(self) -> None:
        configuration = {"type": "object", "additionalProperties": False, "properties": {}}
        for fragment, message in (({"description": "x", "workflow": "automation", "configuration": configuration}, "workflow names a workflow file, such as release.yml"),
                                  ({"description": "x", "workflow": 3, "configuration": configuration}, "workflow names a workflow file, such as release.yml"),
                                  ({"description": "x", "workflow": "automation.yml", "always": True}, "a part that always runs is a part of the pipeline")):
            with self.subTest(fragment=fragment):
                self.schemas = self.schema_folder(f"broken-{len(str(fragment))}", versions=(1,), parts={"fixture-merge": fragment})
                self.commit({CONFIGURATION: "version: 1\n"})
                outcome = self.plan()
                self.assertEqual(1, outcome.status)
                self.assertIn(message, outcome.summary)


class ComparisonWithTheBaseTests(PipelineFixture):
    def test_the_plan_names_every_part_switched_off_compared_with_the_base(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-test:\n    level: low\n  fixture-build: {}\n"})
        head = self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-build: {}\n"})
        outcome = self.plan("--base", base, "--head", head)
        self.assertEqual(["fixture-test"], outcome.plan["switched-off"])
        self.assertEqual([], self.plan("--base", head, "--head", head).plan["switched-off"])
        removed = self.commit({CONFIGURATION: "version: 1\n"})
        self.assertEqual(["fixture-build", "fixture-test"], self.plan("--base", base, "--head", removed).plan["switched-off"])

    def test_the_plan_names_every_local_workflow_registered_compared_with_the_base(self) -> None:
        temporary = "  - workflow: .github/workflows/nightly.yml\n    request: 4\n    waits-for: fixture-deploy\n"
        permanent = "  - workflow: .github/workflows/monitor.yaml\n    declined-request: 9\n"
        base = self.commit({CONFIGURATION: "version: 1\nlocal-workflows:\n" + temporary})
        head = self.commit({CONFIGURATION: "version: 1\nlocal-workflows:\n" + temporary + permanent})
        outcome = self.plan("--base", base, "--head", head)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual([".github/workflows/monitor.yaml"], outcome.plan["local-workflows-added"])
        first = self.commit({CONFIGURATION: "version: 1\n"})
        both = self.commit({CONFIGURATION: "version: 1\nlocal-workflows:\n" + temporary + permanent})
        self.assertEqual([".github/workflows/nightly.yml", ".github/workflows/monitor.yaml"], self.plan("--base", first, "--head", both).plan["local-workflows-added"])

    def test_a_base_without_a_readable_configuration_file_gives_no_part_switched_off_and_every_registration_as_added(self) -> None:
        registered = "version: 1\nlocal-workflows:\n  - workflow: .github/workflows/monitor.yml\n    declined-request: 9\n"
        for base_files in ({"README.md": "no configuration yet\n"}, {CONFIGURATION: "version: [\n"}):
            with self.subTest(base=base_files):
                base = self.commit(base_files)
                head = self.commit({CONFIGURATION: registered})
                outcome = self.plan("--base", base, "--head", head)
                self.assertEqual(0, outcome.status, outcome.summary)
                self.assertEqual([], outcome.plan["switched-off"])
                self.assertEqual([".github/workflows/monitor.yml"], outcome.plan["local-workflows-added"])

    def test_without_a_known_base_the_plan_says_that_the_comparison_is_missing(self) -> None:
        self.commit({CONFIGURATION: "version: 1\n"})
        outcome = self.plan()
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertFalse(outcome.plan["compared"])
        self.assertIn("could not be compared with the base", outcome.summary)


class OtherWorkflowTests(PipelineFixture):
    """A part whose fragment names another shared workflow: the configuration file states it, and the pipeline leaves it
    to that workflow."""

    PARTS = {"fixture-build": {"description": "An invented part without settings.",
                               "configuration": {"type": "object", "additionalProperties": False, "properties": {}}},
             "fixture-publish": {"description": "An invented part that another shared workflow runs.", "workflow": "fixture.yml",
                                 "configuration": {"type": "object", "additionalProperties": False, "properties": {"level": {"type": "string"}}}}}

    def setUp(self) -> None:
        super().setUp()
        self.schemas = self.schema_folder("other", versions=(1,), parts=self.PARTS)

    def test_the_configuration_file_states_a_part_of_another_workflow_and_the_pipeline_s_plan_leaves_it_out(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-publish:\n    level: high\n"})
        outcome = self.plan("--workflow", "CI", "--event", "push", "--run-id", "7")
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual(["fixture-build"], list(outcome.plan["parts"]))
        self.assertNotIn("fixture-publish", outcome.summary)

    def test_a_setting_that_such_a_part_does_not_have_fails_the_plan(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-publish:\n    other: 1\n"})
        outcome = self.plan()
        self.assertEqual(1, outcome.status)
        self.assertIn("parts.fixture-publish.other: is not a setting of the part fixture-publish", outcome.summary)

    def test_a_part_of_another_workflow_that_a_change_switches_off_is_named(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-publish: {}\n"})
        head = self.commit({CONFIGURATION: "version: 1\n"})
        self.assertEqual(["fixture-publish"], self.plan("--base", base, "--head", head).plan["switched-off"])

    def test_a_part_that_is_no_part_of_the_schema_is_told_every_part_that_the_file_can_state(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  unknown: {}\n"})
        self.assertIn("parts.unknown: is not a part of this pipeline; its parts are fixture-build and fixture-publish", self.plan().summary)

    def test_a_fragment_names_a_workflow_file_and_a_part_that_always_runs_names_none(self) -> None:
        for number, (fragment, message) in enumerate((
                ({**self.PARTS["fixture-publish"], "workflow": "fixture"}, "workflow names a workflow file, such as release.yml"),
                ({**self.PARTS["fixture-publish"], "workflow": "../fixture.yml"}, "workflow names a workflow file, such as release.yml"),
                ({"description": "x", "always": True, "workflow": "fixture.yml"}, "a part that always runs is a part of the pipeline"))):
            with self.subTest(message=message):
                self.schemas = self.schema_folder(f"broken-{number}", versions=(1,), parts={"fixture-publish": fragment})
                self.commit({CONFIGURATION: "version: 1\n"})
                outcome = self.plan()
                self.assertEqual(1, outcome.status)
                self.assertIn(message, outcome.summary)


class PushLookupPlanTests(PipelineFixture):
    """The plan command with a push lookup from ``suite_selection.py lookup``."""

    def write_lookup(self, payload: dict | str) -> str:
        path = self.directory / "push-lookup.json"
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
        return str(path)

    def test_a_landing_selects_its_parts_over_every_change_since_the_last_passed_commit(self) -> None:
        config = "version: 1\nparts:\n  fixture-test:\n    paths: [src/]\n"
        passed = self.commit({CONFIGURATION: config + "  fixture-build: {}\n", "README.md": "1\n", "src/a.py": "1\n"})
        landing_base = self.commit({CONFIGURATION: config, "src/a.py": "2\n"})
        head = self.commit({"README.md": "2\n"})
        for last_passed, reason in ((passed, "`src/a.py` changed"), (landing_base, None), (None, "no last passed commit was found")):
            for case in ("identical", "behind", "pull-request", "own"):
                with self.subTest(last_passed=last_passed, case=case):
                    lookup = self.write_lookup({"case": case, "head": head, "landing_base": landing_base, "tested_base": passed, "reason": "recorded",
                                                "last_passed": last_passed and {"commit": last_passed, "run": 1}, "fallbacks": {"no-pull-request": "none"}})
                    outcome = self.plan("--lookup", lookup)
                    self.assertEqual(0, outcome.status, outcome.summary)
                    part = outcome.plan["parts"]["fixture-test"]
                    self.assertEqual((reason is not None, reason or "no changed path matches its paths"), (part["run"], part["reason"]))
                    self.assertEqual((True, []), (outcome.plan["compared"], outcome.plan["switched-off"]), "the landing itself switched no part off")
                    self.assertEqual({"no-pull-request": 1}, outcome.plan["fallbacks"], "without a suite selection the plan counts the lookup's fallbacks")

    def test_an_unreadable_lookup_file_falls_back_to_unknown_changed_files(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-test:\n    paths: [src/]\n"})
        for lookup in (str(self.directory / "missing.json"), self.write_lookup("{bad json")):
            with self.subTest(lookup=lookup):
                outcome = self.plan("--lookup", lookup)
                self.assertEqual(0, outcome.status, outcome.summary)
                self.assertFalse(outcome.plan["compared"])
                self.assertIs(True, outcome.plan["parts"]["fixture-test"]["run"])
                self.assertEqual("the changed files are unknown", outcome.plan["parts"]["fixture-test"]["reason"])


class UnitDecisionPlanTests(PipelineFixture):
    """The plan command with per-unit decisions from ``suite_selection.py select --unit-decisions``."""

    def setUp(self) -> None:
        super().setUp()
        self.schemas = SCHEMAS

    def write_units(self, payload: dict) -> str:
        path = self.directory / "unit-decisions.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def test_the_plan_includes_per_unit_decisions_and_reasons_in_its_output_and_summary(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  suite-selection:\n    suites: tests/suites.json\n"})
        units_file = self.write_units({
            "run": True,
            "reused": False,
            "reason": "1 Linux shard",
            "units": {
                "pipeline:tests/test_pipeline_plan.py": {"run": True, "causes": [{"kind": "changed-file", "file": "actions/pipeline/plan.py"}]},
                "pipeline:tests/test_pipeline_verdict.py": {"run": False, "reused": True, "reused-run": 7, "causes": [{"kind": "moved-digest", "digest": "tool:node"}]},
                "sync": {"run": False, "reason": "no read changed"},
            },
        })
        outcome = self.plan("--unit-decisions", units_file)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["suite-selection"]["run"])
        self.assertEqual("1 Linux shard", outcome.plan["parts"]["suite-selection"]["reason"])
        self.assertEqual(
            {
                "pipeline:tests/test_pipeline_plan.py": {"run": True, "causes": [{"kind": "changed-file", "file": "actions/pipeline/plan.py"}]},
                "pipeline:tests/test_pipeline_verdict.py": {"run": False, "reused": True, "reused-run": 7, "causes": [{"kind": "moved-digest", "digest": "tool:node"}]},
                "sync": {"run": False, "reason": "no read changed"},
            },
            outcome.document["units"],
        )
        self.assertIn("| `pipeline:tests/test_pipeline_plan.py` | yes | `actions/pipeline/plan.py` changed |", outcome.summary)
        self.assertIn("| `pipeline:tests/test_pipeline_verdict.py` | no (taken over) | takes over the pass of run 7 |", outcome.summary)
        self.assertIn("| `sync` | no | no read changed |", outcome.summary)

    def test_the_stored_plan_names_each_shard_s_estimate_and_entry_files_on_both_platforms(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  suite-selection:\n    suites: tests/suites.json\n"})
        units_file = self.write_units({
            "run": True,
            "reused": False,
            "reason": "2 Linux shards",
            "units": {"pipeline:tests/test_pipeline_plan.py": {"run": True, "reason": "changed"}},
            "shards": [
                {"shard": 1, "estimate": 42.5, "entries": [{"suite": "pipeline", "entry": "tests/test_pipeline_plan.py"}]},
                {"shard": 2, "estimate": 18.0, "entries": [{"suite": "sync", "entry": "tests/test_sync.py"}]},
            ],
            "windows": [{"shard": 1, "estimate": 7.0, "entries": [{"suite": "windows", "entry": "tests/test_win.py"}]}],
        })
        outcome = self.plan("--unit-decisions", units_file)
        self.assertEqual(0, outcome.status, outcome.summary)
        planned = {name: [(shard["shard"], shard["estimate"], [entry["entry"] for entry in shard["entries"]]) for shard in outcome.document[name]]
                   for name in ("shards", "windows")}
        self.assertEqual({"shards": [(1, 42.5, ["tests/test_pipeline_plan.py"]), (2, 18.0, ["tests/test_sync.py"])], "windows": [(1, 7.0, ["tests/test_win.py"])]}, planned)

    def test_the_output_that_the_jobs_read_stays_small_when_many_units_run_for_many_files(self) -> None:
        """Linux takes no environment variable over 128 KiB, and the verdict reads this output in one with those of every other job."""
        self.commit({CONFIGURATION: "version: 1\nparts:\n  suite-selection:\n    suites: tests/suites.json\n"})
        causes = [{"kind": "changed-file", "file": f"src/file_{number}.py"} for number in range(400)]
        units = {f"unit:tests/test_{number}.py": {"run": True, "causes": causes, "key": "a" * 64, "estimate": 1.0} for number in range(200)}
        shards = [{"shard": 1, "estimate": 200.0, "entries": [{"suite": "unit", "entry": name} for name in units]}]
        outcome = self.plan("--unit-decisions", self.write_units({"run": True, "reused": False, "reason": "1 Linux shard", "units": units, "shards": shards}))
        self.assertEqual(units, outcome.document["units"])
        self.assertLess(len(outcome.outputs["plan"]), 4096)

    def test_the_plan_counts_its_own_fallbacks_by_reason_beside_those_of_the_suite_selection_and_prints_them(self) -> None:
        configuration = ("version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    paths: [ci/]\n"
                         "  dotnet-test:\n    projects:\n      - sdk-version: \"10.0.x\"\n        project: tests/App.Tests.csproj\n    paths: [tests/]\n"
                         "  suite-selection:\n    suites: tests/suites.json\n")
        self.commit({CONFIGURATION: configuration, "ci/check.sh": "exit 0\n", "tests/App.Tests.csproj": "<Project />\n"})
        units_file = self.write_units({"run": True, "reused": False, "reason": "1 Linux shard",
                                       "units": {"sync": {"run": True, "reason": "every unit runs"}},
                                       "fallbacks": {"changed-files-unknown": 1, "missing-pr-record": 1}})
        outcome = self.plan("--unit-decisions", units_file)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual({"changed-files-unknown": 3, "missing-pr-record": 1}, outcome.plan["fallbacks"])
        for part in ("custom", "dotnet-test"):
            self.assertIn(f"::notice title=ci-fallback::changed-files-unknown: `{part}` runs: the changed files are unknown", outcome.stdout)
        self.assertIn("Fallbacks: `changed-files-unknown` (3), `missing-pr-record` (1).", outcome.summary)

        unreadable = self.directory / "shared-lookup.json"
        unreadable.write_text("not json", encoding="utf-8")
        outcome = self.plan("--unit-decisions", units_file, "--shared-lookup", str(unreadable))
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual({"changed-files-unknown": 1, "missing-pr-record": 1, "unreadable-shared-digests": 2}, outcome.plan["fallbacks"])
        self.assertIn("::notice title=ci-fallback::unreadable-shared-digests: `custom` runs: `part:custom` digest could not be compared", outcome.stdout)
        self.assertIn("`unreadable-shared-digests` (2)", outcome.summary)

    def test_the_plan_adds_the_hygiene_fallbacks_that_hygiene_changes_counted(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    paths: [ci/]\n", "ci/check.sh": "exit 0\n"})
        head = self.commit({"README.md": "2\n"})
        counted = self.directory / "hygiene-fallbacks.json"
        counted.write_text(json.dumps({"gitleaks-range-unknown": 1, "hygiene-changed-files-unknown": 1, "ignored": 0}), encoding="utf-8")
        outcome = self.plan("--base", base, "--head", head, "--hygiene-fallbacks", str(counted))
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual({"gitleaks-range-unknown": 1, "hygiene-changed-files-unknown": 1}, outcome.plan["fallbacks"])
        self.assertIn("Fallbacks: `gitleaks-range-unknown` (1), `hygiene-changed-files-unknown` (1).", outcome.summary)
        for text in ("not json", "[1]"):
            with self.subTest(text=text):
                counted.write_text(text, encoding="utf-8")
                outcome = self.plan("--base", base, "--head", head, "--hygiene-fallbacks", str(counted))
                self.assertEqual(0, outcome.status, outcome.summary)
                self.assertNotIn("fallbacks", outcome.plan)

    def test_a_plan_without_a_fallback_records_none(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    paths: [ci/]\n", "ci/check.sh": "exit 0\n"})
        head = self.commit({"README.md": "2\n"})
        outcome = self.plan("--base", base, "--head", head)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertNotIn("fallbacks", outcome.plan)
        self.assertNotIn("ci-fallback", outcome.stdout)

    def test_unit_decisions_that_run_nothing_mark_suite_selection_as_not_running_or_taken_over(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  suite-selection:\n    suites: tests/suites.json\n"})
        reused_file = self.write_units({
            "run": False,
            "reused": True,
            "reason": "2 passed units taken over",
            "units": {"sync": {"run": False, "reused": True, "reason": "reuses the passed result of run 9"}},
        })
        reused = self.plan("--unit-decisions", reused_file)
        self.assertEqual(0, reused.status, reused.summary)
        self.assertIs(False, reused.plan["parts"]["suite-selection"]["run"])
        self.assertIs(True, reused.plan["parts"]["suite-selection"]["reused"])
        self.assertEqual("2 passed units taken over", reused.plan["parts"]["suite-selection"]["reason"])

        skipped_file = self.write_units({
            "run": False,
            "reused": False,
            "reason": "no suites selected",
            "units": {"sync": {"run": False, "reason": "no read changed"}},
        })
        skipped = self.plan("--unit-decisions", skipped_file)
        self.assertEqual(0, skipped.status, skipped.summary)
        self.assertIs(False, skipped.plan["parts"]["suite-selection"]["run"])
        self.assertNotIn("reused", skipped.plan["parts"]["suite-selection"])
        self.assertEqual("no suites selected", skipped.plan["parts"]["suite-selection"]["reason"])

    def test_unit_decisions_from_a_moved_digest_override_an_identical_push_lookup_for_suite_selection(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n  suite-selection:\n    suites: tests/suites.json\n"})
        head = self.commit({"README.md": "x\n"})
        lookup = self.directory / "push-lookup.json"
        lookup.write_text(json.dumps({"case": "identical", "head": head, "landing_base": base, "pull_request": 5, "reason": "identical",
                                      "last_passed": {"commit": base, "run": 1}}), encoding="utf-8")
        units_file = self.write_units({
            "run": True,
            "reused": False,
            "reason": "every suite runs: shared digest moved",
            "units": {"sync": {"run": True, "reason": "every suite runs: shared digest moved"}},
        })
        outcome = self.plan("--lookup", str(lookup), "--unit-decisions", units_file)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["suite-selection"]["run"])
        self.assertNotIn("reused", outcome.plan["parts"]["suite-selection"])


class _FakeGitHubApi(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, object]] = {}

    def do_GET(self) -> None:
        status, payload = self.routes.get(self.path, (404, {"message": "not found"}))
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class EditedPullRequestTests(PipelineFixture):
    def setUp(self) -> None:
        super().setUp()
        self.schemas = SCHEMAS
        self.routes: dict[str, tuple[int, object]] = {}
        handler = type("Handler", (_FakeGitHubApi,), {"routes": self.routes})
        server = StandInServer(handler)
        self.addCleanup(server.close)
        self.api_url = server.url

    def plan_edited(self, base: str, head: str, run_id: int = 200):
        return self.plan("--base", base, "--head", head, "--compare", "merge-base",
                         "--event", "pull_request", "--event-action", "edited", "--run-id", str(run_id))

    def wait_for_code(self, head: str, advance=lambda _: None):
        now = 0.0

        def sleep(seconds):
            nonlocal now
            now += seconds
            advance(now)

        output = self.directory / "wait-output"
        output.unlink(missing_ok=True)
        env = {"GITHUB_API_URL": self.api_url, "GITHUB_REPOSITORY": "example/repo", "NO_PROXY": "127.0.0.1,localhost"}
        with mock.patch.dict(os.environ, env), mock.patch("plan.monotonic", side_effect=lambda: now, create=True), \
                mock.patch("plan.sleep", side_effect=sleep, create=True):
            outcome = self.run_program("wait-for-code", "--head", head, "--pull-request", "12", "--run-id", "200",
                                       "--workflow-ref", "example/repo/.github/workflows/ci.yml@refs/pull/12/merge",
                                       "--github-output", str(output))
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr)
        return output.read_text(encoding="utf-8").strip().split("=", 1)[1]

    def wait_need(self, head: str, advance=lambda _: None) -> dict:
        return {"result": "success", "outputs": {"code-results": self.wait_for_code(head, advance)}}

    def test_queued_edit_is_not_selected_and_final_verdict_waits_for_the_code_verdict(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n"})
        head = self.commit({"README.md": "hi\n"})
        runs_path = f"/repos/example/repo/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=100"
        edit_jobs_path = "/repos/example/repo/actions/runs/190/jobs?per_page=100"
        code_jobs_path = "/repos/example/repo/actions/runs/100/jobs?per_page=100"
        edit = {"id": 190, "head_sha": head, "status": "queued", "conclusion": None}
        code = {"id": 100, "head_sha": head, "status": "queued", "conclusion": None}
        self.routes[edit_jobs_path] = (200, {"jobs": [{"name": "ci / plan", "steps": []}]})
        self.routes[code_jobs_path] = (200, {"jobs": []})
        self.routes[runs_path] = (200, {"workflow_runs": [edit, code]})
        pauses = []

        def advance(now):
            pauses.append(now)
            if len(pauses) == 1:
                self.routes[edit_jobs_path][1]["jobs"][0]["name"] = "ci / plan (edited pull request)"
            elif len(pauses) == 2:
                code["status"] = "in_progress"
                self.routes[code_jobs_path][1]["jobs"] = [{"name": "ci / plan (PR #12)", "conclusion": "success"},
                                                          {"name": "ci / verdict", "status": "in_progress"}]
            elif len(pauses) == 3:
                code.update(status="completed", conclusion="success")
            elif len(pauses) == 4:
                self.routes[code_jobs_path][1]["jobs"][1].update(status="completed", conclusion="success")

        result = self.wait_for_code(head, advance)
        self.assertEqual(4, len(pauses))
        self.assertEqual({"run_id": 100, "passed": True, "failures": []}, json.loads(result))
        plan = self.plan_edited(base, head)
        self.assertFalse(plan.plan["parts"]["custom"]["run"])
        needs = {
            "plan": {"result": "success", "outputs": {"plan": plan.outputs["plan"]}},
            "wait-for-code": {"result": "success", "outputs": {"code-results": result}},
            "repository-hygiene": {"result": "failure", "outputs": hygiene_steps(title="failure", pr_references="success")},
        }
        verdict = self.verdict(needs)
        self.assertEqual(1, verdict.status)
        self.assertIn("the pull request title", verdict.summary)
        needs["repository-hygiene"]["outputs"] = hygiene_steps(title="success", pr_references="failure")
        verdict = self.verdict(needs)
        self.assertEqual(1, verdict.status)
        self.assertIn("the references in the pull request title and description", verdict.summary)
        needs["repository-hygiene"]["result"] = "success"
        needs["repository-hygiene"]["outputs"] = hygiene_steps(title="success", pr_references="success")
        self.assertEqual(0, self.verdict(needs).status)

    def test_an_edited_run_runs_only_title_and_description_checks_and_takes_over_passed_head_results(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n  suite-selection:\n    suites: tests/suites.json\n"})
        head = self.commit({"src/app.py": "print(1)\n"})
        self.routes[f"/repos/example/repo/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=100"] = (
            200,
            {"workflow_runs": [
                {"id": 200, "status": "in_progress", "conclusion": None, "head_sha": head},
                {"id": 100, "status": "completed", "conclusion": "success", "head_sha": head},
            ]},
        )
        self.routes["/repos/example/repo/actions/runs/100/jobs?per_page=100"] = (
            200,
            {"jobs": [
                {"name": "ci / plan", "status": "completed", "conclusion": "success",
                 "steps": [{"name": "Decide which checks the changed files can affect", "conclusion": "success"}]},
                {"name": "ci / repository-hygiene", "status": "completed", "conclusion": "success", "steps": []},
                {"name": "ci / custom", "status": "completed", "conclusion": "success", "steps": []},
                {"name": "ci / verdict", "status": "completed", "conclusion": "success", "steps": []},
            ]},
        )
        outcome = self.plan_edited(base, head, run_id=200)
        self.assertEqual(0, outcome.status, outcome.stdout + outcome.stderr + outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["repository-hygiene"]["run"])
        self.assertIs(False, outcome.plan["parts"]["custom"]["run"])
        self.assertTrue(outcome.plan["wait-for-code"])
        self.assertIs(False, outcome.plan["parts"]["suite-selection"]["run"])
        self.assertNotIn("head-results", outcome.plan)
        timeouts = outcome.plan["timeouts"]
        self.assertEqual(12, timeouts["verdict"])
        self.assertGreater(
            timeouts["wait-for-code"],
            timeouts["plan"] + max(timeouts["suite-selection-linux"], timeouts["suite-selection-windows"])
            + timeouts["verdict"] + 5,
        )
        self.routes[f"/repos/example/repo/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=100"][1]["workflow_runs"][1]["pull_requests"] = [{"number": 12}]

        needs = {
            "plan": {"result": "success", "outputs": {"plan": outcome.outputs["plan"]}},
            "wait-for-code": self.wait_need(head),
            "repository-hygiene": {"result": "success", "outputs": {}},
            "custom": {"result": "skipped", "outputs": {}},
            "suite-selection-jobs": {"result": "skipped", "outputs": {}},
        }
        verdict = self.verdict(needs)
        self.assertEqual(0, verdict.status, verdict.stdout + verdict.summary)
        self.assertIn("code result from run 100", verdict.summary)
        del needs["wait-for-code"]
        self.assertIn("the wait for code results did not succeed", self.verdict(needs).summary)

    def test_an_edited_run_carries_a_failed_code_check_of_the_same_head_into_the_verdict(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  python-test:\n    projects:\n      - python-version: '3.14'\n"})
        head = self.commit({"app.py": "x = 1\n"})
        self.routes[f"/repos/example/repo/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=100"] = (
            200,
            {"workflow_runs": [{"id": 100, "status": "queued", "conclusion": None, "head_sha": head}]},
        )
        self.routes["/repos/example/repo/actions/runs/100/jobs?per_page=100"] = (
            200,
            {"jobs": [
                {"name": "ci / plan (PR #12)", "status": "completed", "conclusion": "success",
                 "steps": [{"name": "Decide which checks the changed files can affect", "conclusion": "success"}]},
                {"name": "ci / repository-hygiene", "status": "completed", "conclusion": "success", "steps": []},
                {"name": "ci / python-test (., 3.14)", "status": "completed", "conclusion": "failure", "steps": []},
                {"name": "ci / verdict", "status": "completed", "conclusion": "failure", "steps": []},
            ]},
        )
        outcome = self.plan_edited(base, head)
        self.assertEqual(0, outcome.status, outcome.summary)

        def finish(_):
            self.routes[f"/repos/example/repo/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=100"][1]["workflow_runs"][0].update(status="completed", conclusion="failure")

        verdict = self.verdict({
            "plan": {"result": "success", "outputs": {"plan": outcome.outputs["plan"]}},
            "wait-for-code": self.wait_need(head, finish),
            "repository-hygiene": {"result": "success", "outputs": {}},
            "python-test": {"result": "skipped", "outputs": {}},
        })
        self.assertEqual(1, verdict.status)
        self.assertIn("`ci / python-test (., 3.14)` ended failure in run 100", verdict.summary)

    def test_an_edited_run_carries_a_failed_hygiene_code_step_but_clears_a_fixed_title_or_reference_failure(self) -> None:
        self.commit({CONFIGURATION: "version: 1\n"})
        head = self.commit({"README.md": "hi\n"})
        self.routes[f"/repos/example/repo/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=100"] = (
            200,
            {"workflow_runs": [{"id": 100, "status": "completed", "conclusion": "failure", "head_sha": head}]},
        )
        # Subcase A: Gitleaks failed -> stays failed
        self.routes["/repos/example/repo/actions/runs/100/jobs?per_page=100"] = (
            200,
            {"jobs": [
                {"name": "ci / plan (PR #12)", "status": "completed", "conclusion": "success",
                 "steps": [{"name": "Decide which checks the changed files can affect", "conclusion": "success"}]},
                {"name": "ci / repository-hygiene", "status": "completed", "conclusion": "failure",
                 "steps": [{"name": "Run the hygiene checks", "conclusion": "failure"}]},
                {"name": "ci / verdict", "status": "completed", "conclusion": "failure"},
            ]},
        )
        failed_gitleaks = json.loads(self.wait_for_code(head))
        self.assertFalse(failed_gitleaks["passed"])
        self.assertIn("did not pass its verdict", failed_gitleaks["failures"][0])

        # Subcase B: Only title and reference checks failed -> cleared when edited run passes both
        self.routes["/repos/example/repo/actions/runs/100/jobs?per_page=100"] = (
            200,
            {"jobs": [
                {"name": "ci / plan (PR #12)", "status": "completed", "conclusion": "failure",
                 "steps": [{"name": "Decide which checks the changed files can affect", "conclusion": "success"},
                          {"name": "Check the references in the pull request title and description", "conclusion": "failure"}]},
                {"name": "ci / repository-hygiene", "status": "completed", "conclusion": "failure",
                 "steps": [{"name": "Run the hygiene checks", "conclusion": "failure"}]},
                {"name": "ci / verdict", "status": "completed", "conclusion": "failure"},
            ]},
        )
        jobs = self.routes["/repos/example/repo/actions/runs/100/jobs?per_page=100"][1]["jobs"]
        self.assertIn("did not pass its verdict", json.loads(self.wait_for_code(head))["failures"][0])

        evidence = self.directory / "verdict-output"
        needs = self.directory / "needs.json"
        plan = {"parts": {"repository-hygiene": {"run": True}, "custom": {"run": True}}}
        code_needs = {
            "plan": {"result": "success", "outputs": {"plan": json.dumps(plan)}},
            "repository-hygiene": {"result": "failure", "outputs": hygiene_steps(title="failure", gitleaks="success")},
            "custom": {"result": "skipped", "outputs": {}},
        }
        needs.write_text(json.dumps(code_needs), encoding="utf-8")
        outcome = self.run_program("verdict", "--needs", str(needs), "--github-output", str(evidence))
        self.assertEqual(1, outcome.status)
        self.assertIn("`custom` ended skipped", outcome.summary)
        self.assertFalse(evidence.exists())

        code_needs["custom"]["result"] = "success"
        needs.write_text(json.dumps(code_needs), encoding="utf-8")
        outcome = self.run_program("verdict", "--needs", str(needs), "--github-output", str(evidence))
        self.assertEqual(1, outcome.status)
        self.assertEqual("text-only-failure=true\n", evidence.read_text(encoding="utf-8"))
        jobs[-1]["steps"] = [{"name": "Record that only the pull request text checks failed", "conclusion": "success"}]
        title_only = json.loads(self.wait_for_code(head))
        self.assertTrue(title_only["passed"])
        jobs[0]["steps"].append(
            {"name": "Check the references to repositories of the owner", "conclusion": "failure"})
        failed_references = json.loads(self.wait_for_code(head))
        self.assertFalse(failed_references["passed"])
        self.assertIn("`Check the references to repositories of the owner`", failed_references["failures"][0])

    def test_an_edit_skips_earlier_edits_and_cancelled_runs_and_reports_expired_wait_or_missing_code_run(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\n"})
        head = self.commit({"README.md": "hi\n"})
        runs_path = f"/repos/example/repo/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=100"
        self.routes[runs_path] = (
            200,
            {"workflow_runs": [
                {"id": 150, "status": "completed", "conclusion": "cancelled", "head_sha": head},
                {"id": 140, "status": "completed", "conclusion": "failure", "head_sha": head},
                {"id": 130, "status": "completed", "conclusion": "success", "head_sha": head},
                {"id": 100, "status": "completed", "conclusion": "success", "head_sha": head, "pull_requests": [{"number": 12}]},
            ]},
        )
        self.routes["/repos/example/repo/actions/runs/140/jobs?per_page=100"] = (
            200,
            {"jobs": [
                {"name": "ci / plan", "status": "completed", "conclusion": "success",
                 "steps": [{"name": "Decide which checks the changed files can affect", "conclusion": "skipped"}]},
                {"name": "ci / repository-hygiene", "status": "completed", "conclusion": "failure",
                 "steps": [{"name": "Check the pull request title", "conclusion": "failure"}]},
            ]},
        )
        self.routes["/repos/example/repo/actions/runs/130/jobs?per_page=100"] = (
            200, {"jobs": [{"name": "ci / plan (PR #13)"}]},
        )
        self.routes["/repos/example/repo/actions/runs/100/jobs?per_page=100"] = (
            200,
            {"jobs": [
                {"name": "ci / plan", "status": "completed", "conclusion": "success",
                 "steps": [{"name": "Decide which checks the changed files can affect", "conclusion": "success"}]},
                {"name": "ci / repository-hygiene", "status": "completed", "conclusion": "success", "steps": []},
                {"name": "ci / verdict", "status": "completed", "conclusion": "success"},
            ]},
        )
        self.assertEqual({"run_id": 100, "passed": True, "failures": []}, json.loads(self.wait_for_code(head)))

        # The virtual clock advances without a runner minute passing.
        self.routes[runs_path] = (200, {"workflow_runs": [{"id": 101, "status": "in_progress", "conclusion": None, "head_sha": head}]})
        self.routes["/repos/example/repo/actions/runs/101/jobs?per_page=100"] = (
            200,
            {"jobs": [{"name": "ci / plan (PR #12)", "status": "completed", "conclusion": "success"}]},
        )
        plan = self.plan_edited(base, head)
        needs = {
            "plan": {"result": "success", "outputs": {"plan": plan.outputs["plan"]}},
            "repository-hygiene": {"result": "success", "outputs": {}},
            "wait-for-code": self.wait_need(head),
        }
        verdict = self.verdict(needs)
        self.assertEqual(1, verdict.status)
        self.assertIn("the wait for code results", verdict.summary)
        self.assertIn("expired after 42 minutes: code run 101 is still in_progress", verdict.summary)

        self.routes[runs_path] = (200, {"workflow_runs": []})
        needs["wait-for-code"] = self.wait_need(head)
        verdict = self.verdict(needs)
        self.assertEqual(1, verdict.status)
        self.assertIn("no eligible code run found for pull request #12", verdict.summary)

    def test_a_legacy_code_run_without_pr_metadata_must_prove_its_pull_request_with_tested_state(self) -> None:
        head = self.commit({CONFIGURATION: "version: 1\n"})
        self.routes[f"/repos/example/repo/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=100"] = (
            200, {"workflow_runs": [{"id": 100, "head_sha": head, "status": "completed", "conclusion": "success"}]},
        )
        self.routes["/repos/example/repo/actions/runs/100/jobs?per_page=100"] = (200, {"jobs": [
            {"name": "ci / plan", "conclusion": "success",
             "steps": [{"name": "Record the checked-out commit and tree", "conclusion": "success"}]},
            {"name": "ci / verdict", "status": "completed", "conclusion": "success"},
        ]})
        self.routes["/repos/example/repo/actions/runs/100/artifacts?name=tested-state"] = (
            200, {"artifacts": [{"id": 501, "name": "tested-state", "expired": False}]},
        )

        for number, passed in ((13, False), (12, True)):
            with self.subTest(pull_request=number):
                data = io.BytesIO()
                with zipfile.ZipFile(data, "w") as artifact:
                    artifact.writestr("tested-state.json", json.dumps({
                        "version": 1, "pull_request": number, "head": head, "run_id": 100,
                        "tested_merge": "a" * 40, "tested_base": "b" * 40, "tree": "c" * 40,
                    }))
                self.routes["/repos/example/repo/actions/artifacts/501/zip"] = (200, data.getvalue())
                result = json.loads(self.wait_for_code(head))
                self.assertIs(passed, result["passed"])
                if not passed:
                    self.assertIn("tested-state", result["failures"][0])


class HygienePlaceTests(PipelineFixture):
    def test_hygiene_runs_in_the_planning_job_only_when_the_plan_starts_no_other_job(self) -> None:
        self.schemas = SCHEMAS
        custom = "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    paths: [src/]\n"
        suites = "version: 1\nparts:\n  suite-selection:\n    suites: tests/suites.json\n"
        units = self.directory / "unit-decisions.json"

        def decisions(run: bool, reused: bool = False) -> tuple[str, ...]:
            units.write_text(json.dumps({"run": run, "reused": reused, "reason": "decided", "units": {}}), encoding="utf-8")
            return "--unit-decisions", str(units)

        for case, configuration, changed, options, place in (
                ("no part switched on", "version: 1\n", "README.md", (), "plan"),
                ("no changed path of a part", custom, "README.md", (), "plan"),
                ("a selected part", custom, "src/app.py", (), "repository-hygiene"),
                ("selected suites", suites, "README.md", (True,), "repository-hygiene"),
                ("no suite selected", suites, "README.md", (False,), "plan"),
                ("every suite taken over", suites, "README.md", (False, True), "plan"),
                ("an edit, whose wait is a job", custom, "README.md", ("edited",), "repository-hygiene")):
            with self.subTest(case):
                base = self.commit({CONFIGURATION: configuration, "README.md": f"before {case}\n", "src/app.py": f"before {case}\n"})
                head = self.commit({changed: f"after {case}\n"})
                arguments = ("--event", "pull_request", "--event-action", "edited") if options == ("edited",) else decisions(*options) if options else ()
                outcome = self.plan("--base", base, "--head", head, "--compare", "direct", *arguments)
                self.assertEqual(0, outcome.status, outcome.summary)
                self.assertEqual((True, place), tuple(outcome.plan["parts"]["repository-hygiene"][key] for key in ("run", "job")))

    def test_every_part_runs_beside_hygiene_when_the_changed_files_are_unknown(self) -> None:
        self.schemas = SCHEMAS
        self.commit({CONFIGURATION: "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n    paths: [src/]\n"})
        self.assertEqual("repository-hygiene", self.plan().plan["parts"]["repository-hygiene"]["job"])


class TimeLimitTests(PipelineFixture):
    def test_the_plan_sets_a_positive_timeout_minutes_for_every_job_of_the_pipeline(self) -> None:
        self.schemas = SCHEMAS
        self.commit({CONFIGURATION: "version: 1\nparts:\n  suite-selection:\n    suites: tests/suites.json\n"})
        outcome = self.plan()
        self.assertEqual(0, outcome.status, outcome.summary)
        timeouts = outcome.plan["timeouts"]
        expected_jobs = {
            "plan", "custom", "dotnet-build", "dotnet-test", "dotnet-verify", "fs25-verify", "node-test", "powershell-test", "python-test", "python-verify",
            "repository-hygiene", "suite-selection-linux", "suite-selection-windows",
            "verdict",
        }
        self.assertEqual(expected_jobs, set(timeouts))
        self.assertNotIn("wait-for-code", outcome.plan)
        self.assertEqual(12, timeouts["verdict"])
        for job, minutes in timeouts.items():
            with self.subTest(job=job):
                self.assertIsInstance(minutes, int)
                self.assertNotIsInstance(minutes, bool)
                self.assertGreater(minutes, 0)

    def test_the_plan_sets_timeouts_for_another_shared_workflow_s_jobs(self) -> None:
        self.schemas = SCHEMAS
        self.commit({CONFIGURATION: "version: 1\n"})
        outcome = self.plan("--shared-workflow", "automation.yml")
        self.assertEqual(0, outcome.status, outcome.summary)
        timeouts = outcome.plan["timeouts"]
        self.assertIn("plan", timeouts)
        for part in outcome.plan["parts"]:
            self.assertIn(part, timeouts)
            self.assertGreater(timeouts[part], 0)


if __name__ == "__main__":
    unittest.main()
