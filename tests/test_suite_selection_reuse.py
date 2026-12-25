"""Reuse keys, default-branch records, the behaviour of the shared CI digests and dispatch commits of select."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

from tests import temporary_support
from tests.isolated_imports import isolated_imports
from tests.suite_selection_fixtures import git, write
from tests.suite_selection_reuse_support import (
    SHARED_FOLDER,
    FixtureRepository,
    reuse,
    suite_selection,
)

class DefaultBranchRecordTests(FixtureRepository):
    """Passed default-branch runs store a structured record that pull requests restore for exact-key takeover."""

    LABELS = ("--runner-label", "linux=ubuntu-26.04", "--runner-label", "windows=windows-2025", "--setup-version", "python=3.13")
    DIGESTS = {"language:python": "3" * 64, "platform:linux": "a" * 64, "platform:windows": "1" * 64, "tool:gitleaks": "2" * 64}
    ALL_PASSED = [
        ("pr-only", "tests/test_pr.py"),
        ("both", "tests/test_both.py"),
        ("main-only", "tests/test_main.py"),
        ("per-entry", "tests/test_one.py"),
        ("per-entry", "tests/test_two.py"),
        ("windows", "tests/test_win.py"),
    ]

    def setUp(self) -> None:
        super().setUp()
        self.default_record = self.root.parent / "default-record.json"
        self.pr_record = self.root.parent / "pr-record.json"

    def write_shared_lookup(self, digests: dict[str, str], previous: dict[str, str] | None = None, run: int | None = None) -> Path:
        path = self.root.parent / "shared-lookup.json"
        payload = {"digests": digests, "previous": previous, "reason": "fixture", "run": run}
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def store_default(self, outputs: dict[str, str], passed: list[tuple[str, str]], run: int, commit: str,
                      digests: dict[str, str] | None = None, *, extra_jobs: dict[str, dict] | None = None) -> bool:
        needs = self.root.parent / "default-needs.json"
        jobs = {"plan": {"result": "success", "outputs": outputs}, "suite-selection-jobs": {"result": "success", "outputs": {}}}
        if extra_jobs:
            jobs.update(extra_jobs)
        needs.write_text(json.dumps(jobs), encoding="utf-8")
        directory = self.root.parent / f"default-passed-{run}"
        if directory.exists():
            temporary_support.remove_tree(directory)
        (directory / "suite-results-shard-1").mkdir(parents=True)
        (directory / "suite-results-shard-1" / "passed.json").write_text(
            json.dumps([{"suite": s, "entry": e} for s, e in passed]), encoding="utf-8")
        tree = git(self.root, "rev-parse", f"{commit}^{{tree}}")
        github_output = self.root.parent / "default-store-output.txt"
        github_output.unlink(missing_ok=True)
        digests_arg = json.dumps(digests, sort_keys=True, separators=(",", ":")) if digests is not None else ""
        with redirect_stdout(io.StringIO()):
            code = suite_selection.main([
                "store", "--default-branch", "--needs", str(needs), "--selection-job", "plan",
                "--passed", str(directory), "--run-id", str(run), "--commit", commit, "--tree", tree,
                "--digests", digests_arg, "--output", str(self.default_record), "--github-output", str(github_output),
            ])
        self.assertEqual(code, 0)
        return github_output.read_text(encoding="utf-8") == "stored=true\n"

    def test_a_passed_default_branch_run_stores_passed_keys_tested_tree_and_digests(self) -> None:
        lookup = self.root.parent / "lookup.json"
        lookup.write_text(json.dumps({"case": "own", "head": self.base, "landing_base": None, "reason": "first push"}), encoding="utf-8")
        shared = self.write_shared_lookup(self.DIGESTS, previous=None)
        outputs, _, _ = self.select("--lookup", str(lookup), "--shared-lookup", str(shared),
                                    "--default-record", str(self.default_record), *self.LABELS)
        self.assertTrue(self.store_default(outputs, self.ALL_PASSED, 7001, self.base, self.DIGESTS))
        stored = json.loads(self.default_record.read_text(encoding="utf-8"))
        self.assertEqual(3, stored["version"])
        self.assertEqual(7001, stored["run_id"])
        self.assertEqual(self.base, stored["commit"])
        self.assertEqual(git(self.root, "rev-parse", f"{self.base}^{{tree}}"), stored["tree"])
        self.assertEqual(self.DIGESTS, stored["digests"])
        self.assertEqual(6, len(stored["passed"]))
        self.assertEqual({7001}, set(stored["passed"].values()))

    def test_a_job_that_did_not_succeed_stops_the_default_branch_record_but_not_the_other_passes_of_a_pull_request(self) -> None:
        lookup = self.root.parent / "lookup.json"
        lookup.write_text(json.dumps({"case": "own", "head": self.base, "landing_base": None, "reason": "first push"}), encoding="utf-8")
        shared = self.write_shared_lookup(self.DIGESTS, previous=None)
        outputs, _, _ = self.select("--lookup", str(lookup), "--shared-lookup", str(shared),
                                    "--default-record", str(self.default_record), *self.LABELS)
        for bad_result in ("cancelled", "failure", "timed_out"):
            with self.subTest(default_branch_job_result=bad_result):
                self.default_record.unlink(missing_ok=True)
                self.assertFalse(self.store_default(outputs, self.ALL_PASSED, 7002, self.base, self.DIGESTS,
                                                    extra_jobs={"repository-hygiene": {"result": bad_result, "outputs": {}}}))
                self.assertFalse(self.default_record.exists())
        # A failed plan job still writes no default-branch record, even with a written plan and successful selection.
        self.default_record.unlink(missing_ok=True)
        self.assertFalse(self.store_default(
            outputs, self.ALL_PASSED, 7004, self.base, self.DIGESTS,
            extra_jobs={"plan": {"result": "failure", "outputs": {**outputs, "plan": '{"parts":{}}', "selection": "success"}}},
        ))
        self.assertFalse(self.default_record.exists())
        # A shard that reached its time limit ends the suite jobs cancelled: the default branch stores nothing, and a pull
        # request the passes that its other shards uploaded, whatever became of the jobs without units.
        self.assertFalse(self.store_default(outputs, self.ALL_PASSED[:1], 7003, self.base, self.DIGESTS,
                                            extra_jobs={"suite-selection-jobs": {"result": "cancelled", "outputs": {}}}))
        needs = self.root.parent / "cancelled-shard-needs.json"
        directory = self.root.parent / "cancelled-shard-passed"
        (directory / "suite-results-shard-1").mkdir(parents=True)
        (directory / "suite-results-shard-1" / "passed.json").write_text(
            json.dumps([{"suite": suite, "entry": entry} for suite, entry in self.ALL_PASSED[:1]]), encoding="utf-8")
        github_output = self.root.parent / "cancelled-shard-store-output.txt"
        finished = {key: 7005 for key, unit in json.loads(outputs["units"]).items()
                    if [(unit["suite"], entry) for entry in unit["entries"]] == self.ALL_PASSED[:1]}
        self.assertEqual(1, len(finished))
        for plan, expected in (("success", finished), ("cancelled", None)):
            with self.subTest(pull_request_plan=plan):
                needs.write_text(json.dumps({
                    "plan": {"result": plan, "outputs": outputs},
                    "custom": {"result": "cancelled", "outputs": {}},
                    "suite-selection-jobs": {"result": "cancelled", "outputs": {}},
                }), encoding="utf-8")
                self.pr_record.unlink(missing_ok=True)
                github_output.unlink(missing_ok=True)
                with redirect_stdout(io.StringIO()):
                    code = suite_selection.main([
                        "store", "--needs", str(needs), "--selection-job", "plan", "--passed", str(directory),
                        "--run-id", "7005", "--commit", self.base, "--tree", self.base, "--output", str(self.pr_record), "--github-output", str(github_output),
                    ])
                self.assertEqual(0, code)
                self.assertEqual("stored=false\n" if expected is None else "stored=true\n", github_output.read_text(encoding="utf-8"))
                stored = json.loads(self.pr_record.read_text(encoding="utf-8"))["passed"] if self.pr_record.exists() else None
                self.assertEqual(expected, stored)

    def test_a_pull_request_takes_over_from_the_default_branch_record_only_when_inputs_are_identical(self) -> None:
        # Default branch passes at base under DIGESTS.
        lookup = self.root.parent / "lookup.json"
        lookup.write_text(json.dumps({"case": "own", "head": self.base, "landing_base": None, "reason": "first push"}), encoding="utf-8")
        shared_first = self.write_shared_lookup(self.DIGESTS, previous=None)
        outputs, _, _ = self.select("--lookup", str(lookup), "--shared-lookup", str(shared_first),
                                    "--default-record", str(self.default_record), *self.LABELS)
        self.assertTrue(self.store_default(outputs, self.ALL_PASSED, 7010, self.base, self.DIGESTS))

        # A PR edits src/feature.py, then reverts it in a second commit on the branch? Even simpler: PR changes
        # an unread file and forces selection via a shared digest move on a different platform, OR PR changes
        # src/feature.py (different inputs -> runs) while a suite whose inputs match main's record is taken over.
        # Here we force every suite to be considered (via previous=None in shared-lookup, simulating a PR that
        # selected suites whose inputs match main's record) and change src/feature.py on the PR:
        # main-only and per-entry:test_two.py have identical inputs to main (taken over from run 7010),
        # while pr-only, both, per-entry:test_one.py, and windows changed src/feature.py (must run!).
        pr_head = self.commit("pr change", {"src/feature.py": "feature v2\n"})
        shared_missing = self.write_shared_lookup(self.DIGESTS, previous=None)
        pr_outputs, printed, _ = self.select(
            "--base", self.base, "--head", pr_head, "--compare", "merge-base",
            "--shared-lookup", str(shared_missing), "--results", str(self.pr_record),
            "--default-record", str(self.default_record), *self.LABELS,
        )
        self.assertEqual({"pr-only": "run", "both": "run", "main-only": "skip", "per-entry": "run", "windows": "run"},
                         json.loads(pr_outputs["suites"]), printed)
        self.assertEqual(["tests/test_one.py"], json.loads(pr_outputs["entries"])["per-entry"])
        self.assertEqual({7010}, set(json.loads(pr_outputs["reused"]).values()))
        self.assertEqual(2, len(json.loads(pr_outputs["reused"])), "only main-only and per-entry:test_two.py match main's record")
        self.assertIn("main-only: skip (takes over the passes of 1 entry file from run 7010)", printed)

        # Changing the digest or runner label invalidates takeover even for main-only.
        moved = dict(self.DIGESTS, **{"platform:linux": "f" * 64})
        shared_moved = self.write_shared_lookup(moved, previous=self.DIGESTS, run=7010)
        moved_outputs, _, _ = self.select(
            "--base", self.base, "--head", pr_head, "--compare", "merge-base",
            "--shared-lookup", str(shared_moved), "--results", str(self.pr_record),
            "--default-record", str(self.default_record), *self.LABELS,
        )
        self.assertEqual("run", json.loads(moved_outputs["suites"])["main-only"])
        self.assertEqual({}, json.loads(moved_outputs["reused"]))

        # A manual re-run (--run-attempt 2) takes over nothing from the default-branch record.
        rerun_outputs, _, _ = self.select(
            "--base", self.base, "--head", pr_head, "--compare", "merge-base",
            "--shared-lookup", str(shared_missing), "--results", str(self.pr_record),
            "--default-record", str(self.default_record), "--run-attempt", "2", *self.LABELS,
        )
        self.assertEqual("run", json.loads(rerun_outputs["suites"])["main-only"])
        self.assertEqual({}, json.loads(rerun_outputs["reused"]))


class WholeSuiteKeyTests(unittest.TestCase):
    """The reuse key of a suite selected as a whole holds each entry file with its content."""

    SUITES = {"always": [], "suites": [{"name": "unit", "entries": ["tests/test_*.py"], "paths": ["lib/a.py", "tests/test_a.py"]}]}

    def key(self, files: dict[str, str]) -> str:
        suite_list = suite_selection.resolve_entries(suite_selection.parse_suite_list(json.dumps(self.SUITES)), set(files))
        units = suite_selection.reuse_units(suite_selection.every_suite(suite_list), suite_list, reuse.Tree(files, suite_selection.matches),
                                            {}, {})
        self.assertEqual([unit.entries for unit in units], [tuple(sorted(file for file in files if file.startswith("tests/")))])
        return units[0].key

    def test_the_key_changes_with_the_content_of_an_entry_file_that_the_stored_lists_do_not_match(self) -> None:
        files = {"lib/a.py": "a", "tests/test_a.py": "a", "tests/test_new.py": "new", "stray.txt": "stray"}
        key = self.key(files)
        self.assertNotEqual(self.key(files | {"tests/test_new.py": "changed"}), key)
        self.assertNotEqual(self.key({path: content for path, content in files.items() if path != "tests/test_new.py"}), key,
                            "a tree without the entry file has another key")
        self.assertEqual(self.key(files | {"stray.txt": "changed"}), key, "a file that is no read and no entry file leaves the key")


class SharedDigestTests(unittest.TestCase):
    """What moves each shared CI digest, on a small invented tree of part folders around the real digest program.
    ``tests/test_suite_selection_digest_scope.py`` holds which real files each digest covers."""

    PROGRAM = ("recording/digests.py", "suite-selection/ci_definition.py", "suite-selection/recording_modules.py", "suite-selection/suite_list.py")
    # What the recording step loads: a program that imports one module for both platforms and one for each of them.
    RECORDING = {"recording/recording.py": "import sys\n\nimport suite_list\n\n\ndef check():\n    if sys.platform == 'win32':\n        import etw_recording\n"
                                           "    else:\n        import strace_recording\n",
                 "recording/etw_recording.py": "import json\n", "recording/strace_recording.py": "import re\n"}
    FILES = ("recording/action.yml", "recording/etw_consumer_build.py", "recording/etw-consumer/EtwConsumer.csproj",
             "recording/etw-consumer/Program.cs", "recording/etw-consumer/build/EtwConsumer.dll", "recording/etw-consumer/global.json",
             "recording/etw-consumer/packages.lock.json", "suite-selection/action.yml",
             "suite-selection/reuse.py", "suite-selection/revisions.py", "suite-selection/suite_selection.py", "suite-selection/unrecorded.py",
             "python-language-step/action.yml", "python-language-step/python_language_step.py", "repository-hygiene/action.yml",
             "repository-hygiene/dependabot_coverage.py", "repository-hygiene/hygiene.py", "repository-hygiene/install_tools.py",
             "repository-hygiene/link_check.py", "repository-hygiene/package-ecosystems.json", "repository-hygiene/pins.py",
             "repository-hygiene/promote_v1.py", "repository-hygiene/zizmor-policy.yml")
    PINS = {"node": {"version": "1.0.0"},
            "tools": {name: {"repository": f"invented/{name}", "version": "1.0.0", "checksums": None, "platforms": {
                "linux-x64": {"asset": f"{name}.tar.gz", "binary": name, "sha256": "a" * 64},
                "windows-x64": {"asset": f"{name}.zip", "binary": f"{name}.exe", "sha256": "b" * 64}}}
                for name in ("actionlint", "gitleaks", "shellcheck", "zizmor")},
            "python": {name: {"requirement": name, "version": "1.0.0", "build": [], "packages": {name: {"version": "1.0.0", "sha256": ["c" * 64]}}}
                       for name in ("mypy", "reuse", "ruff")}}
    PART_FILES = ("dotnet-build/dotnet_build.py", "dotnet-test/dotnet_test.py", "dotnet-test/msbuild.py", "dotnet-verify/dotnet_verify.py", "fs25-verify/verify.py", "node-test/node_test.py",
                  "powershell-test/action.yml", "python-tests/python_tests.py", "pipeline/plan.py", "pipeline/release.py", "hygiene-checks/action.yml")
    TIMEOUTS = {"plan": 5, "verdict": 5, "dotnet-test": 10, "node-test": 10}
    SETUPS = {"python-3.14": {"version": "3.14.0"}}

    def setUp(self) -> None:
        self.temporary = temporary_support.Directory()
        self.addCleanup(self.temporary.cleanup)
        self.shared_folder = Path(self.temporary.name) / "shared-ci"
        for relative in self.FILES:
            write(self.shared_folder, relative, relative + "\n")
        for relative in self.PROGRAM:
            shutil.copyfile(SHARED_FOLDER / relative, self.shared_folder / relative)
        for relative, text in self.RECORDING.items():
            write(self.shared_folder, relative, text)
        write(self.shared_folder, "repository-hygiene/pins.json", json.dumps(self.PINS))
        with isolated_imports((self.shared_folder / "suite-selection", self.shared_folder / "recording")) as load:
            self.digests = load(self.shared_folder / "recording" / "digests.py", "digests")

    def digest(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(self.shared_folder / "recording" / "digests.py"), *arguments],
                              capture_output=True, text=True)

    def run_digest_main(self, *arguments: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), mock.patch.object(sys, "stderr", stderr):
            code = self.digests.main(list(arguments))
        return code, stdout.getvalue(), stderr.getvalue()

    def taken(self) -> dict[str, str]:
        digests = self.digests.shared_digests()
        self.assertIsInstance(digests, dict)
        for name, value in digests.items():
            self.assertRegex(value, r"^[0-9a-f]{64}$", f"{name} must be a SHA-256 hex digest")
        return digests

    def test_the_digests_separate_platforms_tools_language_steps_and_exclude_selection_code(self) -> None:
        first = self.taken()
        self.assertEqual(first, self.taken(), "the same files give the same digests")
        completed = self.digest()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        (raw,) = re.findall(r"^shared CI digests (\{[^\r\n]+\})$", completed.stdout, re.MULTILINE)
        self.assertEqual(first, json.loads(raw))
        self.assertLessEqual({"platform:linux", "platform:windows", "pin:node", "tool:gitleaks", "language:python"}, set(first))

        # Each file of the recording step moves the digests of the platforms that use it to run or check an entry file. A
        # program that decides no result, the source of the ETW consumer and the selection code move no digest at all.
        both = {"platform:linux", "platform:windows"}
        for changed, moved in {
            "recording/action.yml": both, "recording/recording.py": both, "suite-selection/suite_list.py": both,
            "recording/strace_recording.py": {"platform:linux"}, "recording/etw_recording.py": {"platform:windows"},
            "recording/etw-consumer/build/EtwConsumer.dll": {"platform:windows"},
            "recording/etw-consumer/Program.cs": set(), "recording/etw-consumer/EtwConsumer.csproj": set(),
            "recording/etw-consumer/global.json": set(), "recording/etw-consumer/packages.lock.json": set(),
            "recording/etw_consumer_build.py": set(), "recording/digests.py": set(), "suite-selection/recording_modules.py": set(),
            "suite-selection/suite_selection.py": set(), "suite-selection/ci_definition.py": set(), "suite-selection/revisions.py": set(),
            "suite-selection/reuse.py": set(), "suite-selection/unrecorded.py": set(), "suite-selection/action.yml": set(),
        }.items():
            with self.subTest(changed=changed):
                path = self.shared_folder / changed
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                self.assert_moves_only(first, self.taken(), moved)
                path.write_bytes(original)

        # A change to the Python language step changes only language:python.
        for changed in ("python-language-step/python_language_step.py", "python-language-step/action.yml"):
            with self.subTest(language_step=changed):
                path = self.shared_folder / changed
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                after = self.taken()
                path.write_bytes(original)
                self.assertNotEqual(first["language:python"], after["language:python"])
                self.assertEqual({k: v for k, v in first.items() if k != "language:python"},
                                 {k: v for k, v in after.items() if k != "language:python"})

        # New file in recording/ enters both platform digests; __pycache__ is ignored.
        write(self.shared_folder, "recording/toolchain-rules.json", "{}\n")
        added = self.taken()
        self.assertNotEqual(first["platform:linux"], added["platform:linux"])
        self.assertNotEqual(first["platform:windows"], added["platform:windows"])
        write(self.shared_folder, "recording/__pycache__/recording.cpython-313.pyc", "cache\n")
        self.assertEqual(added, self.taken(), "a bytecode cache is not part of any digest")

    def test_a_tool_with_a_verified_download_is_identified_by_its_version_and_what_it_installs(self) -> None:
        first = self.taken()
        pins_path = self.shared_folder / "repository-hygiene" / "pins.json"
        linux = ("tools", "gitleaks", "platforms", "linux-x64")
        for place, value, moved in (
            (("node", "version"), "9.9.9", {"pin:node"}),
            (("tools", "gitleaks", "version"), "9.9.9", {"tool:gitleaks"}),
            ((*linux, "sha256"), "d" * 64, {"tool:gitleaks"}),
            ((*linux, "binary"), "other", {"tool:gitleaks"}),
            ((*linux, "asset"), "renamed.tar.gz", set()),
            (("tools", "gitleaks", "checksums"), "checksums.txt", set()),
            (("python", "ruff", "version"), "9.9.9", {"tool:ruff", "language:python"}),
            (("python", "reuse", "packages", "reuse", "sha256"), ["d" * 64], {"tool:reuse", "hygiene:reuse"}),
        ):
            with self.subTest(pin=".".join(place)):
                pins = json.loads(json.dumps(self.PINS))
                holder = pins
                for key in place[:-1]:
                    holder = holder[key]
                holder[place[-1]] = value
                pins_path.write_text(json.dumps(pins), encoding="utf-8")
                self.assert_moves_only(first, self.taken(), moved)
        pins_path.write_text(json.dumps(self.PINS), encoding="utf-8")
        for changed in ("install_tools.py", "pins.py"):
            with self.subTest(installer=changed):
                path = self.shared_folder / "repository-hygiene" / changed
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                after = self.taken()
                path.write_bytes(original)
                self.assertEqual({name: value for name, value in first.items() if name.startswith("tool:")},
                                 {name: value for name, value in after.items() if name.startswith("tool:")})

    SUITE_JOBS = ("name: Suite jobs\non:\n  workflow_call:\n    inputs:\n      suites:\n        type: string\njobs:\n"
                  "  linux:\n    runs-on: ubuntu-26.04\n    steps:\n      - uses: checkout-linux\n"
                  "      - if: matrix.shard.tools.python\n        uses: python-linux\n"
                  "      - if: matrix.shard.tools.dotnet\n        uses: dotnet-linux\n"
                  "      - if: contains(matrix.shard.pinned, 'gitleaks')\n        run: gitleaks-linux\n"
                  "      - if: matrix.shard.tools.node || inputs.full\n        run: either-linux\n"
                  "      - if: matrix.shard.tools.python || matrix.shard.tools.dotnet\n        run: pair-linux\n"
                  "      - run: entries-linux\n"
                  "      - if: ${{ !cancelled() && matrix.shard.shard == 1 && fromJSON(inputs.language-steps).python == 'run' }}\n        uses: language-linux\n"
                  "  windows:\n    runs-on: windows-2025\n    steps:\n      - uses: checkout-windows\n"
                  "      - if: matrix.shard.tools.python\n        uses: python-windows\n"
                  "      - if: contains(matrix.shard.pinned, 'gitleaks')\n        run: gitleaks-windows\n"
                  "      - run: entries-windows\n")

    def test_a_step_of_the_suite_jobs_moves_the_digest_of_what_its_condition_requires_or_of_its_platform(self) -> None:
        without = self.taken()
        workflow = self.shared_folder.parent / ".github" / "workflows" / "suite-jobs.yml"
        write(workflow.parent, workflow.name, self.SUITE_JOBS)
        first = self.taken()
        both = {"platform:linux", "platform:windows"}
        self.assert_moves_only(without, first, both | {"tool:python", "tool:dotnet", "tool:gitleaks", "language:python"})
        for old, moved in (
            ("python-linux", {"tool:python"}), ("python-windows", {"tool:python"}), ("dotnet-linux", {"tool:dotnet"}),
            ("gitleaks-linux", {"tool:gitleaks"}), ("gitleaks-windows", {"tool:gitleaks"}), ("language-linux", {"language:python"}),
            ("checkout-linux", {"platform:linux"}), ("entries-linux", {"platform:linux"}), ("either-linux", {"platform:linux"}),
            ("pair-linux", {"tool:python", "tool:dotnet"}),
            ("ubuntu-26.04", {"platform:linux"}), ("entries-windows", {"platform:windows"}), ("windows-2025", {"platform:windows"}),
            ("type: string", both),
        ):
            with self.subTest(changed=old):
                write(workflow.parent, workflow.name, self.SUITE_JOBS.replace(old, old + "-2"))
                self.assert_moves_only(first, self.taken(), moved)
        write(workflow.parent, workflow.name, self.SUITE_JOBS.replace("  windows:\n", "  # a comment\n\n  windows:\n"))
        write(workflow.parent, "other.yml", "name: Other\n")
        self.assertEqual(first, self.taken(), "neither a comment nor another workflow is part of a digest")

    def test_a_step_moves_its_platform_s_digest_when_it_can_run_without_the_tool_that_its_condition_names(self) -> None:
        workflow = self.shared_folder.parent / ".github" / "workflows" / "suite-jobs.yml"
        for condition in ("matrix.shard.tools.python || inputs.full", "!matrix.shard.tools.python", "!(inputs.full && matrix.shard.tools.python && inputs.full)",
                          "matrix.shard.tools.python == ''", "!contains(matrix.shard.pinned, 'gitleaks')", "fromJSON(inputs.language-steps).python == 'skip'"):
            with self.subTest(condition=condition):
                def job(run: str) -> str:
                    return f"jobs:\n  linux:\n    steps:\n      - if: ${{{{ {condition} }}}}\n        run: {run}\n"
                write(workflow.parent, workflow.name, job("one"))
                first = self.taken()
                write(workflow.parent, workflow.name, job("two"))
                self.assert_moves_only(first, self.taken(), {"platform:linux"})

    def test_registering_a_pipeline_part_moves_no_platform_digest(self) -> None:
        workflow = self.add_parts()
        first = self.taken()
        program = self.shared_folder / "recording" / "digests.py"
        text = program.read_text(encoding="utf-8")
        registered = text.replace('    "custom": (),\n', '    "custom": (),\n    "new-part": (SHARED_FOLDER / "new-part",),\n', 1)
        self.assertNotEqual(text, registered)
        program.write_text(registered, encoding="utf-8")
        write(self.shared_folder, "new-part/action.yml", "runs: {}\n")
        write(self.shared_folder, "pipeline/timeouts.json", json.dumps({**self.TIMEOUTS, "new-part": 5}))
        write(workflow.parent, workflow.name, self.PIPELINE + "  new-part:\n    needs: plan\n    steps:\n      - uses: $/actions/new-part\n")
        completed = self.digest()
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assert_moves_only(first, json.loads(completed.stdout.removeprefix("shared CI digests ")), {"part:new-part"})

    PIPELINE = ("name: Pipeline\non: workflow_call\njobs:\n  plan:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - name: Dependabot coverage of tracked package files\n        id: coverage\n        run: coverage\n"
                "      - name: Relative links in tracked Markdown\n        id: links\n        run: links\n"
                "      - name: Run the hygiene checks\n        id: hygiene-checks\n        uses: $/actions/hygiene-checks\n\n"
                "  custom:\n    needs: plan\n    steps:\n      - run: bash -- \"$SCRIPT\"\n\n"
                "  dotnet-build:\n    needs: plan\n    steps:\n      - uses: $/actions/dotnet-build\n\n"
                "  dotnet-test:\n    needs: plan\n    steps:\n      - uses: $/actions/dotnet-test\n\n"
                "  dotnet-verify:\n    needs: plan\n    steps:\n      - uses: $/actions/dotnet-verify\n\n"
                "  fs25-verify:\n    needs: plan\n    steps:\n      - uses: $/actions/fs25-verify\n\n"
                "  node-test:\n    needs: plan\n    steps:\n      - uses: $/actions/node-test\n\n"
                "  powershell-test:\n    needs: plan\n    steps:\n      - uses: $/actions/powershell-test\n\n"
                "  python-test:\n    needs: plan\n    steps:\n      - uses: $/actions/python-tests\n\n"
                "  python-verify:\n    needs: plan\n    steps:\n      - uses: $/actions/python-tests\n\n"
                "  repository-hygiene:\n    needs: plan\n    steps:\n      - run: hygiene\n")
    PARTS = ("part:custom", "part:dotnet-build", "part:dotnet-test", "part:dotnet-verify", "part:fs25-verify", "part:node-test", "part:powershell-test",
             "part:python-test", "part:python-verify")
    HYGIENE = ("hygiene:actionlint", "hygiene:markdown", "hygiene:packages", "hygiene:reuse", "hygiene:zizmor", "hygiene:zizmor-policy")

    def add_parts(self) -> Path:
        """Add the part folders and the pipeline workflow to the tree and return the workflow's path."""
        for relative in self.PART_FILES:
            write(self.shared_folder, relative, relative + "\n")
        write(self.shared_folder, "pipeline/timeouts.json", json.dumps(self.TIMEOUTS))
        write(self.shared_folder, "pipeline/schema/v1/setups.json", json.dumps(self.SETUPS))
        return write(self.shared_folder.parent, ".github/workflows/pipeline.yml", self.PIPELINE)

    def assert_moves_only(self, before: dict[str, str], after: dict[str, str], moved: set[str]) -> None:
        self.assertEqual(moved, {name for name in set(before) | set(after) if before.get(name) != after.get(name)})

    def test_part_digests_track_each_pipeline_part_s_shared_code_independently(self) -> None:
        workflow = self.add_parts()
        first = self.taken()
        for key in self.PARTS:
            self.assertIn(key, first)
        for part, filename in (("dotnet-build", "dotnet_build.py"), ("dotnet-test", "dotnet_test.py"), ("dotnet-verify", "dotnet_verify.py"), ("fs25-verify", "verify.py"), ("powershell-test", "action.yml")):
            with self.subTest(part=part):
                script = self.shared_folder / part / filename
                original = script.read_bytes()
                script.write_bytes(original + b"\n")
                self.assert_moves_only(first, self.taken(), {f"part:{part}"})
                script.write_bytes(original)
        # Changing the job of one part in pipeline.yml changes only that part's digest.
        write(workflow.parent, workflow.name, self.PIPELINE.replace("uses: $/actions/node-test", "uses: $/actions/node-test\n        with: {a: b}"))
        self.assert_moves_only(first, self.taken(), {"part:node-test"})
        # Changing another job, or the blank lines between jobs, changes no part digest.
        write(workflow.parent, workflow.name, self.PIPELINE.replace("runs-on: ubuntu-26.04\n", "runs-on: ubuntu-26.04\n    timeout-minutes: 5\n\n\n"))
        self.assert_moves_only(first, self.taken(), set())
        # Changing the lines before jobs: changes every part and pipeline-backed hygiene digest and no platform, tool or language digest.
        write(workflow.parent, workflow.name, self.PIPELINE.replace("name: Pipeline\n", "name: Pipeline v2\n"))
        self.assert_moves_only(first, self.taken(), {*self.PARTS, *(k for k in self.HYGIENE if k != "hygiene:zizmor-policy")})
        write(workflow.parent, workflow.name, self.PIPELINE)

    def test_hygiene_digests_track_each_hygiene_check_s_scripts_pins_and_pipeline_steps(self) -> None:
        workflow = self.add_parts()
        first = self.taken()
        for key in self.HYGIENE:
            self.assertIn(key, first)
        # A check-specific script moves only its own digest; dependabot_coverage.py also reads the settings of both checks.
        for relative, expected in (
            ("repository-hygiene/dependabot_coverage.py", {"hygiene:packages", "hygiene:markdown"}),
            ("repository-hygiene/package-ecosystems.json", {"hygiene:packages"}),
            ("repository-hygiene/link_check.py", {"hygiene:markdown"}),
            ("repository-hygiene/zizmor-policy.yml", {"hygiene:zizmor-policy"}),
            ("repository-hygiene/hygiene.py", {"hygiene:actionlint", "hygiene:zizmor", "hygiene:packages", "hygiene:markdown", "hygiene:reuse"}),
            ("repository-hygiene/promote_v1.py", set()),
            ("hygiene-checks/action.yml", {"hygiene:actionlint", "hygiene:zizmor", "hygiene:reuse"}),
        ):
            with self.subTest(file=relative):
                path = self.shared_folder / relative
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                self.assert_moves_only(first, self.taken(), expected)
                path.write_bytes(original)
        # Tool pins move only the checks that use them (including ShellCheck for actionlint).
        pins_path = self.shared_folder / "repository-hygiene" / "pins.json"
        original_pins = pins_path.read_bytes()
        for section, tool, expected in (
            ("tools", "actionlint", {"tool:actionlint", "hygiene:actionlint"}),
            ("tools", "shellcheck", {"tool:shellcheck", "hygiene:actionlint"}),
            ("tools", "zizmor", {"tool:zizmor", "hygiene:zizmor"}),
            ("python", "reuse", {"tool:reuse", "hygiene:reuse"}),
        ):
            with self.subTest(pin=f"{section}/{tool}"):
                pins = json.loads(original_pins.decode("utf-8"))
                pins[section][tool]["version"] = "9.9.9"
                pins_path.write_bytes(json.dumps(pins).encode("utf-8"))
                self.assert_moves_only(first, self.taken(), expected)
                pins_path.write_bytes(original_pins)
        # Pipeline workflow job / light-check step changes move only the checks they run.
        write(workflow.parent, workflow.name, self.PIPELINE.replace("run: hygiene\n", "run: hygiene --strict\n"))
        self.assert_moves_only(first, self.taken(), {"hygiene:actionlint", "hygiene:zizmor", "hygiene:reuse"})
        write(workflow.parent, workflow.name, self.PIPELINE.replace("uses: $/actions/hygiene-checks\n", "uses: $/actions/hygiene-checks\n        with: {a: b}\n"))
        self.assert_moves_only(first, self.taken(), {"hygiene:actionlint", "hygiene:zizmor", "hygiene:reuse"})
        write(workflow.parent, workflow.name, self.PIPELINE.replace("run: coverage\n", "run: coverage --all\n"))
        self.assert_moves_only(first, self.taken(), {"hygiene:packages"})
        write(workflow.parent, workflow.name, self.PIPELINE.replace("run: links\n", "run: links --all\n"))
        self.assert_moves_only(first, self.taken(), {"hygiene:markdown"})
        write(workflow.parent, workflow.name, self.PIPELINE)

    def test_a_part_job_that_the_pipeline_workflow_does_not_hold_as_expected_fails_the_digest(self) -> None:
        workflow = self.add_parts()
        for name, text in (("missing", self.PIPELINE.replace("  node-test:\n", "  node-tests:\n")),
                           ("indented", self.PIPELINE.replace("  node-test:\n", "    node-test:\n"))):
            with self.subTest(case=name):
                write(workflow.parent, workflow.name, text)
                code, stdout, stderr = self.run_digest_main()
                self.assertNotEqual(0, code)
                self.assertIn("the job of the part node-test cannot be found in ../.github/workflows/pipeline.yml", stdout + stderr)

    def test_a_part_digest_fails_loudly_when_its_part_folder_or_pipeline_workflow_is_missing(self) -> None:
        workflow = self.add_parts()
        # Missing part folder while pipeline.yml is present fails loudly.
        temporary_support.remove_tree(self.shared_folder / "dotnet-test")
        code, stdout, stderr = self.run_digest_main()
        self.assertNotEqual(0, code)
        self.assertIn("dotnet-test", stdout + stderr)
        self.add_parts()
        # Missing pipeline.yml while part folders are present fails loudly.
        workflow.unlink()
        code, stdout, stderr = self.run_digest_main()
        self.assertNotEqual(0, code)
        self.assertIn("pipeline.yml", stdout + stderr)
        write(workflow.parent, workflow.name, self.PIPELINE)
        # Missing or unreadable timeouts.json while part digests are taken fails loudly.
        timeouts_path = self.shared_folder / "pipeline" / "timeouts.json"
        original_timeouts = timeouts_path.read_bytes()
        for label, action in (
            ("missing", lambda: timeouts_path.unlink()),
            ("invalid json", lambda: timeouts_path.write_text("{bad", encoding="utf-8")),
            ("wrong type", lambda: timeouts_path.write_text('{"dotnet-test": "15"}\n', encoding="utf-8")),
        ):
            with self.subTest(timeouts=label):
                action()
                code, stdout, stderr = self.run_digest_main()
                self.assertNotEqual(0, code)
                self.assertIn("timeouts.json", stdout + stderr)
                timeouts_path.write_bytes(original_timeouts)

    def test_part_digests_include_time_limits_and_custom_setups(self) -> None:
        self.add_parts()
        first = self.taken()
        # Changing setups.json moves part:custom and the hygiene checks whose settings the schema decides on.
        setups_path = self.shared_folder / "pipeline" / "schema" / "v1" / "setups.json"
        original_setups = setups_path.read_bytes()
        setups_doc = json.loads(original_setups.decode("utf-8"))
        setups_doc["python-3.14"]["version"] = "3.14.1"
        setups_path.write_bytes(json.dumps(setups_doc).encode("utf-8"))
        self.assert_moves_only(first, self.taken(), {"part:custom", "hygiene:markdown", "hygiene:packages"})
        setups_path.write_bytes(original_setups)
        # Changing one part's timeout in timeouts.json moves only that part's digest.
        timeouts_path = self.shared_folder / "pipeline" / "timeouts.json"
        original_timeouts = timeouts_path.read_bytes()
        timeouts_doc = json.loads(original_timeouts.decode("utf-8"))
        timeouts_doc["dotnet-test"] = 8
        timeouts_path.write_bytes(json.dumps(timeouts_doc).encode("utf-8"))
        self.assert_moves_only(first, self.taken(), {"part:dotnet-test"})
        # Changing plan or verdict timeout moves no part digest.
        timeouts_doc = json.loads(original_timeouts.decode("utf-8"))
        timeouts_doc["plan"] = 4
        timeouts_doc["verdict"] = 4
        timeouts_path.write_bytes(json.dumps(timeouts_doc).encode("utf-8"))
        self.assert_moves_only(first, self.taken(), set())
        timeouts_path.write_bytes(original_timeouts)

    def test_part_digests_leave_out_what_no_part_job_runs(self) -> None:
        self.add_parts()
        first = self.taken()
        for relative in ("pipeline/consumer-kit/README.md", "pipeline/schema/README.md", "pipeline/release.py",
                         "dotnet-test/consumer-kit/README.md",
                         "python-language-step/consumer-kit/README.md", "python-language-step/consumer-kit/python-language-step.yml"):
            with self.subTest(file=relative):
                path = self.shared_folder / relative
                original = path.read_bytes() if path.is_file() else None
                write(self.shared_folder, relative, "changed\n")
                self.assert_moves_only(first, self.taken(), set())
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)

    def test_the_digest_is_the_same_whichever_order_a_platform_sorts_the_shared_files_in(self) -> None:
        # Windows orders paths case-insensitively and Linux by code point, so the same revision lists its shared
        # files in two orders: Zones.json comes after action.yml on Windows, before it on Linux.
        write(self.shared_folder, "recording/Zones.json", "{}\n")
        entries = self.digests.platform_entries()["platform:windows"]
        orders = []
        digests = []
        for flavour in (PurePosixPath, PureWindowsPath):
            order = sorted(entries, key=flavour)
            orders.append(" ".join(order))
            digests.append(self.digests.entries_digest({name: entries[name] for name in order}))
        linux_order, windows_order = orders
        linux_digest, windows_digest = digests
        self.assertNotEqual(linux_order, windows_order, "the shared files sort differently on the two platforms")
        self.assertEqual(linux_digest, windows_digest)
        self.assertEqual(self.taken()["platform:windows"], linux_digest)

    def test_expect_fails_on_a_digest_that_differs_from_the_one_select_took(self) -> None:
        digests = self.taken()
        expected = json.dumps(digests, sort_keys=True, separators=(",", ":"))
        output = Path(self.temporary.name) / "output.txt"
        self.assertEqual(self.digest("--expect", expected, "--github-output", str(output)).returncode, 0)
        self.assertEqual(f"shared-digests={expected}\n", output.read_text(encoding="utf-8"))
        moved_map = dict(digests, **{"platform:linux": "0" * 64})
        moved = self.digest("--expect", json.dumps(moved_map, sort_keys=True, separators=(",", ":")))
        self.assertEqual(moved.returncode, 1)
        self.assertIn("platform:linux", moved.stderr)
        self.assertIn("v1 moved during the run", moved.stderr)
        bad = self.digest("--expect", "not-json")
        self.assertEqual(bad.returncode, 1)


class DispatchCommitTests(FixtureRepository):
    """A dependabot-merged run stands in for a push on the default branch only with a payload commit on that branch."""

    def setUp(self) -> None:
        super().setUp()
        self.earlier = self.commit("earlier", {"src/feature.py": "feature v2\n"})
        self.tip = self.commit("tip", {"src/other.py": "other v2\n"})
        git(self.root, "checkout", "-q", "-b", "side", self.earlier)
        self.side = self.commit("side", {"src/moved.py": "moved v2\n"})
        git(self.root, "checkout", "-q", "main")
        git(self.root, "update-ref", "refs/remotes/origin/main", self.tip)

    def check(self, payload: str) -> tuple[int, str, str]:
        printed, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(printed), mock.patch.object(sys, "stderr", errors):
            code = suite_selection.main(["check-dispatch", "--root", str(self.root), "--sha", payload, "--branch", "main"])
        return code, printed.getvalue(), errors.getvalue()

    def test_a_payload_commit_on_the_default_branch_passes_at_its_tip_and_before_it(self) -> None:
        for commit in (self.tip, self.earlier, self.base):
            with self.subTest(commit=commit):
                code, printed, errors = self.check(commit)
                self.assertEqual((code, errors), (0, ""))
                self.assertEqual(f"client_payload.sha {commit} is on `origin/main`, the default branch.\n", printed)

    def test_a_payload_commit_off_the_default_branch_fails_with_the_commit_and_the_reason(self) -> None:
        code, printed, errors = self.check(self.side)
        self.assertEqual((code, printed), (1, ""))
        self.assertEqual(f"client_payload.sha {self.side} is not on the default branch: `origin/main` does not reach it.\n", errors)

    def test_a_malformed_payload_fails_with_the_value(self) -> None:
        for payload in (self.tip[:7], self.tip.upper(), self.tip + "0", "main", "HEAD", f"{self.tip}^", ""):
            with self.subTest(payload=payload):
                code, printed, errors = self.check(payload)
                self.assertEqual((code, printed), (1, ""))
                self.assertEqual(f"client_payload.sha '{payload}' is malformed: it is not a full 40-character commit ID in lowercase hexadecimal.\n", errors)

    def test_a_payload_absent_from_the_checkout_fails_with_the_value(self) -> None:
        tree = git(self.root, "rev-parse", f"{self.tip}^{{tree}}")
        for payload in ("0123456789abcdef0123456789abcdef01234567", tree):
            with self.subTest(payload=payload):
                code, printed, errors = self.check(payload)
                self.assertEqual((code, printed), (1, ""))
                self.assertEqual(f"client_payload.sha {payload} is absent from this job's checkout: it names no commit there.\n", errors)

    def test_a_default_branch_that_the_job_did_not_fetch_fails(self) -> None:
        git(self.root, "update-ref", "-d", "refs/remotes/origin/main")
        code, printed, errors = self.check(self.tip)
        self.assertEqual((code, printed), (1, ""))
        self.assertEqual(f"client_payload.sha {self.tip} cannot be checked: `origin/main`, the default branch, is not in this job's checkout.\n", errors)


if __name__ == "__main__":
    unittest.main()
