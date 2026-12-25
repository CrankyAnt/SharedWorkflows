"""The closing job of the full recording run as Actions runs its steps, with this repository's recording and selection
scripts, on a fixture repository whose default branch moved from the recorded commit during the run."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from tests import temporary_support
from tests.ci_policy_support import REPOSITORY_ROOT, read_workflow

FULL_RECORDING = REPOSITORY_ROOT / ".github" / "workflows" / "automation.yml"
CLOSE = "full-recording-close"
STORE_STEP = "Add the passes of the recording to the default-branch record"
APPLY_STEP = "Join the results, apply the removals and write the duration estimates"
RECORDING_PART = REPOSITORY_ROOT / "actions" / "recording"
SELECTION_PART = REPOSITORY_ROOT / "actions" / "suite-selection"
REVIEW_BRANCH = "chore/update-recorded-lists"
GIT_IDENTITY = ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false"]
# The suite list of the recorded commit A: tests/one.py and tests/two.py in a suite selected per entry file, tests/w.py in
# a suite selected as a whole. Each stores one read that the recording no longer sees.
SUITES = {"always": [], "suites": [
    {"name": "per-entry", "entries": ["tests/one.py", "tests/two.py"], "command": ["python3"], "entry_selection": True,
     "paths": ["data/one.txt", "data/two.txt", "tests/one.py", "tests/two.py"],
     "entry_paths": {"tests/one.py": ["data/one.txt", "tests/one.py"], "tests/two.py": ["data/two.txt", "tests/two.py"]}},
    {"name": "whole", "entries": ["tests/w.py"], "command": ["python3"], "paths": ["data/w.txt", "tests/w.py"]}]}
FILES = {"tests/one.py": "", "tests/two.py": "", "tests/w.py": "", "data/one.txt": "1\n", "data/two.txt": "2\n", "data/w.txt": "w\n",
         "data/new.txt": "new\n",
         # The validation caller whose CI definition the selection reads; it runs no step that names a path.
         ".github/workflows/validate.yml": "name: Validate\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python3 -m unittest\n"}


DIGESTS = {"platform:linux": "b" * 64}


def clean(suite: str, entry: str, paths: list[str]) -> dict:
    return {"suite": suite, "entry": entry, "job": "linux-shard-1", "exit_code": 0, "skipped": 0, "seconds": 1.0, "additions": False,
            "reads": {"paths": paths, "existence_reads": [], "directory_memberships": []}}


# The recording of A: every entry file ran clean and read only itself, tests/one.py also data/one.txt.
RESULTS = {"kind": "full-recording", "suite_list": "tests/suites.json", "entries": [
    clean("per-entry", "tests/one.py", ["data/one.txt", "tests/one.py"]), clean("per-entry", "tests/two.py", ["tests/two.py"]),
    clean("whole", "tests/w.py", ["tests/w.py"])]}


@unittest.skipUnless(sys.platform != "win32" and shutil.which("bash") and shutil.which("git"), "the close steps run in Bash off Windows")
class ClosingRunTests(unittest.TestCase):
    """The steps of close, run as Actions runs them, on a repository whose default branch moved from the recorded commit A
    to B during the run: B changes data/one.txt, which tests/one.py reads, and adds data/new.txt to its stored list."""

    @temporary_support.measured("full-recording-close")
    def setUp(self) -> None:
        _, workflow = read_workflow(FULL_RECORDING)
        self.steps = workflow["jobs"][CLOSE]["steps"]
        self.job_env = workflow["jobs"][CLOSE]["env"]
        self.base = temporary_support.make_directory(self.addCleanup, prefix="full-recording-close-")
        self.origin = self.base / "origin.git"
        self.git(self.base, "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.base / "seed"
        self.git(self.base, "init", "-q", "-b", "main", str(seed))
        self.git(seed, "remote", "add", "origin", str(self.origin))
        for relative, text in {**FILES, "tests/suites.json": json.dumps(SUITES, indent=2) + "\n"}.items():
            (seed / relative).parent.mkdir(parents=True, exist_ok=True)
            (seed / relative).write_text(text, encoding="utf-8")
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "-q", "-m", "A")
        self.a = self.git(seed, "rev-parse", "HEAD")
        moved = json.loads(json.dumps(SUITES))
        moved["suites"][0]["entry_paths"]["tests/one.py"].insert(0, "data/new.txt")
        moved["suites"][0]["paths"].insert(0, "data/new.txt")
        (seed / "tests/suites.json").write_text(json.dumps(moved, indent=2) + "\n", encoding="utf-8")
        (seed / "data/one.txt").write_text("changed\n", encoding="utf-8")
        self.git(seed, "commit", "-q", "-am", "B")
        self.b = self.git(seed, "rev-parse", "HEAD")
        self.git(seed, "push", "-q", "origin", "main")
        self.runner_temp = self.base / "temp"
        self.downloaded({"full-recording-linux-shard-1": RESULTS})
        self.summary = self.base / "summary.md"

    def downloaded(self, documents: dict[str, dict]) -> None:
        """The results as `actions/download-artifact` places them by `pattern`: in a folder named after each artifact when
        the pattern matches several, and the one artifact's file directly in the download folder."""
        folder = self.runner_temp / "full-recording"
        temporary_support.remove_tree(folder)
        folder.mkdir(parents=True)
        for artifact, document in documents.items():
            target = (folder if len(documents) == 1 else folder / artifact) / "full-recording.json"
            target.parent.mkdir(exist_ok=True)
            target.write_text(json.dumps(document), encoding="utf-8")

    def git(self, cwd: Path, *arguments: str) -> str:
        return subprocess.run(["git", *GIT_IDENTITY, *arguments], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()

    def checkout(self, ref: str) -> Path:
        """The checkout of close: the default branch's tip for ``main``, the recorded commit for a commit."""
        work = self.base / "work"
        self.git(self.base, "clone", "-q", str(self.origin), str(work))
        if ref != "main":
            self.git(work, "checkout", "-q", "--detach", ref)
        self.git(work, "config", "user.name", "Fixture")
        self.git(work, "config", "user.email", "fixture@example.invalid")
        return work

    def start_step(self, name: str, work: Path, selection: Path = SELECTION_PART, *,
                   shards: str = '[{"shard": 1, "entries": [{"suite": "per-entry", "entry": "tests/one.py"}]}]',
                   windows: str = "") -> subprocess.CompletedProcess[str]:
        item = named(self.steps, name)
        values = {"steps.recording.outputs.path": str(RECORDING_PART), "steps.selection.outputs.path": str(selection),
                  "github.sha": self.a, "runner.temp": str(self.runner_temp), "steps.app-token.outputs.token": "app-token",
                  "needs.full-recording.outputs.suites": "tests/suites.json", "needs.full-recording.outputs.validation-workflow": ".github/workflows/validate.yml",
                  "needs.full-recording.outputs.shared-digests": json.dumps(DIGESTS),
                  "needs.full-recording.outputs.shards": shards, "needs.full-recording.outputs.windows": windows}
        environment = {**os.environ, "GITHUB_SERVER_URL": "https://github.example", "GITHUB_REPOSITORY": "owner/repository",
                       "GITHUB_RUN_ID": "9", "GITHUB_STEP_SUMMARY": str(self.summary), "GITHUB_OUTPUT": str(self.base / "output"),
                       "RUNNER_TEMP": str(self.runner_temp),
                       **{key: re.sub(r"\$\{\{\s*([\w.-]+)\s*\}\}", lambda found: values[found[1]], str(value))
                          for key, value in {**self.job_env, **item.get("env", {})}.items()}}
        return subprocess.run(["bash", "-e", "-o", "pipefail", "-c", item["run"]], cwd=work, env=environment, capture_output=True, text=True)

    def run_step(self, name: str, work: Path, selection: Path = SELECTION_PART, **kwargs: str) -> subprocess.CompletedProcess[str]:
        ran = self.start_step(name, work, selection, **kwargs)
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        return ran

    def stored(self, work: Path) -> dict:
        suites = json.loads((work / "tests/suites.json").read_text(encoding="utf-8"))
        return {"per-entry": suites["suites"][0]["entry_paths"], "whole": suites["suites"][1]["paths"]}

    def report(self) -> str:
        return (self.runner_temp / "full-recording-report.md").read_text(encoding="utf-8")

    def test_close_commits_onto_the_moved_tip_and_keeps_the_reads_of_the_entry_files_the_change_selects(self) -> None:
        work = self.checkout("main")
        self.run_step(APPLY_STEP, work)
        stored = self.stored(work)
        # tests/one.py is selected by the change A..B: it keeps data/new.txt, which B added, beside its recorded reads.
        self.assertEqual(["data/new.txt", "data/one.txt", "tests/one.py"], stored["per-entry"]["tests/one.py"])
        # tests/two.py and tests/w.py are not selected and ran clean: their recorded reads replace the stored ones.
        self.assertEqual(["tests/two.py"], stored["per-entry"]["tests/two.py"])
        self.assertEqual(["tests/w.py"], stored["whole"])
        report = self.report()
        self.assertIn(f"The default branch moved from {self.a} to {self.b} during the run; the lists apply to {self.b}.", report)
        self.assertIn("- per-entry: kept the list of tests/one.py: the change since the recorded commit selects it", report)
        self.assertNotIn("tests/two.py", report)
        for name in ("Commit the recorded lists", "Push the review branch"):
            self.run_step(name, work)
        pushed = self.git(work, "ls-remote", "--heads", "origin", f"refs/heads/{REVIEW_BRANCH}").split()[0]
        self.git(work, "fetch", "-q", "origin", REVIEW_BRANCH)
        self.assertEqual(self.b, self.git(work, "rev-parse", f"{pushed}^"), "the review commit's parent is the moved tip B")
        self.assertEqual(["tests/suites.json"], self.git(work, "diff", "--name-only", self.b, pushed).splitlines())

    def test_the_stored_passes_are_those_that_the_selection_takes_over_on_the_recorded_tree(self) -> None:
        record = self.runner_temp / "default-branch-record" / "record.json"
        record.parent.mkdir()
        landing = {"version": 3, "run_id": 5, "commit": self.b, "tree": self.b, "digests": {"platform:linux": "a" * 64}, "passed": {"c" * 64: 5},
                   "passed_on_tree": {}, "ignore_rules": []}
        record.write_text(json.dumps(landing), encoding="utf-8")
        work = self.checkout("main")
        self.run_step(STORE_STEP, work)
        self.assertEqual(("stored=true\n", ""), ((self.base / "output").read_text(encoding="utf-8"), self.git(work, "status", "--porcelain")))
        stored = json.loads(record.read_text(encoding="utf-8"))
        self.assertEqual(landing | {"passed": None, "ignore_rules": None}, stored | {"passed": None, "ignore_rules": None})
        recorded = {key: run for key, run in stored["passed"].items() if key not in landing["passed"]}
        self.assertEqual([9, 9, 9], list(recorded.values()))
        shared, outputs = self.base / "shared.json", self.base / "select"
        shared.write_text(json.dumps({"digests": DIGESTS, "previous": None, "reason": "fixture", "run": None}), encoding="utf-8")
        self.assertEqual(recorded, self.taken_over(self.a, shared, record, outputs))
        self.assertEqual(2, len(self.taken_over(self.b, shared, record, outputs)), "the tip changed what one of the three entry files reads")

    def taken_over(self, commit: str, shared: Path, record: Path, outputs: Path) -> dict[str, int]:
        """The passes that a selection of every unit at ``commit`` takes over from the default-branch record."""
        tree = self.base / f"tree-{commit}"
        if not tree.exists():
            self.git(self.base, "clone", "-q", str(self.origin), str(tree))
            self.git(tree, "checkout", "-q", "--detach", commit)
        outputs.unlink(missing_ok=True)
        subprocess.run([sys.executable, str(SELECTION_PART / "suite_selection.py"), "select", "--root", ".", "--suites", "tests/suites.json",
                        "--base", commit, "--head", commit, "--workflow", ".github/workflows/validate.yml", "--shared-lookup", str(shared),
                        "--default-record", str(record), "--json-output", str(outputs)], cwd=tree, capture_output=True, text=True, check=True)
        lines = dict(line.split("=", 1) for line in outputs.read_text(encoding="utf-8").splitlines())
        return json.loads(lines["reused"])

    def test_a_failed_selection_removes_no_stored_read_of_the_moved_tip(self) -> None:
        work = self.checkout("main")
        before = self.stored(work)
        self.run_step(APPLY_STEP, work, selection=self.base / "missing")
        after = self.stored(work)
        for entry, reads in before["per-entry"].items():
            self.assertEqual([], [read for read in reads if read not in after["per-entry"][entry]], entry)
        self.assertEqual([], [read for read in before["whole"] if read not in after["whole"]])
        self.assertIn("The change could not be selected, so every entry file keeps its stored reads.", self.report())
        self.assertIn("- whole: kept the list of tests/w.py: the change since the recorded commit could not be selected", self.report())

    def test_without_a_move_close_writes_the_suite_list_and_report_of_apply_alone(self) -> None:
        # The recorded commit is the checkout, on the default branch when it did not move and on any other branch: the
        # step writes what apply wrote before the change, the header and the report lines of apply without options.
        work = self.checkout(self.a)
        self.run_step(APPLY_STEP, work)
        written, report = (work / "tests/suites.json").read_text(encoding="utf-8"), self.report()
        reference = self.base / "reference"
        self.git(self.base, "clone", "-q", str(self.origin), str(reference))
        self.git(reference, "checkout", "-q", "--detach", self.a)
        applied = subprocess.run([sys.executable, str(RECORDING_PART / "recording.py"), "apply", "--suites", "tests/suites.json",
                                  str(self.runner_temp / "full-recording" / "full-recording.json")],
                                 cwd=reference, capture_output=True, text=True, check=True)
        self.assertEqual((reference / "tests/suites.json").read_text(encoding="utf-8"), written)
        self.assertEqual("The full recording of run https://github.example/owner/repository/actions/runs/9.\n\n"
                         + "".join(f"- {line}\n" for line in applied.stdout.splitlines()), report)
        self.assertEqual(self.a, self.git(work, "rev-parse", "HEAD"))

    def test_the_results_of_several_artifacts_are_each_applied(self) -> None:
        # Two results, each in the folder of its artifact: the shard's holds the suite per-entry, the other's whole.
        shard2_entry = {**RESULTS["entries"][2], "job": "linux-shard-2"}
        self.downloaded({"full-recording-linux-shard-1": {**RESULTS, "entries": RESULTS["entries"][:2]},
                         "full-recording-linux-shard-2": {**RESULTS, "entries": [shard2_entry]}})
        work = self.checkout(self.a)
        shards = json.dumps([{"shard": 1, "entries": [{"suite": "per-entry", "entry": "tests/one.py"}]},
                             {"shard": 2, "entries": [{"suite": "whole", "entry": "tests/w.py"}]}])
        self.run_step(APPLY_STEP, work, shards=shards)
        self.assertEqual({"per-entry": {"tests/one.py": ["data/one.txt", "tests/one.py"], "tests/two.py": ["tests/two.py"]},
                          "whole": ["tests/w.py"]}, self.stored(work))

    def test_a_missing_shard_fails_close_visibly_and_changes_nothing(self) -> None:
        work = self.checkout(self.a)
        shards = json.dumps([{"shard": 1, "entries": [{"suite": "per-entry", "entry": "tests/one.py"}]},
                             {"shard": 2, "entries": [{"suite": "whole", "entry": "tests/w.py"}]}])
        ran = self.start_step(APPLY_STEP, work, shards=shards)
        self.assertNotEqual(0, ran.returncode)
        self.assertIn("::error::", ran.stdout)
        self.assertIn("linux-shard-2", ran.stdout + ran.stderr)
        self.assertIn("linux-shard-2", self.summary.read_text(encoding="utf-8"))
        self.assertEqual("", self.git(work, "status", "--porcelain"))

    def test_a_download_folder_without_a_result_fails_visibly_and_changes_nothing(self) -> None:
        self.downloaded({})
        work = self.checkout(self.a)
        ran = self.start_step(APPLY_STEP, work)
        self.assertNotEqual(0, ran.returncode)
        self.assertIn("::error::", ran.stdout)
        self.assertIn("no result files", ran.stdout)
        self.assertIn("no result files", self.summary.read_text(encoding="utf-8"))
        self.assertEqual("", self.git(work, "status", "--porcelain"))


def named(steps: list[dict], name: str) -> dict:
    return next(step for step in steps if step.get("name") == name)


if __name__ == "__main__":
    unittest.main()
