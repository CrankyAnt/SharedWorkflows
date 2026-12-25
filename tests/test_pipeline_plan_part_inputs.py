"""The inputs that the configuration of a part declares and implies, and the departures that the plan reports."""

from __future__ import annotations

import json
import unittest

from tests.pipeline_fixtures import CONFIGURATION, SCHEMAS, PipelineFixture, git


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
              dotnet-build:
                projects:
                  - sdk-version: "10.0.x"
                    project: tools/Server/Server.csproj
                paths: [src/]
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
            "tools/Server/Server.csproj": "<Project />\n",
            "web/package.json": "{}\n",
            "backend/app.py": "1\n",
            "backend/requirements-dev.txt": "pytest\n",
            "pyproject.toml": "[project]\nname = 'app'\n",
            "README.md": "1\n",
        })
        for changed_file, expected_part in (
            ("ci/check.sh", "custom"),
            ("tests/Shop.Tests/Shop.Tests.csproj", "dotnet-test"),
            ("tools/Server/Server.csproj", "dotnet-build"),
            ("src/a.cs", "dotnet-build"),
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
                self.assertEqual(f"`{changed_file}` changed", outcome.plan["parts"][expected_part]["reason"])
        # An unrelated file selects none of these parts.
        git(self.repository, "reset", "--quiet", "--hard", base)
        head = self.commit({"README.md": "updated\n"})
        outcome = self.plan("--base", base, "--head", head)
        for part in ("custom", "dotnet-build", "dotnet-test", "node-test", "python-test", "python-verify"):
            self.assertIs(False, outcome.plan["parts"][part]["run"], part)

    IMPLIED_INPUTS_CONFIGURATION = """\
        version: 1
        parts:
          dotnet-build:
            projects:
              - sdk-version: "10.0.x"
                project: services/shop/Shop.slnx
            paths: [src/]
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
        parts = {name: outcome.plan["parts"][name] for name in ("dotnet-build", "dotnet-test", "python-test", "python-verify", "node-test")}
        return {name: part["reason"] for name, part in parts.items() if part["run"]}

    def test_a_configuration_file_that_a_tool_finds_by_itself_selects_the_parts_that_run_the_tool(self) -> None:
        names = {
            "dotnet-test": ["global.json", "nuget.config", "NuGet.Config", ".editorconfig", ".globalconfig", "Directory.Build.props",
                            "Directory.Build.targets", "Directory.Build.rsp", "Directory.Packages.props", "Directory.Solution.props",
                            "Directory.Solution.targets"],
            # The two files that both Python parts read come first in both lists, so that one commit holds each of them once.
            "python-test": ["pyproject.toml", "setup.cfg", "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "tox.ini", "conftest.py"],
            "python-verify": ["pyproject.toml", "setup.cfg", "ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini"],
            "node-test": ["package.json", "package-lock.json", ".npmrc", ".browserslistrc", "browserslist", ".postcssrc", ".postcssrc.json", ".postcssrc.yaml", ".postcssrc.yml",
                          ".postcssrc.ts", ".postcssrc.cts", ".postcssrc.mts", ".postcssrc.js", ".postcssrc.cjs", ".postcssrc.mjs",
                          "postcss.config.ts", "postcss.config.cts", "postcss.config.mts", "postcss.config.js", "postcss.config.cjs",
                          "postcss.config.mjs", "postcss.config.json"],
        }
        names["dotnet-build"] = names["dotnet-test"]
        base = self.commit({CONFIGURATION: self.IMPLIED_INPUTS_CONFIGURATION, "src/a.txt": "1\n"})
        for index in range(max(map(len, names.values()))):
            added = {part: f"services/{files[index]}" for part, files in names.items() if index < len(files)}
            with self.subTest(added=added):
                head = self.commit(dict.fromkeys(added.values(), "1\n"))
                self.assertEqual({part: f"`{path}` changed" for part, path in added.items()}, self.selected(base, head))
                git(self.repository, "reset", "--quiet", "--hard", base)
        head = self.commit({"services/eslint.config.js": "1\n", "services/ci.runsettings": "1\n"})
        self.assertEqual({}, self.selected(base, head))

    def test_an_implied_input_selects_its_part_from_the_project_s_folder_up_to_the_root_and_nowhere_else(self) -> None:
        names = {"dotnet-build": "Directory.Build.props", "dotnet-test": "Directory.Build.props", "python-test": "pytest.ini", "python-verify": "ruff.toml", "node-test": ".browserslistrc"}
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

    def test_each_npm_file_in_the_folder_of_a_node_project_or_a_parent_of_it_gives_the_part_another_key(self) -> None:
        shared = self.directory / "shared-lookup.json"
        shared.write_text(json.dumps({"digests": {"part:node-test": "a" * 64}, "previous": {"part:node-test": "a" * 64}}), encoding="utf-8")
        for project, folders in (("services/shop", ("", "services/", "services/shop/")), (".", ("",))):
            base = self.commit({CONFIGURATION: f"version: 1\nparts:\n  node-test:\n    projects: [{{working-directory: {project}}}]\n    paths: [src/]\n",
                                "src/a.txt": "1\n"})
            keys = {}
            for path in ("src/a.txt", *(folder + name for folder in folders for name in (".npmrc", "package-lock.json"))):
                with self.subTest(project=project, path=path):
                    git(self.repository, "checkout", "--quiet", "--detach", base)
                    head = self.commit({path: "changed\n"})
                    outcome = self.plan("--base", base, "--head", head, "--compare", "direct", "--shared-lookup", str(shared),
                                        "--default-record", str(self.directory / "no-record.json"))
                    part = outcome.document["parts"]["node-test"]
                    self.assertEqual((True, [path]), (part["run"], [cause.get("file") for cause in part["causes"]]))
                    keys[path] = part["key"]
            self.assertEqual(len(keys), len(set(keys.values())), "no two of these trees share a key")

    def test_the_target_files_named_after_a_solution_select_its_part_from_the_solution_s_folder_only(self) -> None:
        base = self.commit({CONFIGURATION: self.IMPLIED_INPUTS_CONFIGURATION, "src/a.txt": "1\n"})
        for path, runs in (
            ("services/shop/before.Shop.sln.targets", True),
            ("services/shop/after.Shop.slnx.targets", True),
            ("after.Shop.sln.targets", False),
        ):
            with self.subTest(path=path):
                head = self.commit({path: "<Project />\n"})
                dotnet_parts = {"dotnet-build", "dotnet-test"}
                self.assertEqual(dotnet_parts if runs else set(), dotnet_parts & set(self.selected(base, head)))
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
              dotnet-build:
                projects:
                  - sdk-version: "10.0.x"
                    project: tools/Server.csproj
                paths: [tools/]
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
            "actions/dotnet-build/dotnet_build.py": "1\n",
            "actions/dotnet-test/dotnet_test.py": "1\n",
            "actions/dotnet-test/msbuild.py": "1\n",
            "actions/node-test/node_test.py": "1\n",
            "actions/python-language-step/python_language_step.py": "1\n",
            "actions/repository-hygiene/pins.json": "{}\n",
            "actions/pipeline/README.md": "1\n",
            ".github/workflows/pipeline.yml": "name: Pipeline\n",
        })
        for changed_file, expected_running in (
            ("actions/dotnet-build/dotnet_build.py", {"dotnet-build"}),
            ("actions/dotnet-test/dotnet_test.py", {"dotnet-test"}),
            ("actions/dotnet-test/msbuild.py", {"dotnet-build", "dotnet-test"}),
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
                for part in {"dotnet-build", "dotnet-test", "node-test", "python-test"} - expected_running:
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


if __name__ == "__main__":
    unittest.main()
