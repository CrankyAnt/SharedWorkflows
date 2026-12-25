"""When the plan of the pipeline runs ``dotnet-verify``, whose inputs follow from its files."""

from __future__ import annotations

import json
import unittest

from tests.pipeline_fixtures import CONFIGURATION, SCHEMAS, PipelineFixture, git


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

    def test_root_working_directory_selection(self) -> None:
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

    def test_an_edited_pull_request_and_a_repository_without_the_part_do_not_run_it(self) -> None:
        self.commit({CONFIGURATION: 'version: 1\nparts:\n  dotnet-verify:\n    sdk-version: "10.0.x"\n', "README.md": "1\n"})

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
