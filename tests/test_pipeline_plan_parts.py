"""Which parts and PowerShell scripts the plan of the pipeline runs on which changes."""

from __future__ import annotations

import json
import unittest

from tests.pipeline_fixtures import CONFIGURATION, SCHEMAS, Outcome, PipelineFixture, git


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
                self.assertEqual(f"`{path}` changed" if runs else "no changed path matches its paths", reason)

    def test_a_removed_and_a_renamed_file_count_as_changes_of_their_paths(self) -> None:
        base = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS, "src/old.py": "one\ntwo\nthree\n", "other/keep.py": "four\nfive\nsix\n"})
        head = self.commit({"src/old.py": None})
        self.assertEqual((True, "`src/old.py` changed"), self.decision(self.plan("--base", base, "--head", head)))
        git(self.repository, "reset", "--quiet", "--hard", base)
        git(self.repository, "mv", "src/old.py", "other/moved.py")
        head = self.commit({})
        self.assertEqual((True, "`src/old.py` changed"), self.decision(self.plan("--base", base, "--head", head)))

    def test_a_pull_request_is_compared_with_its_merge_base_and_a_push_with_its_previous_head(self) -> None:
        fork_point = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS, "README.md": "one\n"})
        git(self.repository, "switch", "--quiet", "-c", "topic")
        head = self.commit({"README.md": "two\n"})
        git(self.repository, "switch", "--quiet", "main")
        base = self.commit({"src/app.py": "moved on\n"})
        self.assertEqual((False, "no changed path matches its paths"), self.decision(self.plan("--base", base, "--head", head, "--compare", "merge-base")))
        self.assertEqual((True, "`src/app.py` changed"), self.decision(self.plan("--base", fork_point, "--head", base, "--compare", "direct")))

    def test_a_part_with_paths_runs_when_the_changed_files_are_unknown(self) -> None:
        head = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS})
        for arguments in ((), ("--base", "0" * 40, "--head", head), ("--base", "1" * 40, "--head", head), ("--base", "", "--head", head)):
            with self.subTest(arguments=arguments):
                self.assertEqual((True, "the changed files are unknown"), self.decision(self.plan(*arguments)))

    def test_a_part_with_paths_runs_when_its_own_configuration_changed(self) -> None:
        base = self.commit({CONFIGURATION: "version: 1\n"})
        switched_on = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS})
        self.assertEqual((True, "`.github/ci-config.yml` changed the configuration of the part"), self.decision(self.plan("--base", base, "--head", switched_on)))
        other_value = self.commit({CONFIGURATION: self.CONFIGURATION_WITH_PATHS + "    level: high\n"})
        self.assertEqual((True, "`.github/ci-config.yml` changed the configuration of the part"), self.decision(self.plan("--base", switched_on, "--head", other_value)))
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
        self.assertEqual("`.github/ci-config.yml` changed the configuration of the script", part["scripts"]["checks/second.ps1"]["reason"])
        self.assertEqual("inputs unknown and 1 more cause", part["scripts"]["checks/first.ps1"]["reason"])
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


if __name__ == "__main__":
    unittest.main()
