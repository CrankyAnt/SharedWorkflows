"""The files that each shared CI digest covers, on a committed copy of the real part folders."""

from __future__ import annotations

import shutil
import unittest
from pathlib import Path

from tests import temporary_support
from tests.isolated_imports import isolated_imports
from tests.suite_selection_fixtures import git, write

SHARED_FOLDER = Path(__file__).resolve().parents[1] / "actions"


class SharedDigestScopeTests(unittest.TestCase):
    """The digests that recording.py takes in a job and those that promote_v1.py takes from a commit name the same
    digests over the same files, on a committed copy of the shared CI's part folders."""

    PARTS = ("recording", "suite-selection", "python-language-step", "repository-hygiene", "pipeline",
             "dotnet-test", "dotnet-verify", "fs25-verify", "node-test", "powershell-test", "python-tests")

    # Files and pins that the digests of the real tree cover, by digest. A renamed file that a registration still names
    # leaves its digest without an error, on both sides alike.
    COVERED = {
        "platform:linux": {".github/workflows/suite-jobs.yml", "actions/recording/action.yml", "actions/recording/recording.py",
                           "actions/suite-selection/recording_modules.py", "actions/suite-selection/suite_list.py"},
        "platform:windows": {".github/workflows/suite-jobs.yml", "actions/recording/action.yml", "actions/recording/recording.py",
                             "actions/suite-selection/recording_modules.py", "actions/suite-selection/suite_list.py",
                             "actions/recording/etw_consumer_build.py", "actions/recording/etw-consumer/EtwConsumer.csproj",
                             "actions/recording/etw-consumer/Program.cs", "actions/recording/etw-consumer/build/EtwConsumer.dll",
                             "actions/recording/etw-consumer/global.json", "actions/recording/etw-consumer/packages.lock.json"},
        "tool:node": {"pins:node"},
        "tool:gitleaks": {"actions/repository-hygiene/install_tools.py", "actions/repository-hygiene/pins.py", "pins:tools/gitleaks"},
        "language:python": {"actions/python-language-step/action.yml", "actions/python-language-step/python_language_step.py",
                            "actions/repository-hygiene/install_tools.py", "actions/repository-hygiene/pins.py", "pins:python/mypy", "pins:python/ruff"},
        "part:custom": {"actions/pipeline/schema/v1/setups.json"},
        "part:dotnet-test": {"actions/dotnet-test/dotnet_test.py"},
        "part:dotnet-verify": {"actions/dotnet-verify/dotnet_verify.py"},
        "part:fs25-verify": {".github/workflows/pipeline.yml#jobs.fs25-verify", "actions/pipeline/timeouts.json#fs25-verify",
                             "actions/fs25-verify/verify.py", "actions/repository-hygiene/action.yml"},
        "part:powershell-test": {".github/workflows/pipeline.yml#jobs.powershell-test", "actions/pipeline/timeouts.json#powershell-test",
                                 "actions/powershell-test/action.yml"},
        "hygiene:actionlint": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/install_tools.py",
                               "actions/repository-hygiene/pins.py", "pins:tools/actionlint", "pins:tools/shellcheck"},
        "hygiene:zizmor": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/install_tools.py",
                           "actions/repository-hygiene/pins.py", "pins:tools/zizmor"},
        "hygiene:zizmor-policy": {"actions/repository-hygiene/zizmor-policy.yml"},
        "hygiene:packages": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/dependabot_coverage.py",
                             "actions/repository-hygiene/package-ecosystems.json"},
        "hygiene:markdown": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/link_check.py"},
        "hygiene:reuse": {"actions/repository-hygiene/hygiene.py", "actions/repository-hygiene/install_tools.py",
                          "actions/repository-hygiene/pins.py", "pins:python/reuse"},
    }
    UNCOVERED = ("actions/pipeline/plan.py", "actions/pipeline/release.py", "actions/repository-hygiene/promote_v1.py",
                 "actions/suite-selection/ci_definition.py", "actions/suite-selection/reuse.py", "actions/suite-selection/revisions.py",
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

    def _load_recording_and_promote(self, repo: Path):
        actions = repo / "actions"
        with isolated_imports((actions / "recording", actions / "suite-selection", actions / "repository-hygiene")) as load:
            recording_mod = load(actions / "recording" / "recording.py", "recording")
            promote_mod = load(actions / "repository-hygiene" / "promote_v1.py", "promote_v1")
        return recording_mod, promote_mod

    def _load_promote(self, repo: Path):
        hygiene_dir = repo / "actions" / "repository-hygiene"
        with isolated_imports((hygiene_dir,)) as load:
            return load(hygiene_dir / "promote_v1.py", "promote_v1")

    def scopes(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """The scopes of recording.py on the copy's files and of promote_v1.py on its commit, both by repository path."""
        if git(self.repo, "status", "--porcelain"):
            git(self.repo, "add", "-A", "-f", ".")
            git(self.repo, "commit", "-q", "--allow-empty", "-m", "fixture")
        recording_mod, promote_mod = self._load_recording_and_promote(self.repo)

        def by_path(name: str) -> str:
            return name[3:] if name.startswith("../") else name if name.startswith("pins:") else "actions/" + name

        recorded = {name: sorted(by_path(entry) for entry in entries) for name, entries in recording_mod.shared_digest_scopes().items()}
        promoted = promote_mod.commit_digest_scopes(self.repo, "HEAD")
        return recorded, promoted

    def test_both_take_the_same_digests_over_the_same_files(self) -> None:
        recorded, promoted = self.scopes()
        self.assertEqual(sorted(recorded), sorted(promoted))
        for name in recorded:
            with self.subTest(digest=name):
                self.assertEqual(recorded[name], promoted[name])
        for name, covered in self.COVERED.items():
            with self.subTest(covered=name):
                self.assertLessEqual(covered, set(recorded[name]))
        self.assertFalse([entry for entry in recorded["platform:linux"] if "etw" in entry], "the ETW consumer is Windows-only")
        for path in self.UNCOVERED:
            with self.subTest(uncovered=path):
                self.assertTrue((self.repo / path).is_file())
                self.assertFalse([name for name, entries in recorded.items() if path in entries])
        self.assertFalse([entry for entries in recorded.values() for entry in entries if "/consumer-kit/" in entry],
                         "no digest covers a consumer kit, which no job runs")

    def test_a_consumer_kit_file_moves_no_digest_of_a_commit(self) -> None:
        before = git(self.repo, "rev-parse", "HEAD").strip()
        for relative in ("actions/python-language-step/consumer-kit/README.md", "actions/pipeline/consumer-kit/README.md"):
            write(self.repo, relative, "changed\n")
        git(self.repo, "add", "-A", "-f", ".")
        git(self.repo, "commit", "-q", "-m", "kit")
        promote_mod = self._load_promote(self.repo)
        self.assertEqual([], promote_mod.moved_digests(self.repo, before, "HEAD"))

    def part_job_texts(self, workflow: str, jobs: list[str]) -> tuple[dict, dict]:
        recording_mod, promote_mod = self._load_recording_and_promote(self.repo)
        return ({job: recording_mod.part_job_text(workflow, job) for job in jobs},
                {job: promote_mod.part_job_text(workflow, job) for job in jobs})

    def test_both_read_the_same_job_text_and_a_comment_inside_a_job_keeps_the_rest_of_it(self) -> None:
        pipeline = (self.repo / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
        parts = ["custom", "dotnet-test", "dotnet-verify", "fs25-verify", "node-test", "powershell-test", "python-test", "python-verify"]
        recorded, promoted = self.part_job_texts(pipeline, parts)
        for part in parts:
            with self.subTest(part=part):
                self.assertIsNotNone(recorded[part])
                self.assertEqual(recorded[part], promoted[part])
        workflow = ("name: Pipeline\njobs:\n  plan:\n    runs-on: ubuntu-26.04\n\n"
                    "  node-test:\n    needs: plan\n  # a comment at the job's indentation\n    steps:\n      - uses: $/actions/node-test\n\n"
                    "  # a comment between jobs\n\n  python-test:\n    needs: plan\n")
        recorded, promoted = self.part_job_texts(workflow, ["node-test", "python-test"])
        self.assertEqual(recorded, promoted)
        self.assertEqual("name: Pipeline\n  node-test:\n    needs: plan\n  # a comment at the job's indentation\n    steps:\n"
                         "      - uses: $/actions/node-test\n", recorded["node-test"])
        self.assertEqual("name: Pipeline\n  python-test:\n    needs: plan\n", recorded["python-test"])

    def test_promote_v1_fails_on_a_commit_whose_pipeline_workflow_does_not_hold_a_part_job_as_expected(self) -> None:
        workflow = self.repo / ".github" / "workflows" / "pipeline.yml"
        workflow.write_text(workflow.read_text(encoding="utf-8").replace("\n  dotnet-test:\n", "\n   dotnet-test:\n", 1), encoding="utf-8")
        git(self.repo, "add", "-A", "-f", ".")
        git(self.repo, "commit", "-q", "-m", "fixture")
        promote_mod = self._load_promote(self.repo)
        with self.assertRaises(promote_mod.DigestScopeError) as context:
            promote_mod.commit_digests(self.repo, "HEAD")
        self.assertIn("the job of the part dotnet-test cannot be found in .github/workflows/pipeline.yml", str(context.exception))

    def test_promote_v1_fails_loudly_when_a_part_folder_or_pipeline_workflow_is_missing(self) -> None:
        for case, remove in (("missing folder", self.repo / "actions" / "dotnet-test"),
                             ("missing workflow", self.repo / ".github" / "workflows" / "pipeline.yml"),
                             ("missing timeouts", self.repo / "actions" / "pipeline" / "timeouts.json")):
            with self.subTest(case=case):
                copy = Path(self.temporary.name) / case.replace(" ", "-")
                shutil.copytree(self.repo, copy)
                target = copy / remove.relative_to(self.repo)
                if target.is_dir():
                    temporary_support.remove_tree(target)
                else:
                    target.unlink()
                git(copy, "add", "-A", "-f", ".")
                git(copy, "commit", "-q", "-m", "fixture")
                promote_mod = self._load_promote(copy)
                with self.assertRaises(promote_mod.DigestScopeError) as context:
                    promote_mod.commit_digests(copy, "HEAD")
                expected_name = "dotnet-test" if "folder" in case else "timeouts.json" if "timeouts" in case else "pipeline.yml"
                self.assertIn(expected_name, str(context.exception))
                if case == "missing folder":
                    with self.assertRaisesRegex(promote_mod.DigestScopeError, "dotnet-test"):
                        promote_mod.commit_digests(copy, "HEAD", require_complete=False)

    def test_promote_v1_fails_loudly_on_unreadable_timeouts_and_handles_historical_base_commits(self) -> None:
        # Unreadable/malformed timeouts.json fails loudly in promote_v1.commit_digests.
        for label, bad_content in (("invalid json", "{bad"), ("wrong type", '{"dotnet-test": true}\n')):
            with self.subTest(timeouts=label):
                copy = Path(self.temporary.name) / f"bad-timeouts-{label.replace(' ', '-')}"
                shutil.copytree(self.repo, copy)
                (copy / "actions" / "pipeline" / "timeouts.json").write_text(bad_content, encoding="utf-8")
                git(copy, "add", "-A", "-f", ".")
                git(copy, "commit", "-q", "-m", "fixture")
                promote_mod = self._load_promote(copy)
                with self.assertRaises(promote_mod.DigestScopeError) as context:
                    promote_mod.commit_digests(copy, "HEAD")
                self.assertIn("timeouts.json", str(context.exception))
        # Historical old_commit predating timeouts.json and plan light-check steps still compares in moved_digests.
        hist = Path(self.temporary.name) / "historical-base"
        shutil.copytree(self.repo, hist)
        timeouts_saved = (hist / "actions" / "pipeline" / "timeouts.json").read_bytes()
        workflow_saved = (hist / ".github" / "workflows" / "pipeline.yml").read_bytes()
        (hist / "actions" / "pipeline" / "timeouts.json").unlink()
        (hist / ".github" / "workflows" / "pipeline.yml").write_text(
            workflow_saved.decode("utf-8").replace("        id: coverage\n", "").replace("        id: links\n", ""),
            encoding="utf-8",
        )
        git(hist, "add", "-A", "-f", ".")
        git(hist, "commit", "-q", "-m", "historical v1")
        old_sha = git(hist, "rev-parse", "HEAD").strip()
        (hist / "actions" / "pipeline" / "timeouts.json").write_bytes(timeouts_saved)
        (hist / ".github" / "workflows" / "pipeline.yml").write_bytes(workflow_saved)
        git(hist, "add", "-A", "-f", ".")
        git(hist, "commit", "-q", "-m", "new main")
        promote_mod = self._load_promote(hist)
        moved = set(promote_mod.moved_digests(hist, old_sha, "HEAD"))
        self.assertLessEqual({"part:custom", "part:dotnet-test", "hygiene:packages", "hygiene:markdown"}, moved)

    def test_hygiene_check_digests_and_shared_digest_helpers_stay_in_step_across_part_folders(self) -> None:
        recorded, promoted = self.scopes()
        actions = self.repo / "actions"
        with isolated_imports((actions / "repository-hygiene", actions / "pipeline", actions / "suite-selection")) as load:
            hygiene_mod = load(actions / "repository-hygiene" / "hygiene.py", "hygiene")
            plan_mod = load(actions / "pipeline" / "plan.py", "plan")
            reuse_mod = load(actions / "suite-selection" / "reuse.py", "reuse")
        check_keys = sorted(hygiene_mod.CHECK_DIGESTS)
        checks = sorted(c for c in hygiene_mod.CHECKS if c != "workflows")
        digest_names = sorted({name for names in hygiene_mod.CHECK_DIGESTS.values() for name in names})
        good = {"a": "0" * 64, "b": "1" * 64}
        other = {"a": "0" * 64, "c": "2" * 64}
        for sample in (good, {}, None, "bad", {"": "0" * 64}, {"a": "not-hex"}):
            vals = [reuse_mod.parse_digests(sample), plan_mod.parse_digests(sample), hygiene_mod.parse_digests(sample)]
            self.assertEqual(vals[0], vals[1], sample)
            self.assertEqual(vals[1], vals[2], sample)
        self.assertEqual(reuse_mod.moved_digest_names(good, other), {"b", "c"})
        self.assertEqual(plan_mod.moved_digest_names(good, other), {"b", "c"})
        self.assertEqual(hygiene_mod.moved_digest_names(good, other), {"b", "c"})
        self.assertEqual(checks, check_keys)
        recorded_hygiene = sorted(name for name in recorded if name.startswith("hygiene:"))
        promoted_hygiene = sorted(name for name in promoted if name.startswith("hygiene:"))
        self.assertEqual(recorded_hygiene, digest_names)
        self.assertEqual(promoted_hygiene, digest_names)

    def test_a_folder_added_to_one_side_only_breaks_the_tie(self) -> None:
        recording_script = self.repo / "actions" / "recording" / "recording.py"
        text = recording_script.read_text(encoding="utf-8")
        recording_script.write_text(text.replace('"custom": (),', '"custom": (SHARED_FOLDER / "pipeline",),', 1), encoding="utf-8")
        recorded, promoted = self.scopes()
        self.assertNotEqual(recorded["part:custom"], promoted["part:custom"])
        promote_script = self.repo / "actions" / "repository-hygiene" / "promote_v1.py"
        text = promote_script.read_text(encoding="utf-8")
        promote_script.write_text(text.replace('LANGUAGE_STEP_FOLDERS = {"python": "actions/python-language-step"}',
                                               'LANGUAGE_STEP_FOLDERS = {"python": "actions/python-language-step", "node": "actions/node-test"}', 1),
                                  encoding="utf-8")
        recorded, promoted = self.scopes()
        self.assertIn("language:node", promoted)
        self.assertNotIn("language:node", recorded)


if __name__ == "__main__":
    unittest.main()
