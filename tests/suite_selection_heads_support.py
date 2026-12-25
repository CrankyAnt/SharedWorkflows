"""The fixtures of the tests in which a later head of a pull request reuses passed results, with and without recorded additions."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

from tests import temporary_support
from tests.suite_selection_fixtures import git
from tests.suite_selection_reuse_support import SHARED_FOLDER, SUITES, FixtureRepository, suite_selection


class HeadsFixture(FixtureRepository):
    """Heads of one pull request whose runs go through select and store, with the record that they leave."""

    LABELS = ("--runner-label", "linux=ubuntu-26.04", "--runner-label", "windows=windows-2025", "--setup-version", "python=3.13")
    ALL = [("pr-only", "tests/test_pr.py"), ("both", "tests/test_both.py"), ("per-entry", "tests/test_one.py"), ("windows", "tests/test_win.py")]

    def setUp(self) -> None:
        super().setUp()
        self.record = self.root.parent / "record.json"

    def head(self, files: dict[str, str]) -> str:
        return self.commit("head", files)

    def select_head(self, head: str, *extra: str, labels: tuple[str, ...] = LABELS) -> dict[str, str]:
        git(self.root, "checkout", "-q", head)
        outputs, _, _ = self.select("--base", self.base, "--head", head, "--compare", "merge-base", "--results", str(self.record), *labels, *extra)
        return outputs

    def store(self, outputs: dict[str, str], passed: list[tuple[str, str]] | dict[str, list[dict]], run: int, result: str = "success",
              job: str = "select", additions: Path | None = None) -> bool:
        """Store a run: ``passed`` is a list of passed entry files of one job, or the passed list each job uploaded by
        artifact name; ``additions`` the folder with the run's downloaded ``recording-additions-*`` artifacts."""
        needs = self.root.parent / "needs.json"
        needs.write_text(json.dumps({job: {"result": result, "outputs": outputs}, "linux": {"result": "success", "outputs": {}}}), encoding="utf-8")
        directory = self.root.parent / f"passed-{run}"
        if directory.exists():
            temporary_support.remove_tree(directory)
        lists = passed if isinstance(passed, dict) else {"suite-results-shard-1": [{"suite": suite, "entry": entry} for suite, entry in passed]}
        for name, items in lists.items():
            (directory / name).mkdir(parents=True)
            (directory / name / "passed.json").write_text(json.dumps(items), encoding="utf-8")
        github_output = self.root.parent / "store-output.txt"
        github_output.unlink(missing_ok=True)
        with redirect_stdout(io.StringIO()):
            code = suite_selection.main(["store", "--needs", str(needs), "--passed", str(directory), "--run-id", str(run),
                                         "--commit", git(self.root, "rev-parse", "HEAD"), "--tree", git(self.root, "rev-parse", "HEAD^{tree}"),
                                         *(["--selection-job", job] if job != "select" else []),
                                         *(["--additions", str(additions), "--root", str(self.root)] if additions is not None else []),
                                         "--output", str(self.record), "--github-output", str(github_output)])
        self.assertEqual(code, 0)
        return github_output.read_text(encoding="utf-8") == "stored=true\n"

    @staticmethod
    def runs(outputs: dict[str, str]) -> list[str]:
        return sorted(name for name, result in json.loads(outputs["suites"]).items() if result == "run")

    @staticmethod
    def running(outputs: dict[str, str]) -> list[list[str]]:
        return sorted(sorted(unit["entries"]) for unit in json.loads(outputs["units"]).values())


class AdditionsFixture(HeadsFixture):
    """Runs whose recording check reported additions, and the commit that applies them."""

    RECORDING = str(SHARED_FOLDER / "recording" / "recording.py")
    NO_READS = {"paths": [], "existence_reads": [], "directory_memberships": [], "lookup_directories": [], "module_lookups": {}}

    def job_with_additions(self, run: int, job: str, passed: list[tuple[str, str]], changes: list[dict]) -> tuple[list[dict], Path]:
        """One job of a run whose check reported ``changes``, in the shape check writes them: its additions artifact under
        the run's additions folder, and its passed list as ``keep`` leaves it."""
        artifact = self.root.parent / f"additions-{run}" / f"recording-additions-{job}"
        artifact.mkdir(parents=True, exist_ok=True)
        document = artifact / "additions.json"
        document.write_text(json.dumps({"kind": "additions", "suite_list": "suites.json", "suites": changes}), encoding="utf-8")
        listed = self.root.parent / f"passed-{run}-{job}.json"
        listed.write_text(json.dumps([{"suite": suite, "entry": entry} for suite, entry in passed]), encoding="utf-8")
        completed = subprocess.run([sys.executable, self.RECORDING, "keep", "--additions", str(document), str(listed)], capture_output=True, text=True)
        self.assertEqual(0, completed.returncode, completed.stderr)
        return json.loads(listed.read_text(encoding="utf-8")), artifact.parent

    def app_commit(self, *documents: Path) -> str:
        """The App's additions commit: the additions applied to the suite list, and no other file."""
        before = git(self.root, "rev-parse", "HEAD")
        completed = subprocess.run([sys.executable, self.RECORDING, "apply", "--root", str(self.root), "--suites", str(self.root / "suites.json"),
                                    *map(str, documents)], capture_output=True, text=True)
        self.assertEqual(0, completed.returncode, completed.stderr)
        app = self.commit("chore: apply the recorded additions")
        self.assertEqual("suites.json", git(self.root, "diff", "--name-only", before, app))
        return app

    def make_both_read_the_suite_list(self) -> None:
        """Make `both` read the suite list, as the entry files of this repository that read tests/suites.json do."""
        suites = json.loads(json.dumps(SUITES))
        suites["suites"][1]["paths"].append("suites.json")
        git(self.root, "checkout", "-q", self.base)
        self.base = self.commit("a suite that reads the suite list", {"suites.json": json.dumps(suites, indent=2) + "\n"})

    def first_run_with_additions(self, run: int) -> tuple[str, Path]:
        """A first head whose run passes every unit, with additions for the entry file `tests/test_one.py` of the suite
        selected per entry file and for the pooled suite `pr-only`; it returns the head and the additions folder."""
        first = self.head({"src/feature.py": "feature v2\n"})
        outputs = self.select_head(first)
        reads = self.NO_READS | {"paths": ["README.md"]}
        kept, additions = self.job_with_additions(run, "shard-1", self.ALL, [
            {"suite": "per-entry", "create": False, "recorded_entries": ["tests/test_one.py"], "entries": {"tests/test_one.py": reads}},
            {"suite": "pr-only", "create": False, "recorded_entries": ["tests/test_pr.py"], "reads": reads}])
        self.assertEqual([("per-entry", "tests/test_one.py"), ("pr-only", "tests/test_pr.py")],
                         sorted((item["suite"], item["entry"]) for item in kept if item.get("additions")), "keep marks the entry files with additions")
        self.assertTrue(self.store(outputs, {"suite-results-shard-1": kept}, run, additions=additions))
        return first, additions
