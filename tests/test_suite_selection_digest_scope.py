"""The files that each shared CI digest covers, on a committed copy of the real part folders."""

from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path

from tests import temporary_support
from tests.isolated_imports import isolated_imports
from tests.suite_selection_fixtures import git, write

SHARED_FOLDER = Path(__file__).resolve().parents[1] / "actions"
# The shared steps of the hygiene checks that install a tool, with the two places in the pipeline that run them.
HYGIENE_STEPS = ("actions/hygiene-checks/action.yml", ".github/workflows/pipeline.yml#jobs.repository-hygiene",
                 ".github/workflows/pipeline.yml#jobs.plan.steps.hygiene-checks")


class SharedDigestScopeTests(unittest.TestCase):
    """What the registration in digests.py covers on a committed copy of the shared CI's part folders."""

    PARTS = ("recording", "suite-selection", "python-language-step", "repository-hygiene", "hygiene-checks", "pipeline",
             "dotnet-test", "dotnet-verify", "fs25-verify", "node-test", "powershell-test", "python-tests")

    # Files and pins that the digests of the real tree cover, by digest. A renamed file that a registration still names
    # leaves its digest without an error.
    COVERED = {
        "platform:linux": {".github/workflows/suite-jobs.yml#linux", "actions/recording/action.yml", "actions/recording/recording.py",
                           "actions/recording/strace_recording.py", "actions/recording/shared_lookup_report.py",
                           "actions/recording/stdlib_module_names.json", "actions/recording/toolchain_probes.json", "actions/suite-selection/suite_list.py"},
        "platform:windows": {".github/workflows/suite-jobs.yml#windows", "actions/recording/action.yml", "actions/recording/recording.py",
                             "actions/recording/etw_recording.py", "actions/recording/etw-consumer/build/EtwConsumer.dll", "actions/suite-selection/suite_list.py"},
        "tool:node": {".github/workflows/suite-jobs.yml#tool:node", "pins:node"},
        "tool:python": {".github/workflows/suite-jobs.yml#tool:python"},
        "tool:dotnet": {".github/workflows/suite-jobs.yml#tool:dotnet"},
        "tool:gitleaks": {".github/workflows/suite-jobs.yml#tool:gitleaks", "pins:tools/gitleaks"},
        "language:python": {".github/workflows/suite-jobs.yml#language:python",
                            "actions/python-language-step/action.yml", "actions/python-language-step/python_language_step.py",
                            "actions/repository-hygiene/install_tools.py", "actions/repository-hygiene/pins.py", "pins:python/mypy", "pins:python/ruff"},
        "part:custom": {"actions/pipeline/schema/v1/setups.json"},
        "part:dotnet-test": {"actions/dotnet-test/dotnet_test.py"},
        "part:dotnet-verify": {"actions/dotnet-verify/dotnet_verify.py"},
        "part:fs25-verify": {".github/workflows/pipeline.yml#jobs.fs25-verify", "actions/pipeline/timeouts.json#fs25-verify",
                             "actions/fs25-verify/verify.py", "actions/repository-hygiene/action.yml"},
        "part:powershell-test": {".github/workflows/pipeline.yml#jobs.powershell-test", "actions/pipeline/timeouts.json#powershell-test",
                                 "actions/powershell-test/action.yml"},
        "hygiene:actionlint": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/install_tools.py",
                               "actions/repository-hygiene/pins.py", "pins:tools/actionlint", "pins:tools/shellcheck", *HYGIENE_STEPS},
        "hygiene:zizmor": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/install_tools.py",
                           "actions/repository-hygiene/pins.py", "pins:tools/zizmor", *HYGIENE_STEPS},
        "hygiene:zizmor-policy": {"actions/repository-hygiene/zizmor-policy.yml"},
        "hygiene:packages": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/dependabot_coverage.py",
                             "actions/repository-hygiene/package-ecosystems.json"},
        "hygiene:markdown": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/link_check.py"},
        "hygiene:reuse": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/install_tools.py",
                          "actions/repository-hygiene/pins.py", "pins:python/reuse", *HYGIENE_STEPS},
    }
    # Per digest, what it must not cover.
    ELSEWHERE = {"platform:linux": ("etw", "pipeline.yml", "pins"), "platform:windows": ("strace", "etw-consumer/Program.cs", "etw_consumer_build", "pipeline.yml", "pins"),
                 "tool:": ("install_tools.py", "pins.py")}
    UNCOVERED = ("actions/pipeline/plan.py", "actions/pipeline/release.py", "actions/repository-hygiene/promote_v1.py",
                 "actions/recording/digests.py", "actions/recording/stdlib_names.py", "actions/recording/etw_consumer_build.py",
                 "actions/recording/etw-consumer/Program.cs", "actions/suite-selection/recording_modules.py",
                 "actions/suite-selection/ci_definition.py", "actions/suite-selection/landing_lookup.py",
                 "actions/suite-selection/reuse.py", "actions/suite-selection/revisions.py",
                 "actions/suite-selection/suite_selection.py", "actions/suite-selection/unrecorded.py")

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._template_temporary = temporary_support.Directory()
        cls.addClassCleanup(cls._template_temporary.cleanup)
        cls._template_repo = Path(cls._template_temporary.name) / "repo"
        for part in cls.PARTS:
            shutil.copytree(SHARED_FOLDER / part, cls._template_repo / "actions" / part, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("pipeline.yml", "suite-jobs.yml"):
            target = cls._template_repo / ".github" / "workflows" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SHARED_FOLDER.parent / ".github" / "workflows" / name, target)
        git(cls._template_repo, "init", "-q")
        git(cls._template_repo, "add", "-A", "-f", ".")
        git(cls._template_repo, "commit", "-q", "--allow-empty", "-m", "fixture")

    def setUp(self) -> None:
        self.temporary = temporary_support.Directory()
        self.addCleanup(self.temporary.cleanup)
        self.repo = Path(self.temporary.name) / "repo"
        shutil.copytree(self._template_repo, self.repo)

    def load(self, relative: str, name: str):
        path = self.repo / "actions" / relative
        with isolated_imports((path.parent, self.repo / "actions" / "suite-selection")) as load:
            return load(path, name)

    def scopes(self) -> dict[str, set[str]]:
        """What each digest of the copy covers, by repository path."""
        def by_path(name: str) -> str:
            return name[3:] if name.startswith("../") else name if name.startswith("pins:") else "actions/" + name

        return {name: {by_path(entry) for entry in entries} for name, entries in self.load("recording/digests.py", "digests").shared_digest_entries().items()}

    def commit(self) -> str:
        git(self.repo, "add", "-A", "-f", ".")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "fixture")
        return git(self.repo, "rev-parse", "HEAD").strip()

    def test_each_digest_covers_what_its_checks_use_and_nothing_of_another_check(self) -> None:
        scopes = self.scopes()
        for name, covered in self.COVERED.items():
            with self.subTest(covered=name):
                self.assertLessEqual(covered, scopes[name])
        for prefix, others in self.ELSEWHERE.items():
            for name in (name for name in scopes if name.startswith(prefix)):
                with self.subTest(elsewhere=name):
                    self.assertFalse([entry for entry in scopes[name] if any(other in entry for other in others)])
        for path in self.UNCOVERED:
            with self.subTest(uncovered=path):
                self.assertTrue((self.repo / path).is_file())
                self.assertFalse([name for name, entries in scopes.items() if path in entries])
        self.assertFalse([entry for entries in scopes.values() for entry in entries if "/consumer-kit/" in entry],
                         "no digest covers a consumer kit, which no job runs")

    def installed_tools(self) -> set[str]:
        """Every tool that a suite job can install: the ones that a setup or the configuration file can name, and each
        name that a step's condition in the workflow of the suite jobs reads among the job's tools or pinned tools."""
        suite_list, ci_definition = self.load("suite-selection/suite_list.py", "suite_list"), self.load("suite-selection/ci_definition.py", "ci_definition")
        workflow = ci_definition.read_yaml((self.repo / ".github/workflows/suite-jobs.yml").read_text(encoding="utf-8"), "suite-jobs.yml")
        conditions = [ci_definition.condition_text(step) for job in workflow["jobs"].values() for step in job["steps"]]
        read = {name for term in (ci_definition.TOOL_TERM, ci_definition.PINNED_TERM) for condition in conditions for name in term.findall(condition)}
        nameable = {*suite_list.TOOLS, *suite_list.PINNED_TOOLS}
        self.assertEqual(nameable, read, "the suite jobs install every tool that can be named, and no other")
        return nameable

    def test_every_tool_that_a_suite_job_installs_has_a_digest_over_its_install_steps_on_both_platforms(self) -> None:
        entries = self.load("recording/digests.py", "digests").shared_digest_entries()
        for tool in sorted(self.installed_tools()):
            with self.subTest(tool=tool):
                self.assertIn(f"tool:{tool}", entries)
                steps = json.loads(entries[f"tool:{tool}"][f"../.github/workflows/suite-jobs.yml#tool:{tool}"])
                self.assertEqual({"linux", "windows"}, set(steps))

    def test_a_step_for_one_tool_moves_the_digest_of_that_tool_alone(self) -> None:
        before = self.commit()
        workflow = self.repo / ".github" / "workflows" / "suite-jobs.yml"
        text = workflow.read_text(encoding="utf-8")
        promote = self.load("repository-hygiene/promote_v1.py", "promote_v1")
        for tool, action in (("python", "actions/setup-python@"), ("node", "actions/setup-node@"), ("dotnet", "actions/setup-dotnet@")):
            with self.subTest(tool=tool):
                self.assertEqual(2, text.count(action), "one step per platform")
                workflow.write_text(text.replace(action, action + "0", 1), encoding="utf-8")
                self.assertEqual([f"tool:{tool}"], promote.moved_digests(self.repo, before, self.commit()))

    def test_promote_v1_takes_the_digests_that_the_commit_s_own_jobs_take(self) -> None:
        promote, commit = self.load("repository-hygiene/promote_v1.py", "promote_v1"), self.commit()
        self.assertEqual(self.load("recording/digests.py", "digests").shared_digests(), promote.commit_digests(self.repo, commit))
        for relative in ("actions/python-language-step/consumer-kit/README.md", "actions/pipeline/consumer-kit/README.md"):
            write(self.repo, relative, "changed\n")
        self.assertEqual([], promote.moved_digests(self.repo, commit, self.commit()), "a consumer kit moves no digest")

    def test_a_digest_that_cannot_be_taken_over_all_that_it_covers_fails_and_names_what_is_missing(self) -> None:
        workflow, timeouts = ".github/workflows/pipeline.yml", "actions/pipeline/timeouts.json"
        pipeline = (self.repo / workflow).read_text(encoding="utf-8")
        promote = self.load("repository-hygiene/promote_v1.py", "promote_v1")
        for case, relative, text, message in (
            ("no part folder", "actions/dotnet-test", None, "dotnet-test for part dotnet-test is missing or empty"),
            ("no workflow", workflow, None, "pipeline.yml is missing"), ("no timeouts", timeouts, None, "timeouts.json is missing"),
            ("no part job", workflow, pipeline.replace("\n  dotnet-test:\n", "\n   dotnet-test:\n", 1), "the job of the part dotnet-test cannot be found"),
            ("timeouts without JSON", timeouts, "{bad", "timeouts.json cannot be read"),
            ("timeouts of a wrong type", timeouts, '{"dotnet-test": true}\n', "timeouts.json must map job names"),
        ):
            with self.subTest(case=case):
                target = self.repo / relative
                if target.is_dir():
                    temporary_support.remove_tree(target)
                elif text is None:
                    target.unlink()
                else:
                    write(self.repo, relative, text)
                commit = self.commit()
                git(self.repo, "checkout", "-q", "HEAD~1", "--", ".")
                with self.assertRaisesRegex(promote.DigestScopeError, message):
                    promote.commit_digests(self.repo, commit)

    def test_a_comment_inside_a_job_keeps_the_rest_of_it_in_the_job_text(self) -> None:
        digests = self.load("recording/digests.py", "digests")
        workflow = ("name: Pipeline\njobs:\n  plan:\n    runs-on: ubuntu-26.04\n\n"
                    "  node-test:\n    needs: plan\n  # a comment at the job's indentation\n    steps:\n      - uses: $/actions/node-test\n\n"
                    "  # a comment between jobs\n\n  python-test:\n    needs: plan\n")
        self.assertEqual("name: Pipeline\n  node-test:\n    needs: plan\n  # a comment at the job's indentation\n    steps:\n"
                         "      - uses: $/actions/node-test\n", digests.part_job_text(workflow, "node-test"))
        self.assertEqual("name: Pipeline\n  python-test:\n    needs: plan\n", digests.part_job_text(workflow, "python-test"))

    def test_hygiene_check_digests_and_shared_digest_helpers_stay_in_step_across_part_folders(self) -> None:
        actions = self.repo / "actions"
        with isolated_imports((actions / "repository-hygiene", actions / "pipeline", actions / "suite-selection")) as load:
            hygiene_mod = load(actions / "repository-hygiene" / "hygiene.py", "hygiene")
            plan_mod = load(actions / "pipeline" / "plan.py", "plan")
            lookup_mod = load(actions / "suite-selection" / "landing_lookup.py", "landing_lookup")
        check_keys = sorted(hygiene_mod.CHECK_DIGESTS)
        checks = sorted(c for c in hygiene_mod.CHECKS if c != "workflows")
        digest_names = sorted({name for names in hygiene_mod.CHECK_DIGESTS.values() for name in names})
        good = {"a": "0" * 64, "b": "1" * 64}
        other = {"a": "0" * 64, "c": "2" * 64}
        for sample in (good, {}, None, "bad", {"": "0" * 64}, {"a": "not-hex"}):
            self.assertEqual(lookup_mod.parse_digests(sample), plan_mod.parse_digests(sample), sample)
        self.assertEqual(lookup_mod.moved_digest_names(good, other), {"b", "c"})
        self.assertEqual(plan_mod.moved_digest_names(good, other), {"b", "c"})
        self.assertEqual(checks, check_keys)
        self.assertEqual(sorted(name for name in self.scopes() if name.startswith("hygiene:")), digest_names)


if __name__ == "__main__":
    unittest.main()
