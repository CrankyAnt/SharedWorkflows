"""The plan of the pipeline on fixture consumers: which configuration files it accepts, which parts run on which
changes, and what it reports as switched off or newly registered compared with the base."""

from __future__ import annotations

import http.server
import io
import json
import os
import unittest
import zipfile
from unittest import mock

from tests.pipeline_fixtures import CONFIGURATION, FIXTURE_PARTS, SCHEMAS, Outcome, PipelineFixture, git, hygiene_steps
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


class PartDecisionTests(PipelineFixture):
    CONFIGURATION_WITH_PATHS = 'version: 1\nparts:\n  fixture-test:\n    paths: ["src/", "tests/**/*.py", pyproject.toml, "docs/*.md"]\n'

    def decision(self, outcome, part: str = "fixture-test") -> tuple[bool, str]:
        self.assertEqual(0, outcome.status, outcome.summary)
        return outcome.plan["parts"][part]["run"], outcome.plan["parts"][part]["reason"]

    def test_a_part_that_always_runs_runs_whatever_the_configuration_says(self) -> None:
        for configuration in ("version: 1\n", "version: 1\nparts: {}\n", "version: 1\nparts:\n  fixture-build: {}\n"):
            with self.subTest(configuration=configuration):
                self.commit({CONFIGURATION: configuration})
                self.assertEqual((True, "always runs"), self.decision(self.plan(), "fixture-floor"))

    def test_the_configuration_file_cannot_state_a_part_that_always_runs(self) -> None:
        for value in (" {}", "\n    enabled: false", "\n    paths: [src/]", " false"):
            with self.subTest(value=value):
                self.commit({CONFIGURATION: f"version: 1\nparts:\n  fixture-floor:{value}\n"})
                outcome = self.plan()
                self.assertEqual(1, outcome.status)
                self.assertIn("parts.fixture-floor: always runs and has no settings; the configuration file cannot state it", outcome.summary)

    def test_a_part_that_the_configuration_does_not_state_does_not_run(self) -> None:
        self.commit({CONFIGURATION: "version: 1\n"})
        self.assertEqual((False, "switched off"), self.decision(self.plan()))

    def test_a_switched_on_part_without_paths_runs_on_every_change(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-build: {}\n"})
        head = self.commit({"notes.txt": "a note\n"})
        self.assertEqual((True, "switched on"), self.decision(self.plan("--base", base, "--head", head), "fixture-build"))

    def test_fs25_package_files_are_exact_and_cover_changes_to_the_declaration_and_shared_inputs(self) -> None:
        self.schemas = SCHEMAS
        configuration = 'version: 1\nparts:\n  fs25-verify:\n    files: [modDesc.xml, "scripts/[main].lua", New.lua]\n'
        base = self.commit({CONFIGURATION: configuration, "modDesc.xml": "<modDesc/>", "scripts/[main].lua": "-- old\n"})
        for label, files, runs in (
            ("addition", {"New.lua": "-- new\n"}, True),
            ("edit", {"scripts/[main].lua": "-- new\n"}, True),
            ("removal", {"scripts/[main].lua": None}, True),
            ("rename", {"scripts/[main].lua": None, "scripts/renamed.lua": "-- old\n"}, True),
            ("similar name", {"scripts/m.lua": "-- other\n"}, False),
            ("different case", {"new.lua": "-- other\n"}, False),
            ("declaration", {CONFIGURATION: configuration.replace("New.lua", "Other.lua")}, True),
            ("checker", {"actions/fs25-verify/verify.py": "# changed\n"}, True),
        ):
            with self.subTest(change=label):
                git(self.repository, "reset", "--quiet", "--hard", base)
                head = self.commit(files)
                run, reason = self.decision(self.plan("--base", base, "--head", head), "fs25-verify")
                self.assertEqual(runs, run, reason)
        git(self.repository, "reset", "--quiet", "--hard", base)
        head = self.commit({"README.md": "# Unrelated\n"})
        self.assertTrue(self.decision(self.plan(), "fs25-verify")[0])
        self.assertFalse(self.decision(self.plan("--event", "pull_request", "--event-action", "edited"), "fs25-verify")[0])

        lookup = self.directory / "shared-lookup.json"
        previous = {"part:fs25-verify": "a" * 64, "tool:luau-compile": "b" * 64, "tool:gitleaks": "c" * 64}
        for digest, runs in (("part:fs25-verify", True), ("tool:luau-compile", True), ("tool:gitleaks", False)):
            with self.subTest(digest=digest):
                lookup.write_text(json.dumps({"previous": previous, "digests": {**previous, digest: "d" * 64}}), encoding="utf-8")
                run, reason = self.decision(self.plan("--base", base, "--head", head, "--shared-lookup", str(lookup)), "fs25-verify")
                self.assertEqual(runs, run, reason)

    def test_fs25_package_selection_uses_the_configured_directory(self) -> None:
        self.schemas = SCHEMAS
        configuration = (
            "version: 1\nparts:\n  fs25-verify:\n    working-directory: Mods/[package]\n"
            "    files: [modDesc.xml, scripts/main.lua, new.lua]\n"
        )
        script = "Mods/[package]/scripts/main.lua"
        added = "Mods/[package]/new.lua"
        elsewhere = "Mods/Other/scripts/main.lua"
        base = self.commit({CONFIGURATION: configuration, "Mods/[package]/modDesc.xml": "<modDesc/>", script: "-- old\n"})
        for label, files, runs in (
            ("addition", {added: "-- new\n"}, True),
            ("edit", {script: "-- changed\n"}, True),
            ("removal", {script: None}, True),
            ("rename out", {script: None, elsewhere: "-- old\n"}, True),
            ("same entry elsewhere", {"scripts/main.lua": "-- elsewhere\n", elsewhere: "-- elsewhere\n"}, False),
            ("undeclared entry", {"Mods/[package]/scripts/other.lua": "-- other\n"}, False),
            ("different case", {"Mods/[package]/New.lua": "-- other\n"}, False),
            ("directory setting", {CONFIGURATION: configuration.replace("[package]", "Other")}, True),
        ):
            with self.subTest(change=label):
                git(self.repository, "reset", "--quiet", "--hard", base)
                head = self.commit(files)
                run, reason = self.decision(self.plan("--base", base, "--head", head), "fs25-verify")
                self.assertEqual(runs, run, reason)

    def test_a_part_with_paths_runs_only_when_a_changed_path_matches_them(self) -> None:
        base = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS, "src/app/main.py": "", "tests/unit/test_main.py": "", "docs/guide/use.md": ""})
        for path, runs in (("src/app/main.py", True), ("src/new.py", True), ("tests/unit/test_main.py", True), ("tests/unit/data.json", False),
                           ("pyproject.toml", True), ("docs/index.md", True), ("docs/guide/use.md", False), ("srcs/other.py", False),
                           ("pyproject.toml.bak", False), ("README.md", False)):
            with self.subTest(path=path):
                git(self.repository, "reset", "--quiet", "--hard", base)
                head = self.commit({path: "changed\n"})
                run, reason = self.decision(self.plan("--base", base, "--head", head))
                self.assertEqual(runs, run, reason)
                self.assertEqual(f"{path} changed" if runs else "no changed path matches its paths", reason)

    def test_a_removed_and_a_renamed_file_count_as_changes_of_their_paths(self) -> None:
        base = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS, "src/old.py": "one\ntwo\nthree\n", "other/keep.py": "four\nfive\nsix\n"})
        head = self.commit({"src/old.py": None})
        self.assertEqual((True, "src/old.py changed"), self.decision(self.plan("--base", base, "--head", head)))
        git(self.repository, "reset", "--quiet", "--hard", base)
        git(self.repository, "mv", "src/old.py", "other/moved.py")
        head = self.commit({})
        self.assertEqual((True, "src/old.py changed"), self.decision(self.plan("--base", base, "--head", head)))

    def test_a_pull_request_is_compared_with_its_merge_base_and_a_push_with_its_previous_head(self) -> None:
        fork_point = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS, "README.md": "one\n"})
        git(self.repository, "switch", "--quiet", "-c", "topic")
        head = self.commit({"README.md": "two\n"})
        git(self.repository, "switch", "--quiet", "main")
        base = self.commit({"src/app.py": "moved on\n"})
        self.assertEqual((False, "no changed path matches its paths"), self.decision(self.plan("--base", base, "--head", head, "--compare", "merge-base")))
        self.assertEqual((True, "src/app.py changed"), self.decision(self.plan("--base", fork_point, "--head", base, "--compare", "direct")))

    def test_a_part_with_paths_runs_when_the_changed_files_are_unknown(self) -> None:
        head = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS})
        for arguments in ((), ("--base", "0" * 40, "--head", head), ("--base", "1" * 40, "--head", head), ("--base", "", "--head", head)):
            with self.subTest(arguments=arguments):
                self.assertEqual((True, "the changed files are unknown"), self.decision(self.plan(*arguments)))

    def test_a_part_with_paths_runs_when_its_own_configuration_changed(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\n"})
        switched_on = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS})
        self.assertEqual((True, "its configuration changed"), self.decision(self.plan("--base", base, "--head", switched_on)))
        other_value = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS + "    level: high\n"})
        self.assertEqual((True, "its configuration changed"), self.decision(self.plan("--base", switched_on, "--head", other_value)))
        other_part = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS + "    level: high\n  fixture-build: {}\n"})
        self.assertEqual((False, "no changed path matches its paths"), self.decision(self.plan("--base", other_value, "--head", other_part)))

    def test_the_plan_gives_each_part_its_configuration(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-test:\n    level: high\n"})
        outcome = self.plan()
        self.assertEqual({"fixture-test": {"level": "high"}, "fixture-build": {}, "fixture-floor": {}},
                         {name: part["config"] for name, part in outcome.plan["parts"].items()})


class PowerShellPlanTests(PipelineFixture):
    CONFIG = """\
        version: 1
        parts:
          powershell-test:
            scripts:
              - script: checks/second.ps1
                paths: [shared/, data/**/input?.json]
              - script: checks/first.ps1
                paths: [shared/]
              - script: checks/standalone.ps1
                paths: []
        """

    def setUp(self) -> None:
        super().setUp()
        self.schemas = SCHEMAS
        self.base = self.commit({CONFIGURATION: self.CONFIG, "checks/first.ps1": "", "checks/second.ps1": "",
                                 "checks/standalone.ps1": "", "shared/helper.ps1": "", "data/input1.json": "{}"})

    def plan_for(self, head: str, *options: str) -> Outcome:
        outcome = self.plan("--base", self.base, "--head", head, *options)
        self.assertEqual(0, outcome.status, outcome.stdout)
        return outcome

    def test_each_script_runs_on_its_own_path_or_declared_inputs_in_configuration_order(self) -> None:
        for change, selected in (
            ({"checks/standalone.ps1": "# changed"}, ["checks/standalone.ps1"]),
            ({"data/more/input2.json": "{}"}, ["checks/second.ps1"]),
            ({"data/input1.json": None}, ["checks/second.ps1"]),
            ({"data/input1.json": None, "other/moved.json": "{}"}, ["checks/second.ps1"]),
            ({"shared/helper.ps1": "# changed"}, ["checks/second.ps1", "checks/first.ps1"]),
            ({"README.md": "changed"}, []),
        ):
            with self.subTest(change=change):
                git(self.repository, "reset", "--quiet", "--hard", self.base)
                outcome = self.plan_for(self.commit(change))
                part = outcome.plan["parts"]["powershell-test"]
                self.assertEqual(selected, part["selected-scripts"])
                self.assertIs(bool(selected), part["run"])
                self.assertEqual(["checks/second.ps1", "checks/first.ps1", "checks/standalone.ps1"], list(part["scripts"]))
                for script, decision in part["scripts"].items():
                    self.assertIn(f"| `{script}` | {'yes' if script in selected else 'no'} | {decision['reason']} |", outcome.summary)
                    if script not in selected:
                        self.assertEqual("no changed path matches its inputs", decision["reason"])

    def test_only_changed_entries_and_entries_with_unknown_inputs_run_on_an_unrelated_change(self) -> None:
        config = self.CONFIG.replace("paths: [shared/, data/**/input?.json]", "paths: [shared/, other/]")
        config = config.replace("                paths: [shared/]\n", "")
        outcome = self.plan_for(self.commit({CONFIGURATION: config, "README.md": "changed"}))
        part = outcome.plan["parts"]["powershell-test"]
        self.assertEqual(["checks/second.ps1", "checks/first.ps1"], part["selected-scripts"])
        self.assertEqual("its configuration changed", part["scripts"]["checks/second.ps1"]["reason"])
        self.assertEqual("inputs unknown", part["scripts"]["checks/first.ps1"]["reason"])
        self.assertIn("`checks/first.ps1`: inputs unknown", outcome.summary)
        self.assertEqual(1, outcome.plan["fallbacks"]["inputs-unknown"])

    def test_unknown_changed_paths_select_all_entries(self) -> None:
        outcome = self.plan()
        self.assertEqual(0, outcome.status, outcome.stdout)
        part = outcome.plan["parts"]["powershell-test"]
        self.assertEqual(list(part["scripts"]), part["selected-scripts"])
        self.assertEqual({"the changed files are unknown"}, {row["reason"] for row in part["scripts"].values()})

    def test_duplicate_script_paths_are_rejected_even_with_different_inputs(self) -> None:
        self.commit({CONFIGURATION: self.CONFIG.replace("checks/standalone.ps1", "checks/first.ps1")})
        outcome = self.plan()
        self.assertEqual(1, outcome.status)
        self.assertIn("parts.powershell-test.scripts[2].script: names checks/first.ps1 more than once", outcome.summary)

    def test_the_array_is_nonempty_and_script_paths_are_canonical_relative_ps1_paths(self) -> None:
        for yaml, field in (
            ("scripts: []", "scripts"),
            *[(f"scripts: [{{script: {json.dumps(script)}}}]", "scripts[0].script")
              for script in ("/checks/test.ps1", "C:/test.ps1", "checks/../test.ps1", "./test.ps1",
                             "checks//test.ps1", "checks/test.sh")],
        ):
            with self.subTest(yaml=yaml):
                self.commit({CONFIGURATION: f"version: 1\nparts:\n  powershell-test:\n    {yaml}\n"})
                outcome = self.plan()
                self.assertEqual(1, outcome.status)
                self.assertIn(f"parts.powershell-test.{field}:", outcome.summary)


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

    def test_an_identical_tree_push_turns_off_every_non_always_part_including_parts_without_paths(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  fixture-build: {}\n  fixture-test:\n    paths: [src/]\n", "src/a.py": "1\n"})
        head = self.commit({"src/a.py": "2\n"})
        lookup = self.write_lookup({"case": "identical", "head": head, "landing_base": base, "pull_request": 12, "reason": "identical tree"})
        outcome = self.plan("--lookup", lookup)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertTrue(outcome.plan["compared"])
        for part in ("fixture-build", "fixture-test"):
            with self.subTest(part=part):
                self.assertIs(False, outcome.plan["parts"][part]["run"])
                self.assertIs(True, outcome.plan["parts"][part]["reused"])
                self.assertIn("#12", outcome.plan["parts"][part]["reason"])
        self.assertIs(True, outcome.plan["parts"]["fixture-floor"]["run"])

    def test_an_identical_tree_push_with_the_real_schema_turns_off_language_and_test_parts(self) -> None:
        self.schemas = SCHEMAS
        config = """\
            version: 1
            parts:
              custom:
                script: ci/check.sh
              python-verify:
                projects:
                  - python-version: "3.14"
              python-test:
                projects:
                  - python-version: "3.14"
              dotnet-test:
                projects:
                  - sdk-version: "10.0.x"
                    project: App.Tests.csproj
              node-test:
                projects:
                  - working-directory: web
              suite-selection:
                suites: tests/suites.json
            """
        base = self.commit({CONFIGURATION: config, "src/app.py": "1\n"})
        head = self.commit({"src/app.py": "2\n"})
        lookup = self.write_lookup({"case": "identical", "head": head, "landing_base": base, "pull_request": 42, "reason": "identical tree"})
        outcome = self.plan("--lookup", lookup)
        self.assertEqual(0, outcome.status, outcome.summary)
        for part in ("custom", "python-verify", "python-test", "dotnet-test", "node-test", "suite-selection"):
            with self.subTest(part=part):
                self.assertIs(False, outcome.plan["parts"][part]["run"])
                self.assertIs(True, outcome.plan["parts"][part]["reused"])
        self.assertIs(True, outcome.plan["parts"]["repository-hygiene"]["run"])

    def test_an_identical_tree_push_compares_part_digests_with_tested_digests_not_the_default_branch_record(self) -> None:
        self.schemas = SCHEMAS
        config = """\
            version: 1
            parts:
              custom:
                script: ci/check.sh
                paths: [ci/]
              dotnet-test:
                projects:
                  - sdk-version: "10.0.x"
                    project: tests/App.Tests.csproj
                paths: [tests/]
              node-test:
                projects:
                  - working-directory: web
                paths: [web/]
            """
        base = self.commit({CONFIGURATION: config, "ci/check.sh": "exit 0\n", "tests/App.Tests.csproj": "<Project />\n", "web/package.json": "{}\n"})
        head = self.commit({"ci/check.sh": "exit 0\n# edit\n"})
        digests_a = {"part:custom": "a" * 64, "part:dotnet-test": "b" * 64, "part:node-test": "c" * 64}
        digests_b = {**digests_a, "part:dotnet-test": "9" * 64}
        shared = self.directory / "shared-lookup.json"

        # Current digests equal tested digests and differ from the previous default-branch record -> every part is taken
        # over (no double work after a v1 move and a passing PR run).
        shared.write_text(json.dumps({"digests": digests_b, "previous": digests_a}), encoding="utf-8")
        lookup = self.write_lookup({"case": "identical", "head": head, "landing_base": base, "pull_request": 42,
                                    "tested_digests": digests_b, "reason": "identical tree"})
        outcome = self.plan("--lookup", lookup, "--shared-lookup", str(shared))
        self.assertEqual(0, outcome.status, outcome.summary)
        for part in ("custom", "dotnet-test", "node-test"):
            self.assertIs(False, outcome.plan["parts"][part]["run"], part)
            self.assertIs(True, outcome.plan["parts"][part]["reused"], part)
        self.assertEqual(digests_b, outcome.plan["digests"], "a later landing reads the digests of this run from its plan")
        self.assertNotIn("fallbacks", outcome.plan)

        # Current digests differ from tested digests (e.g. a v1 rollback back to the previous default-branch record
        # after the PR passed under newer digests) -> moved part runs, unaffected parts stay taken over.
        shared.write_text(json.dumps({"digests": digests_a, "previous": digests_a}), encoding="utf-8")
        lookup = self.write_lookup({"case": "identical", "head": head, "landing_base": base, "pull_request": 42,
                                    "tested_digests": digests_b, "reason": "identical tree"})
        outcome = self.plan("--lookup", lookup, "--shared-lookup", str(shared))
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["dotnet-test"]["run"])
        self.assertNotIn("reused", outcome.plan["parts"]["dotnet-test"])
        self.assertIn("part:dotnet-test", outcome.plan["parts"]["dotnet-test"]["reason"])
        for part in ("custom", "node-test"):
            self.assertIs(False, outcome.plan["parts"][part]["run"], part)
            self.assertIs(True, outcome.plan["parts"][part]["reused"], part)

        # Missing digest on either side (present in T, missing in D) counts as moved.
        shared.write_text(json.dumps({"digests": {"part:custom": "a" * 64, "part:node-test": "c" * 64}, "previous": digests_a}), encoding="utf-8")
        lookup = self.write_lookup({"case": "identical", "head": head, "landing_base": base, "pull_request": 42,
                                    "tested_digests": digests_a, "reason": "identical tree"})
        outcome = self.plan("--lookup", lookup, "--shared-lookup", str(shared))
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["dotnet-test"]["run"])
        self.assertIs(False, outcome.plan["parts"]["custom"]["run"])

        # Absent or unreadable tested_digests -> every part with a digest runs and counts unreadable-tested-digests.
        shared.write_text(json.dumps({"digests": digests_a, "previous": digests_a}), encoding="utf-8")
        for bad_tested in (None, {}, "not-a-dict", {"part:custom": "not-hex"}):
            with self.subTest(tested_digests=bad_tested):
                lookup = self.write_lookup({"case": "identical", "head": head, "landing_base": base, "pull_request": 42,
                                            "tested_digests": bad_tested, "reason": "identical tree"})
                outcome = self.plan("--lookup", lookup, "--shared-lookup", str(shared))
                self.assertEqual(0, outcome.status, outcome.summary)
                for part in ("custom", "dotnet-test", "node-test"):
                    self.assertIs(True, outcome.plan["parts"][part]["run"], part)
                self.assertEqual({"unreadable-tested-digests": 3}, outcome.plan["fallbacks"])
                self.assertIn("::notice title=ci-fallback::unreadable-tested-digests:", outcome.stdout)

    def test_a_behind_push_compares_part_digests_with_tested_digests(self) -> None:
        self.schemas = SCHEMAS
        config = """\
            version: 1
            parts:
              custom:
                script: ci/check.sh
                paths: [ci/]
              dotnet-test:
                projects:
                  - sdk-version: "10.0.x"
                    project: tests/App.Tests.csproj
                paths: [tests/]
              node-test:
                projects:
                  - working-directory: web
                paths: [web/]
            """
        tested_base = self.commit({CONFIGURATION: config, "ci/check.sh": "exit 0\n", "tests/App.Tests.csproj": "<Project />\n", "web/package.json": "{}\n", "README.md": "1\n"})
        landing = self.commit({"README.md": "2\n"})
        head = self.commit({"ci/check.sh": "exit 0\n# pr\n"})
        digests_a = {"part:custom": "a" * 64, "part:dotnet-test": "b" * 64, "part:node-test": "c" * 64}
        digests_b = {**digests_a, "part:dotnet-test": "9" * 64}
        shared = self.directory / "shared-lookup.json"

        # Current digests equal tested digests and differ from the previous default-branch record -> untouched
        # dotnet-test stays off even though the previous record differs.
        shared.write_text(json.dumps({"digests": digests_b, "previous": digests_a}), encoding="utf-8")
        lookup = self.write_lookup({"case": "behind", "head": head, "landing_base": landing, "tested_base": tested_base,
                                    "pull_request": 12, "tested_digests": digests_b, "reason": "behind"})
        outcome = self.plan("--lookup", lookup, "--shared-lookup", str(shared))
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["custom"]["run"])
        self.assertIs(False, outcome.plan["parts"]["dotnet-test"]["run"])
        self.assertIs(False, outcome.plan["parts"]["node-test"]["run"])

        # Current digests differ from tested digests (while matching the previous default-branch record) -> untouched
        # dotnet-test runs because its tested digest differs from the current digest.
        shared.write_text(json.dumps({"digests": digests_a, "previous": digests_a}), encoding="utf-8")
        lookup = self.write_lookup({"case": "behind", "head": head, "landing_base": landing, "tested_base": tested_base,
                                    "pull_request": 12, "tested_digests": digests_b, "reason": "behind"})
        outcome = self.plan("--lookup", lookup, "--shared-lookup", str(shared))
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["dotnet-test"]["run"])
        self.assertIn("part:dotnet-test", outcome.plan["parts"]["dotnet-test"]["reason"])
        self.assertIs(False, outcome.plan["parts"]["node-test"]["run"])

        # Unreadable tested_digests on behind -> runs every part with a digest and counts unreadable-tested-digests.
        lookup = self.write_lookup({"case": "behind", "head": head, "landing_base": landing, "tested_base": tested_base,
                                    "pull_request": 12, "tested_digests": None, "reason": "behind"})
        outcome = self.plan("--lookup", lookup, "--shared-lookup", str(shared))
        self.assertEqual(0, outcome.status, outcome.summary)
        for part in ("custom", "dotnet-test", "node-test"):
            self.assertIs(True, outcome.plan["parts"][part]["run"], part)
        self.assertEqual({"unreadable-tested-digests": 3}, outcome.plan["fallbacks"])

    def test_a_behind_push_runs_parts_affected_by_either_the_pull_request_or_the_newer_base(self) -> None:
        parts = {
            **FIXTURE_PARTS,
            "fixture-docs": {"description": "Docs part.", "configuration": {"type": "object", "additionalProperties": False, "properties": {"paths": {"$ref": "#/$defs/paths"}}}},
            "fixture-web": {"description": "Web part.", "configuration": {"type": "object", "additionalProperties": False, "properties": {"paths": {"$ref": "#/$defs/paths"}}}},
        }
        self.schemas = self.schema_folder("behind", versions=(1,), parts=parts)
        config = """\
            version: 1
            parts:
              fixture-test:
                paths: [src/]
              fixture-docs:
                paths: [docs/]
              fixture-web:
                paths: [web/]
            """
        tested_base = self.commit({CONFIGURATION: config, "src/a.py": "1\n", "docs/a.md": "1\n", "web/a.js": "1\n"})
        landing = self.commit({"docs/a.md": "2\n"})
        head = self.commit({"src/a.py": "2\n"})
        lookup = self.write_lookup({"case": "behind", "head": head, "landing_base": landing, "tested_base": tested_base, "pull_request": 12, "reason": "behind"})
        outcome = self.plan("--lookup", lookup)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["fixture-test"]["run"])
        self.assertIs(True, outcome.plan["parts"]["fixture-docs"]["run"])
        self.assertIs(False, outcome.plan["parts"]["fixture-web"]["run"])

    def test_an_own_or_pull_request_lookup_compares_from_the_landing_base_and_falls_back_when_absent(self) -> None:
        config = "version: 1\nparts:\n  fixture-test:\n    paths: [src/]\n"
        base = self.commit({CONFIGURATION: config, "README.md": "1\n", "src/a.py": "1\n"})
        head = self.commit({"README.md": "2\n"})
        for case in ("own", "pull-request"):
            with self.subTest(case=case):
                lookup = self.write_lookup({"case": case, "head": head, "landing_base": base, "reason": "fallback"})
                outcome = self.plan("--lookup", lookup)
                self.assertEqual(0, outcome.status, outcome.summary)
                self.assertIs(False, outcome.plan["parts"]["fixture-test"]["run"])
        lookup = self.write_lookup({"case": "own", "head": head, "landing_base": base, "reason": "fallback",
                                    "fallbacks": {"no-pull-request": "no pull request"}})
        self.assertEqual({"no-pull-request": 1}, self.plan("--lookup", lookup).plan["fallbacks"],
                         "without a suite selection the plan counts the lookup's fallbacks")
        lookup = self.write_lookup({"case": "own", "head": head, "landing_base": None, "reason": "no landing base"})
        outcome = self.plan("--lookup", lookup)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["fixture-test"]["run"])
        self.assertEqual("the changed files are unknown", outcome.plan["parts"]["fixture-test"]["reason"])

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
                "pipeline:tests/test_pipeline_plan.py": {"run": True, "reason": "actions/pipeline/plan.py changed"},
                "pipeline:tests/test_pipeline_verdict.py": {"run": False, "reused": True, "reason": "reuses the passed result of run 7"},
                "sync": {"run": False, "reason": "no read changed"},
            },
        })
        outcome = self.plan("--unit-decisions", units_file)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["suite-selection"]["run"])
        self.assertEqual("1 Linux shard", outcome.plan["parts"]["suite-selection"]["reason"])
        self.assertEqual(
            {
                "pipeline:tests/test_pipeline_plan.py": {"run": True, "reason": "actions/pipeline/plan.py changed"},
                "pipeline:tests/test_pipeline_verdict.py": {"run": False, "reused": True, "reason": "reuses the passed result of run 7"},
                "sync": {"run": False, "reason": "no read changed"},
            },
            outcome.plan["units"],
        )
        self.assertIn("| `pipeline:tests/test_pipeline_plan.py` | yes | actions/pipeline/plan.py changed |", outcome.summary)
        self.assertIn("| `pipeline:tests/test_pipeline_verdict.py` | no (taken over) | reuses the passed result of run 7 |", outcome.summary)
        self.assertIn("| `sync` | no | no read changed |", outcome.summary)

    def test_the_plan_copies_each_shard_s_number_and_estimate_into_ci_plan_json(self) -> None:
        self.commit({CONFIGURATION: "version: 1\nparts:\n  suite-selection:\n    suites: tests/suites.json\n"})
        units_file = self.write_units({
            "run": True,
            "reused": False,
            "reason": "2 Linux shards",
            "units": {"pipeline:tests/test_pipeline_plan.py": {"run": True, "reason": "changed"}},
            "shards": [
                {"shard": 1, "estimate": 42.5, "entries": [{"suite": "pipeline", "entry": "tests/test_pipeline_plan.py"}]},
                {"shard": 2, "estimate": 18.0},
            ],
        })
        destination = self.directory / "ci-plan.json"
        outcome = self.plan("--unit-decisions", units_file, "--output", str(destination))
        self.assertEqual(0, outcome.status, outcome.summary)
        expected = [{"shard": 1, "estimate": 42.5}, {"shard": 2, "estimate": 18.0}]
        self.assertEqual(expected, outcome.plan["shards"])
        self.assertEqual(expected, json.loads(destination.read_text(encoding="utf-8"))["shards"])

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
        lookup.write_text(json.dumps({"case": "identical", "head": head, "landing_base": base, "pull_request": 5, "reason": "identical"}), encoding="utf-8")
        units_file = self.write_units({
            "run": True,
            "reused": False,
            "reason": "every suite runs: shared digest moved",
            "units": {"sync": {"run": True, "reason": "every suite runs: shared digest moved"}},
        })
        outcome = self.plan("--lookup", str(lookup), "--unit-decisions", units_file)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(False, outcome.plan["parts"]["custom"]["run"])
        self.assertIs(True, outcome.plan["parts"]["custom"]["reused"])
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
            "plan", "custom", "dotnet-test", "dotnet-verify", "fs25-verify", "node-test", "powershell-test", "python-test", "python-verify",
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


class PartInputsAndDeparturesTests(PipelineFixture):
    """Declared part inputs, shared-code and pin inputs, unknown-input departures, and unmatched paths patterns (#182)."""

    def setUp(self) -> None:
        super().setUp()
        self.schemas = SCHEMAS

    def test_a_part_without_paths_runs_and_is_reported_as_a_departure_with_inputs_unknown(self) -> None:
        base = self.commit({
            CONFIGURATION: """\
                version: 1
                parts:
                  custom:
                    script: ci/check.sh
                  python-test:
                    projects:
                      - python-version: "3.14"
                        working-directory: backend
                    paths: [backend/]
                """,
            "ci/check.sh": "exit 0\n",
            "backend/test_app.py": "pass\n",
            "README.md": "hi\n",
        })
        head = self.commit({"README.md": "changed\n"})
        outcome = self.plan("--base", base, "--head", head)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["custom"]["run"])
        self.assertEqual("inputs unknown", outcome.plan["parts"]["custom"]["reason"])
        self.assertEqual([{"part": "custom", "reason": "inputs unknown"}], outcome.plan["departures"])
        self.assertIn("Departures", outcome.summary)
        self.assertIn("`custom`: inputs unknown", outcome.summary)
        self.assertIs(False, outcome.plan["parts"]["python-test"]["run"])

    def test_a_change_to_declared_project_working_directory_install_file_or_script_selects_the_part(self) -> None:
        config = """\
            version: 1
            parts:
              custom:
                script: ci/check.sh
                paths: [docs/]
              dotnet-test:
                projects:
                  - sdk-version: "10.0.x"
                    project: tests/Shop.Tests/Shop.Tests.csproj
                paths: [src/]
              node-test:
                projects:
                  - working-directory: web
                paths: [shared/]
              python-test:
                projects:
                  - python-version: "3.14"
                    working-directory: backend
                    install: requirements-dev.txt
                paths: [shared/]
              python-verify:
                projects:
                  - python-version: "3.14"
                    install: dev
                paths: [shared/]
            """
        base = self.commit({
            CONFIGURATION: config,
            "docs/a.md": "1\n",
            "src/a.cs": "1\n",
            "shared/a.txt": "1\n",
            "ci/check.sh": "exit 0\n",
            "tests/Shop.Tests/Shop.Tests.csproj": "<Project />\n",
            "web/package.json": "{}\n",
            "backend/app.py": "1\n",
            "backend/requirements-dev.txt": "pytest\n",
            "pyproject.toml": "[project]\nname = 'app'\n",
            "README.md": "1\n",
        })
        for changed_file, expected_part in (
            ("ci/check.sh", "custom"),
            ("tests/Shop.Tests/Shop.Tests.csproj", "dotnet-test"),
            ("web/package.json", "node-test"),
            ("backend/app.py", "python-test"),
            ("backend/requirements-dev.txt", "python-test"),
            ("pyproject.toml", "python-verify"),
        ):
            with self.subTest(changed_file=changed_file, part=expected_part):
                git(self.repository, "reset", "--quiet", "--hard", base)
                head = self.commit({changed_file: "updated\n"})
                outcome = self.plan("--base", base, "--head", head)
                self.assertEqual(0, outcome.status, outcome.summary)
                self.assertIs(True, outcome.plan["parts"][expected_part]["run"], outcome.summary)
                self.assertEqual(f"{changed_file} changed", outcome.plan["parts"][expected_part]["reason"])
        # An unrelated file selects none of these parts.
        git(self.repository, "reset", "--quiet", "--hard", base)
        head = self.commit({"README.md": "updated\n"})
        outcome = self.plan("--base", base, "--head", head)
        for part in ("custom", "dotnet-test", "node-test", "python-test", "python-verify"):
            self.assertIs(False, outcome.plan["parts"][part]["run"], part)

    IMPLIED_INPUTS_CONFIGURATION = """\
        version: 1
        parts:
          dotnet-test:
            projects:
              - sdk-version: "10.0.x"
                project: services/shop/Shop.Tests.csproj
              - sdk-version: "10.0.x"
                project: services/shop/Shop.slnx
            paths: [src/]
          python-test:
            projects:
              - python-version: "3.14"
                working-directory: services/shop
            paths: [src/]
          python-verify:
            projects:
              - python-version: "3.13"
                working-directory: services/shop
            paths: [src/]
          node-test:
            projects:
              - working-directory: services/shop
            paths: [src/]
        """

    def selected(self, base: str, head: str) -> dict[str, str]:
        """The project parts that run for the change, each with its reason."""
        outcome = self.plan("--base", base, "--head", head)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual({}, outcome.plan["unmatched-paths"])
        parts = {name: outcome.plan["parts"][name] for name in ("dotnet-test", "python-test", "python-verify", "node-test")}
        return {name: part["reason"] for name, part in parts.items() if part["run"]}

    def test_a_configuration_file_that_a_tool_finds_by_itself_selects_the_parts_that_run_the_tool(self) -> None:
        names = {
            "dotnet-test": ["global.json", "nuget.config", "NuGet.Config", ".editorconfig", ".globalconfig", "Directory.Build.props",
                            "Directory.Build.targets", "Directory.Build.rsp", "Directory.Packages.props", "Directory.Solution.props",
                            "Directory.Solution.targets"],
            # The two files that both Python parts read come first in both lists, so that one commit holds each of them once.
            "python-test": ["pyproject.toml", "setup.cfg", "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "tox.ini", "conftest.py"],
            "python-verify": ["pyproject.toml", "setup.cfg", "ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini"],
            "node-test": ["package.json", ".browserslistrc", "browserslist", ".postcssrc", ".postcssrc.json", ".postcssrc.yaml", ".postcssrc.yml",
                          ".postcssrc.ts", ".postcssrc.cts", ".postcssrc.mts", ".postcssrc.js", ".postcssrc.cjs", ".postcssrc.mjs",
                          "postcss.config.ts", "postcss.config.cts", "postcss.config.mts", "postcss.config.js", "postcss.config.cjs",
                          "postcss.config.mjs", "postcss.config.json"],
        }
        base = self.commit({CONFIGURATION: self.IMPLIED_INPUTS_CONFIGURATION, "src/a.txt": "1\n"})
        for index in range(max(map(len, names.values()))):
            added = {part: f"services/{files[index]}" for part, files in names.items() if index < len(files)}
            with self.subTest(added=added):
                head = self.commit(dict.fromkeys(added.values(), "1\n"))
                self.assertEqual({part: f"{path} changed" for part, path in added.items()}, self.selected(base, head))
                git(self.repository, "reset", "--quiet", "--hard", base)
        head = self.commit({"services/eslint.config.js": "1\n", "services/ci.runsettings": "1\n"})
        self.assertEqual({}, self.selected(base, head))

    def test_an_implied_input_selects_its_part_from_the_project_s_folder_up_to_the_root_and_nowhere_else(self) -> None:
        names = {"dotnet-test": "Directory.Build.props", "python-test": "pytest.ini", "python-verify": "ruff.toml", "node-test": ".browserslistrc"}
        base = self.commit({CONFIGURATION: self.IMPLIED_INPUTS_CONFIGURATION, "src/a.txt": "1\n"})
        for folder in ("", "services/", "services/shop/"):
            for change, text in (("added", "1\n"), ("changed", "2\n"), ("removed", None)):
                with self.subTest(folder=folder, change=change):
                    head = self.commit({folder + name: text for name in names.values()})
                    self.assertEqual(set(names), set(self.selected(base, head)))
                    base = head
        head = self.commit({folder + name: "1\n" for folder in ("other/", "services/shopping/", "services/other/", "docs/services/shop/")
                            for name in names.values()})
        self.assertEqual({}, self.selected(base, head))

    def test_the_target_files_named_after_a_solution_select_its_part_from_the_solution_s_folder_only(self) -> None:
        base = self.commit({CONFIGURATION: self.IMPLIED_INPUTS_CONFIGURATION, "src/a.txt": "1\n"})
        for path, runs in (
            ("services/shop/before.Shop.sln.targets", True),
            ("services/shop/after.Shop.slnx.targets", True),
            ("after.Shop.sln.targets", False),
        ):
            with self.subTest(path=path):
                head = self.commit({path: "<Project />\n"})
                self.assertIs(runs, "dotnet-test" in self.selected(base, head))
                base = head

    def test_the_python_language_step_selects_a_python_test_part_only_when_that_part_runs_it(self) -> None:
        def configuration(verify: str) -> str:
            return ("version: 1\nparts:\n  python-test:\n    projects:\n"
                    "      - {python-version: \"3.14\", working-directory: backend, install: dev}\n    paths: [src/]\n" + verify)

        def verify(project: str) -> str:
            return f"  python-verify:\n    projects:\n      - {{{project}}}\n    paths: [src/]\n"

        same = {"part:python-test": "a" * 64, "part:python-verify": "b" * 64, "language:python": "c" * 64}
        shared = self.directory / "shared-lookup.json"
        for case, text, runs in (
            ("no verification", configuration(""), False),
            ("another version", configuration(verify('python-version: "3.13", working-directory: backend, install: dev')), False),
            ("another folder", configuration(verify('python-version: "3.14", working-directory: cli')), False),
            ("the same project", configuration(verify('python-version: "3.14", working-directory: backend')), True),
        ):
            base = self.commit({CONFIGURATION: text, "README.md": f"{case}\n"})
            for source, files, current in (
                ("digest", {"README.md": "2\n"}, {**same, "language:python": "d" * 64}),
                ("shared code", {"actions/python-language-step/python_language_step.py": f"{case}\n"}, same),
                ("pins", {"actions/repository-hygiene/pins.json": f"{case}\n"}, same),
            ):
                with self.subTest(case=case, source=source):
                    shared.write_text(json.dumps({"digests": current, "previous": same}), encoding="utf-8")
                    head = self.commit(files)
                    outcome = self.plan("--base", base, "--head", head, "--shared-lookup", str(shared))
                    self.assertEqual(0, outcome.status, outcome.summary)
                    self.assertIs(runs, outcome.plan["parts"]["python-test"]["run"])
                    base = head

    def test_a_paths_pattern_that_matches_no_tracked_file_is_reported_by_the_plan(self) -> None:
        base = self.commit({
            CONFIGURATION: """\
                version: 1
                parts:
                  python-test:
                    projects:
                      - python-version: "3.14"
                    paths: ["src/", "typo/missing.py"]
                """,
            "src/app.py": "1\n",
        })
        head = self.commit({"README.md": "1\n"})
        outcome = self.plan("--base", base, "--head", head)
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual({"python-test": ["typo/missing.py"]}, outcome.plan["unmatched-paths"])
        self.assertIn("typo/missing.py", outcome.summary)
        self.assertIn("matches no tracked file", outcome.summary)
        self.assertIn("typo/missing.py", outcome.stdout)

    def test_a_part_s_own_shared_code_and_pins_select_the_part(self) -> None:
        config = """\
            version: 1
            parts:
              dotnet-test:
                projects:
                  - sdk-version: "10.0.x"
                    project: tests/App.Tests.csproj
                paths: [tests/]
              node-test:
                projects:
                  - working-directory: web
                paths: [web/]
              python-verify:
                projects:
                  - python-version: "3.14"
                paths: [src/]
              python-test:
                projects:
                  - python-version: "3.14"
                paths: [src/]
            """
        base = self.commit({
            CONFIGURATION: config,
            "tests/App.Tests.csproj": "<Project />\n",
            "web/package.json": "{}\n",
            "src/app.py": "1\n",
            "actions/dotnet-test/dotnet_test.py": "1\n",
            "actions/node-test/node_test.py": "1\n",
            "actions/python-language-step/python_language_step.py": "1\n",
            "actions/repository-hygiene/pins.json": "{}\n",
            "actions/pipeline/README.md": "1\n",
            ".github/workflows/pipeline.yml": "name: Pipeline\n",
        })
        for changed_file, expected_running in (
            ("actions/dotnet-test/dotnet_test.py", {"dotnet-test"}),
            ("actions/node-test/node_test.py", {"node-test"}),
            ("actions/python-language-step/python_language_step.py", {"python-test"}),  # python-verify combines into python-test
            ("actions/repository-hygiene/pins.json", {"python-test"}),
            # The part digests cover what each part's job runs, so the pipeline's own folder and workflow select none.
            ("actions/pipeline/README.md", set()),
            (".github/workflows/pipeline.yml", set()),
            # A consumer kit is run by no job, so an edit of one selects no part, as it moves no part digest.
            ("actions/dotnet-test/consumer-kit/README.md", set()),
            ("actions/python-language-step/consumer-kit/python-language-step.yml", set()),
            ("actions/python-tests/python_tests.py", {"python-test"}),
        ):
            with self.subTest(changed_file=changed_file):
                git(self.repository, "reset", "--quiet", "--hard", base)
                head = self.commit({changed_file: "2\n"})
                outcome = self.plan("--base", base, "--head", head)
                self.assertEqual(0, outcome.status, outcome.summary)
                for part in expected_running:
                    self.assertIs(True, outcome.plan["parts"][part]["run"], f"{part} should run for {changed_file}")
                # Unrelated parts do not run.
                for part in {"dotnet-test", "node-test", "python-test"} - expected_running:
                    self.assertIs(False, outcome.plan["parts"][part]["run"], f"{part} should not run for {changed_file}")

    def test_a_moved_language_digest_in_shared_lookup_selects_the_python_parts(self) -> None:
        config = """\
            version: 1
            parts:
              python-verify:
                projects:
                  - python-version: "3.14"
                paths: [src/]
              python-test:
                projects:
                  - python-version: "3.14"
                paths: [src/]
              dotnet-test:
                projects:
                  - sdk-version: "10.0.x"
                    project: tests/App.Tests.csproj
                paths: [tests/]
            """
        base = self.commit({CONFIGURATION: config, "src/app.py": "1\n", "tests/App.Tests.csproj": "<Project />\n", "README.md": "1\n"})
        head = self.commit({"README.md": "2\n"})
        shared = self.directory / "shared-lookup.json"
        shared.write_text(json.dumps({
            "digests": {"platform:linux": "a" * 64, "language:python": "b" * 64},
            "previous": {"platform:linux": "a" * 64, "language:python": "c" * 64},
        }), encoding="utf-8")
        outcome = self.plan("--base", base, "--head", head, "--shared-lookup", str(shared))
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["python-test"]["run"])
        self.assertIn("language:python", outcome.plan["parts"]["python-test"]["reason"])
        self.assertIs(False, outcome.plan["parts"]["dotnet-test"]["run"])

    def test_a_consumer_runs_a_part_whose_part_digest_moved_without_changing_its_paths(self) -> None:
        config = """\
            version: 1
            parts:
              custom:
                script: ci/check.sh
                paths: [ci/]
              dotnet-test:
                projects:
                  - sdk-version: "10.0.x"
                    project: tests/App.Tests.csproj
                paths: [tests/]
              node-test:
                projects:
                  - working-directory: web
                paths: [web/]
              python-test:
                projects:
                  - python-version: "3.14"
                paths: [src/]
            """
        # Consumer checkout: no actions/ or .github/workflows/pipeline.yml present.
        base = self.commit({
            CONFIGURATION: config,
            "ci/check.sh": "exit 0\n",
            "tests/App.Tests.csproj": "<Project />\n",
            "web/package.json": "{}\n",
            "src/app.py": "1\n",
            "README.md": "1\n",
        })
        head = self.commit({"README.md": "2\n"})
        shared = self.directory / "shared-lookup.json"
        same = {
            "platform:linux": "a" * 64,
            "language:python": "b" * 64,
            "part:custom": "c" * 64,
            "part:dotnet-test": "d" * 64,
            "part:node-test": "e" * 64,
            "part:python-test": "f" * 64,
        }
        # Only part:dotnet-test moved -> dotnet-test runs, the others do not.
        shared.write_text(json.dumps({"digests": {**same, "part:dotnet-test": "1" * 64}, "previous": same}), encoding="utf-8")
        outcome = self.plan("--base", base, "--head", head, "--shared-lookup", str(shared))
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertIs(True, outcome.plan["parts"]["dotnet-test"]["run"])
        self.assertIn("part:dotnet-test", outcome.plan["parts"]["dotnet-test"]["reason"])
        for unchanged in ("custom", "node-test", "python-test"):
            self.assertIs(False, outcome.plan["parts"][unchanged]["run"], unchanged)

        # Missing previous digests -> every part with a digest counts as changed and runs.
        shared.write_text(json.dumps({"digests": same, "previous": None}), encoding="utf-8")
        outcome = self.plan("--base", base, "--head", head, "--shared-lookup", str(shared))
        self.assertEqual(0, outcome.status, outcome.summary)
        for part in ("custom", "dotnet-test", "node-test", "python-test"):
            self.assertIs(True, outcome.plan["parts"][part]["run"], part)

        # A digest missing on either side (present in previous, missing in digests; or vice versa) counts as moved.
        without_dotnet = {k: v for k, v in same.items() if k != "part:dotnet-test"}
        for label, current, previous in (("missing from current", without_dotnet, same), ("missing from previous", same, without_dotnet)):
            with self.subTest(case=label):
                shared.write_text(json.dumps({"digests": current, "previous": previous}), encoding="utf-8")
                outcome = self.plan("--base", base, "--head", head, "--shared-lookup", str(shared))
                self.assertEqual(0, outcome.status, outcome.summary)
                self.assertIs(True, outcome.plan["parts"]["dotnet-test"]["run"])
                for unchanged in ("custom", "node-test", "python-test"):
                    self.assertIs(False, outcome.plan["parts"][unchanged]["run"], unchanged)

    def test_output_writes_the_plan_json_document(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\nparts:\n  custom:\n    script: ci/check.sh\n", "ci/check.sh": "exit 0\n", "README.md": "1\n"})
        head = self.commit({"README.md": "2\n"})
        destination = self.directory / "ci-plan.json"
        outcome = self.plan("--base", base, "--head", head, "--output", str(destination))
        self.assertEqual(0, outcome.status, outcome.summary)
        self.assertEqual(outcome.plan, json.loads(destination.read_text(encoding="utf-8")))


class DotnetVerifyPlanTests(PipelineFixture):
    """Automatic input selection, conservative fallbacks, reuse and digest invalidation for ``dotnet-verify``."""

    def setUp(self) -> None:
        super().setUp()
        self.schemas = SCHEMAS

    def decision(self, outcome) -> tuple[bool, str]:
        self.assertEqual(0, outcome.status, outcome.summary)
        part = outcome.plan["parts"]["dotnet-verify"]
        return part["run"], part["reason"]

    def test_selects_default_extensions_config_ignore_manifest_shared_inputs_and_skips_unrelated_changes(self) -> None:
        configuration = 'version: 1\nparts:\n  dotnet-verify:\n    sdk-version: "10.0.x"\n    working-directory: services/api\n'
        base = self.commit({
            CONFIGURATION: configuration,
            "services/api/.config/dotnet-tools.json": '{"version": 1, "tools": {"csharpier": {"version": "1.4.2", "commands": ["csharpier"]}}}\n',
            "services/api/Program.cs": "class P {}\n",
            "README.md": "old\n",
        })
        cases = (
            ("cs", {"services/api/src/App.cs": "class A {}\n"}, True),
            ("csx", {"services/api/script.csx": "var x = 1;\n"}, True),
            ("config", {"services/api/App.Config": "<configuration/>\n"}, True),
            ("csproj upper", {"services/api/App.CSPROJ": "<Project/>\n"}, True),
            ("props", {"services/api/Directory.Build.props": "<Project/>\n"}, True),
            ("slnx", {"services/api/App.slnx": "<Solution/>\n"}, True),
            ("targets", {"services/api/Build.targets": "<Project/>\n"}, True),
            ("axaml", {"services/api/View.axaml": "<UserControl/>\n"}, True),
            ("xaml", {"services/api/View.xaml": "<Grid/>\n"}, True),
            ("xml mixed case", {"services/api/Data.XmL": "<root/>\n"}, True),
            ("manifest at wd", {"services/api/.config/dotnet-tools.json": '{"version": 1, "tools": {}}\n'}, True),
            ("manifest ancestor", {".config/dotnet-tools.json": '{"version": 1, "tools": {}}\n'}, True),
            ("nuget.config ancestor", {"NuGet.Config": "<configuration/>\n"}, True),
            ("global.json ancestor", {"services/global.json": '{"sdk": {"version": "10.0.100"}}\n'}, True),
            ("csharpierrc at wd", {"services/api/.csharpierrc": "printWidth: 100\n"}, True),
            ("csharpierrc.json below", {"services/api/sub/.csharpierrc.json": '{"printWidth": 100}\n'}, True),
            ("csharpierrc.yaml above", {"services/.csharpierrc.yaml": "printWidth: 100\n"}, True),
            ("csharpierrc.yml root", {".csharpierrc.yml": "printWidth: 100\n"}, True),
            ("editorconfig above", {".editorconfig": "root = true\n"}, True),
            ("editorconfig below", {"services/api/sub/.editorconfig": "[*.cs]\nindent_size = 4\n"}, True),
            ("csharpierignore root", {".csharpierignore": "bin/\n"}, True),
            ("gitignore below", {"services/api/sub/.gitignore": "obj/\n"}, True),
            ("part config", {CONFIGURATION: configuration.replace("10.0.x", "10.0.403")}, True),
            ("shared action", {"actions/dotnet-verify/dotnet_verify.py": "# changed\n"}, True),
            ("unrelated readme", {"README.md": "new\n"}, False),
            ("unrelated markdown inside wd", {"services/api/README.md": "docs\n"}, False),
            ("sibling cs outside wd", {"services/other/App.cs": "class O {}\n"}, False),
            ("sibling manifest outside wd", {"services/other/.config/dotnet-tools.json": "{}\n"}, False),
            ("sibling editorconfig outside wd", {"services/other/.editorconfig": "root = true\n"}, False),
            ("sibling nuget outside wd", {"services/other/nuget.config": "<configuration/>\n"}, False),
            ("consumer kit excluded", {"actions/dotnet-verify/consumer-kit/README.md": "docs\n"}, False),
        )
        for label, files, expected in cases:
            with self.subTest(change=label):
                git(self.repository, "reset", "--quiet", "--hard", base)
                head = self.commit(files)
                run, reason = self.decision(self.plan("--base", base, "--head", head))
                self.assertEqual(expected, run, reason)

    def test_custom_formatter_or_unreadable_config_or_unknown_changes_fall_back_conservatively_and_record_fallback(self) -> None:
        configuration = 'version: 1\nparts:\n  dotnet-verify:\n    sdk-version: "10.0.x"\n    working-directory: services/api\n'
        # Benign overrides without formatter and custom formatter in a sibling directory do NOT trigger fallback.
        base = self.commit({
            CONFIGURATION: configuration,
            "services/api/.csharpierrc.json": json.dumps({"overrides": [{"files": "*.cs", "printWidth": 80}]}),
            ".editorconfig": "root = true\n[*.cs]\nindent_size = 4\n",
            "services/other/.csharpierrc.json": json.dumps({"overrides": [{"files": "*.custom", "formatter": "csharp"}]}),
            "README.md": "1\n",
        })
        head = self.commit({"README.md": "2\n"})
        outcome = self.plan("--base", base, "--head", head)
        run, reason = self.decision(outcome)
        self.assertFalse(run, reason)
        self.assertNotIn("fallbacks", outcome.plan)

        # Active custom formatter mappings trigger conservative fallback and record dotnet-verify-custom-formatter.
        for label, config_file, content in (
            ("csharpierrc.json", "services/api/.csharpierrc.json", json.dumps({"overrides": [{"files": "*.custom", "formatter": "csharp"}]})),
            ("csharpierrc.yaml above", "services/.csharpierrc.yaml", "overrides:\n  - files: '*.custom'\n    formatter: xml\n"),
            ("csharpierrc json root", ".csharpierrc", '{"overrides": [{"files": "*.custom", "formatter": "csharp"}]}\n'),
            ("editorconfig below", "services/api/sub/.editorconfig", "[*.custom]\ncsharpier_formatter = csharp\n"),
        ):
            with self.subTest(case=label):
                git(self.repository, "reset", "--quiet", "--hard", base)
                cfg_base = self.commit({config_file: content})
                cfg_head = self.commit({"README.md": "3\n"})
                outcome = self.plan("--base", cfg_base, "--head", cfg_head)
                run, reason = self.decision(outcome)
                self.assertTrue(run, reason)
                self.assertIn(config_file, reason)
                self.assertEqual({"dotnet-verify-custom-formatter": 1}, outcome.plan.get("fallbacks"))
                self.assertIn("::notice title=ci-fallback::dotnet-verify-custom-formatter:", outcome.stdout)

        # Unreadable/malformed active config triggers dotnet-verify-unreadable-config fallback.
        for label, config_file, content in (
            ("invalid json", "services/api/.csharpierrc.json", "{invalid"),
            ("malformed overrides", "services/api/.csharpierrc.yaml", "overrides: not-a-list\n"),
        ):
            with self.subTest(case=label):
                git(self.repository, "reset", "--quiet", "--hard", base)
                cfg_base = self.commit({config_file: content})
                cfg_head = self.commit({"README.md": "4\n"})
                outcome = self.plan("--base", cfg_base, "--head", cfg_head)
                run, reason = self.decision(outcome)
                self.assertTrue(run, reason)
                self.assertIn(config_file, reason)
                self.assertEqual({"dotnet-verify-unreadable-config": 1}, outcome.plan.get("fallbacks"))
                self.assertIn("::notice title=ci-fallback::dotnet-verify-unreadable-config:", outcome.stdout)

        # Unknown changed files trigger changed-files-unknown fallback.
        git(self.repository, "reset", "--quiet", "--hard", base)
        outcome = self.plan()
        run, reason = self.decision(outcome)
        self.assertTrue(run, reason)
        self.assertEqual({"changed-files-unknown": 1}, outcome.plan.get("fallbacks"))

        # Tracked symlink escaping repository root falls back as unreadable instead of reading outside the checkout.
        outside = self.directory / "outside-csharpierrc.json"
        outside.write_text('{"printWidth": 100}\n', encoding="utf-8")
        git(self.repository, "reset", "--quiet", "--hard", base)
        symlink_path = self.repository / "services" / "api" / ".csharpierrc"
        try:
            symlink_path.symlink_to(outside)
        except OSError:
            pass
        else:
            git(self.repository, "add", "services/api/.csharpierrc")
            git(self.repository, "commit", "--quiet", "-m", "symlink config")
            sym_base = git(self.repository, "rev-parse", "HEAD").strip()
            sym_head = self.commit({"README.md": "5\n"})
            outcome = self.plan("--base", sym_base, "--head", sym_head)
            run, reason = self.decision(outcome)
            self.assertTrue(run, reason)
            self.assertEqual({"dotnet-verify-unreadable-config": 1}, outcome.plan.get("fallbacks"))

    def test_root_working_directory_and_behind_push_selection(self) -> None:
        configuration = 'version: 1\nparts:\n  dotnet-verify:\n    sdk-version: "10.0.x"\n'
        base = self.commit({
            CONFIGURATION: configuration,
            ".config/dotnet-tools.json": '{"version": 1, "tools": {"csharpier": {"version": "1.4.2", "commands": ["csharpier"]}}}\n',
            "src/App.cs": "class A {}\n",
            "README.md": "1\n",
        })
        for label, files, expected in (
            ("root cs", {"src/App.cs": "class A { }\n"}, True),
            ("root manifest", {".config/dotnet-tools.json": '{"version": 1, "tools": {}}\n'}, True),
            ("root editorconfig", {".editorconfig": "root = true\n"}, True),
            ("root unrelated", {"README.md": "2\n"}, False),
        ):
            with self.subTest(change=label):
                git(self.repository, "reset", "--quiet", "--hard", base)
                head = self.commit(files)
                run, reason = self.decision(self.plan("--base", base, "--head", head))
                self.assertEqual(expected, run, reason)

        # Behind push: base-side .cs change selects dotnet-verify even when the PR itself changed only README.md.
        git(self.repository, "reset", "--quiet", "--hard", base)
        landing_base = self.commit({"src/App.cs": "class A { int X; }\n"})
        pushed_head = self.commit({"README.md": "pr\n"})
        digests = {"part:dotnet-verify": "a" * 64}
        push_lookup = self.directory / "behind-lookup.json"
        shared_lookup = self.directory / "behind-shared.json"
        push_lookup.write_text(json.dumps({
            "case": "behind", "head": pushed_head, "tested_base": base, "landing_base": landing_base, "tested_digests": digests,
        }), encoding="utf-8")
        shared_lookup.write_text(json.dumps({"digests": digests, "previous": digests}), encoding="utf-8")
        run, reason = self.decision(self.plan("--lookup", str(push_lookup), "--shared-lookup", str(shared_lookup)))
        self.assertTrue(run, reason)
        self.assertIn("src/App.cs", reason)

        # Behind push where both base and PR changed only unrelated files skips dotnet-verify.
        git(self.repository, "reset", "--quiet", "--hard", base)
        unrelated_base = self.commit({"README.md": "base\n"})
        unrelated_head = self.commit({"NOTES.txt": "pr\n"})
        push_lookup.write_text(json.dumps({
            "case": "behind", "head": unrelated_head, "tested_base": base, "landing_base": unrelated_base, "tested_digests": digests,
        }), encoding="utf-8")
        run, reason = self.decision(self.plan("--lookup", str(push_lookup), "--shared-lookup", str(shared_lookup)))
        self.assertFalse(run, reason)

    def test_identical_reuse_digest_invalidation_edited_pr_and_omitted_part(self) -> None:
        configuration = 'version: 1\nparts:\n  dotnet-verify:\n    sdk-version: "10.0.x"\n'
        base = self.commit({
            CONFIGURATION: configuration,
            ".csharpierrc.json": json.dumps({"overrides": [{"files": "*.custom", "formatter": "csharp"}]}),
            "README.md": "1\n",
        })
        head = self.commit({"README.md": "2\n"})
        digests = {"part:dotnet-verify": "a" * 64}
        push_lookup = self.directory / "push-lookup.json"
        shared_lookup = self.directory / "shared-lookup.json"
        push_lookup.write_text(json.dumps({"case": "identical", "head": head, "landing_base": base, "pull_request": 9, "tested_digests": digests}), encoding="utf-8")
        shared_lookup.write_text(json.dumps({"digests": digests, "previous": digests}), encoding="utf-8")
        outcome = self.plan("--lookup", str(push_lookup), "--shared-lookup", str(shared_lookup))
        run, reason = self.decision(outcome)
        self.assertFalse(run, reason)
        self.assertTrue(outcome.plan["parts"]["dotnet-verify"].get("reused"))

        # Moved part:dotnet-verify digest invalidates identical reuse.
        shared_lookup.write_text(json.dumps({"digests": {"part:dotnet-verify": "b" * 64}, "previous": digests}), encoding="utf-8")
        outcome = self.plan("--lookup", str(push_lookup), "--shared-lookup", str(shared_lookup))
        run, reason = self.decision(outcome)
        self.assertTrue(run, reason)
        self.assertIn("part:dotnet-verify", reason)

        # Title-only PR edit does not rerun dotnet-verify.
        edited = self.plan("--event", "pull_request", "--event-action", "edited")
        self.assertEqual((False, "edited pull request"), self.decision(edited))
        self.assertTrue(edited.plan.get("wait-for-code"))

        # Repository omitting dotnet-verify keeps it switched off.
        self.commit({CONFIGURATION: "version: 1\n"})
        omitted = self.plan()
        self.assertEqual((False, "switched off"), self.decision(omitted))


if __name__ == "__main__":
    unittest.main()
