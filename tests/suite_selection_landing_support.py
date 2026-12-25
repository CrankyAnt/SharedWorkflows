"""The fixture of the tests on landings: pull requests and landings whose runs go through select, store, lookup and shared-lookup."""

from __future__ import annotations

import io
import json
from collections.abc import Callable, Collection
from contextlib import redirect_stdout
from pathlib import Path
from typing import NamedTuple

from tests.suite_selection_fixtures import git
from tests.suite_selection_lookup_support import LookupFixture
from tests.suite_selection_reuse_support import SUITES, suite_selection

WORKFLOW_RUNS = "actions/workflows/validate.yml/runs"
UNLISTED_SUITES = SUITES | {"suites": [
    *SUITES["suites"],
    {"name": "no-list", "entries": ["tests/test_no_list.py"], "command": ["python3", "-m", "unittest"], "setups": ["python"]},
    {"name": "part-listed", "entries": ["tests/test_new.py"], "paths": ["tests/**"], "entry_selection": True, "entry_paths": {},
     "command": ["python3", "-m", "unittest"], "setups": ["python"]},
]}


class PullRequest(NamedTuple):
    number: int
    head: str
    base: str
    merge: str
    run: int
    ran: list[str]


class Landing(NamedTuple):
    commit: str
    run: int
    ran: list[str]  # the entry files that ran
    reused: dict[str, int]
    fallbacks: dict[str, int]
    outputs: dict[str, str]
    decisions: dict  # the document that the selection writes for the plan


class LandingFixture(LookupFixture):
    """Pull requests and landings whose runs go through the commands of the pipeline, with every record they store."""

    DIGESTS = {"language:python": "3" * 64, "platform:linux": "a" * 64, "platform:windows": "1" * 64, "tool:node": "2" * 64}
    LINUX_MOVED = DIGESTS | {"platform:linux": "b" * 64}
    EVERY = ["tests/test_both.py", "tests/test_main.py", "tests/test_one.py", "tests/test_pr.py", "tests/test_two.py", "tests/test_win.py"]
    READ_FEATURE = ["tests/test_both.py", "tests/test_one.py", "tests/test_pr.py", "tests/test_win.py"]
    FEATURE = {"src/feature.py": "feature v2\n"}
    MOVED = {"src/moved.py": "moved v2\n"}
    FAILED = "tests/test_main.py"
    LANGUAGE_STEPS: tuple[str, ...] = ()  # the arguments with which the pipeline names its language steps

    def setUp(self) -> None:
        super().setUp()
        self.default_record = self.root.parent / "default-record.json"
        self.numbers = iter(range(1, 100))
        self.run_ids = iter(range(5000, 9000))
        self.branch: list[dict] = []  # the runs on main, newest first
        self.earned: set[tuple[str, int]] = set()  # each unit that passed in a run which executed it

    def command(self, *arguments: str) -> None:
        with self.github(), redirect_stdout(io.StringIO()):
            self.assertEqual(0, suite_selection.main(list(arguments)))

    def run_and_store(self, outputs: dict[str, str], run: int, digests: dict[str, str], failing: Collection[str], record: Path, *extra: str) -> list[str]:
        """Run the selected units of a run on the checkout, where ``failing`` entry files fail, and store the result."""
        units = json.loads(outputs["units"])
        self.earned |= {(key, run) for key, unit in units.items() if not set(failing) & set(unit["entries"])}
        ran = sorted(entry for unit in units.values() for entry in unit["entries"])
        failed = sorted(set(failing) & set(ran))
        needs, passed, checks = self.root.parent / "needs.json", self.root.parent / f"passed-{run}", self.root.parent / "checks.json"
        steps = {f"language:{name}" for name, state in json.loads(outputs.get("language-steps", "{}")).items() if state == "run"}
        taken_over = {f"language:{name}": earned for name, earned in json.loads(outputs.get("language-steps-taken-over", "{}")).items()}
        checks.write_text(json.dumps(dict.fromkeys(steps - set(failing), run) | taken_over), encoding="utf-8")
        needs.write_text(json.dumps({"plan": {"result": "success", "outputs": outputs},
                                     "suite-selection-jobs": {"result": "failure" if failed or steps & set(failing) else "success", "outputs": {}}}), encoding="utf-8")
        passed.mkdir()
        (passed / "passed.json").write_text(json.dumps([{"suite": unit["suite"], "entry": entry} for unit in units.values()
                                                        for entry in unit["entries"] if entry not in failed]), encoding="utf-8")
        self.command("store", "--needs", str(needs), "--selection-job", "plan", "--passed", str(passed), "--checks", str(checks), "--run-id", str(run),
                     "--commit", git(self.root, "rev-parse", "HEAD"), "--tree", git(self.root, "rev-parse", "HEAD^{tree}"),
                     "--digests", json.dumps(digests), "--output", str(record), *extra)
        return ran

    def shared_lookup(self, digests: dict[str, str], *extra: str) -> str:
        path = self.root.parent / "shared.json"
        self.command("shared-lookup", "--root", str(self.root), "--digests", json.dumps(digests), "--default-record", str(self.default_record),
                     "--output", str(path), *extra)
        return str(path)

    def pull_request(self, base: str, files: dict[str, str], digests: dict[str, str] = DIGESTS, cached: Path | None = None) -> PullRequest:
        """A pull request with ``files`` whose run on its merge into ``base`` passed and uploaded its record. ``cached`` is
        the record that an earlier push left in the pull request's cache."""
        number, run = next(self.numbers), next(self.run_ids)
        git(self.root, "checkout", "-q", "-B", f"topic-{number}", base)
        head = self.commit(f"change {number}", files)
        git(self.root, "checkout", "-q", "--detach", base)
        git(self.root, "merge", "-q", "--no-ff", "-m", f"Merge {head} into {base}", head)
        merge = git(self.root, "rev-parse", "HEAD")
        outputs, _, _ = self.select("--base", base, "--head", head, "--compare", "merge-base", "--event", "pull_request",
                                    "--results", str(cached or self.root.parent / "no-record.json"),
                                    "--default-record", str(self.default_record), "--shared-lookup", self.shared_lookup(digests),
                                    *self.LANGUAGE_STEPS)
        record, state = self.record_of(run), self.root.parent / "tested-state.json"
        ran = self.run_and_store(outputs, run, digests, (), record)
        self.command("tested-state", "--root", str(self.root), "--pull-request", str(number), "--run-id", str(run),
                     "--digests", json.dumps(digests), "--output", str(state))
        self.api.json(f"{WORKFLOW_RUNS}?head_sha={head}&event=pull_request&status=success&per_page=20",
                      {"total_count": 1, "workflow_runs": [{"id": run, "head_sha": head, "event": "pull_request", "conclusion": "success"}]})
        self.api.json(f"git/commits/{merge}", {"sha": merge, "tree": {"sha": git(self.root, "rev-parse", "HEAD^{tree}")},
                                               "parents": [{"sha": base}, {"sha": head}]})
        self.api.artifact(run, 10 * run, "tested-state", {"tested-state.json": state.read_bytes()})
        self.api.artifact(run, 10 * run + 1, "pull-request-record", {"record.json": record.read_bytes()})
        return PullRequest(number, head, base, merge, run, ran)

    def record_of(self, run: int) -> Path:
        return self.root.parent / f"record-{run}.json"

    def land(self, onto: str, change: PullRequest | dict[str, str], digests: dict[str, str] = DIGESTS, failing: Collection[str] = (),
             finished: bool = True, attempt: int = 1, extra: dict[str, str] | None = None,
             prepare: Callable[[], None] | None = None) -> Landing:
        """Land a pull request, or files as a direct push, on ``onto`` and run the default branch's run of that commit.
        ``extra`` holds files that the landing of a pull request changes beside the merge of its head,
        and ``prepare`` changes the checkout between the landing and its run."""
        run = next(self.run_ids)
        git(self.root, "checkout", "-q", "-B", "main", onto)
        if isinstance(change, PullRequest):
            git(self.root, "merge", "-q", "--squash", change.head)
            landed = self.commit(f"change (#{change.number})", extra)
            pulls = [{"number": change.number, "merge_commit_sha": landed, "head": {"sha": change.head}}]
        else:
            landed, pulls = self.commit("direct push", change), []
        if prepare is not None:
            prepare()
        self.api.json(f"commits/{landed}/pulls", pulls)
        self.branch_runs({"id": run, "event": "push", "head_sha": landed, "status": "in_progress", "conclusion": None}, *self.branch)
        lookup, record, decisions = (self.root.parent / name for name in ("lookup.json", "pull-request-record.json", "decisions.json"))
        self.lookup(landed, onto, attempt, "--pull-request-record", str(record), own_run=run)
        shared = self.shared_lookup(digests, "--lookup", str(lookup), "--pull-request-record", str(record))
        outputs, _, _ = self.select("--lookup", str(lookup), "--results", str(record), "--default-record", str(self.default_record),
                                    "--run-attempt", str(attempt), "--shared-lookup", shared, "--unit-decisions", str(decisions),
                                    *self.LANGUAGE_STEPS)
        if finished:
            ran = self.run_and_store(outputs, run, digests, failing, self.default_record, "--default-branch")
            started = {f"language:{name}" for name, state in json.loads(outputs.get("language-steps", "{}")).items() if state == "run"}
            verdict = "failure" if set(failing) & (set(ran) | started) else "success"
            self.branch.insert(0, self.branch_run(run, landed, verdict))
        else:
            ran = sorted(entry for unit in json.loads(outputs["units"]).values() for entry in unit["entries"])
            self.branch.insert(0, self.branch_run(run, landed, None, status="in_progress", conclusion=None))
        self.api.artifact(run, 10 * run, "ci-plan", {"ci-plan.json": json.dumps({"digests": digests}).encode()})
        document = json.loads(decisions.read_text(encoding="utf-8"))
        return Landing(landed, run, ran, json.loads(outputs["reused"]), document["fallbacks"], outputs, document)

    def leave_only_main(self, available: bool) -> None:
        """Leave the checkout only ``main``, as the checkout of a landing has it after its pull request's branch is gone.
        The other commits are ``available`` from its remote, or gone there too."""
        remote = self.root.parent / f"remote-{next(self.numbers)}"
        self.root.rename(remote)
        git(self.root.parent, "clone", "-q", "--single-branch", "--branch", "main", remote.as_uri(), str(self.root))
        if not available:
            git(self.root, "remote", "remove", "origin")

    def default_passes(self) -> dict:
        return json.loads(self.default_record.read_text(encoding="utf-8"))

    def expire_plan(self, run: int) -> None:
        self.api.json(f"actions/runs/{run}/artifacts?name=ci-plan", {"total_count": 0, "artifacts": []})

    def without_digests(self, run: int) -> None:
        """Leave the next landing no digests to compare with, so that it selects every unit: neither in the
        default-branch record nor in the plan of ``run``."""
        self.default_record.write_text(json.dumps(self.default_passes() | {"digests": None}), encoding="utf-8")
        self.expire_plan(run)

    def passed_base(self) -> Landing:
        """The first landing on main, which passes every unit."""
        return self.land(self.base, {"README.md": "first\n"})


class LanguageStepLanding(LandingFixture):
    """Landings with the Python language step, which has no reuse key: its pass holds for exactly the tested tree and digests."""

    STEP = "language:python"
    LANGUAGE_STEPS = ("--language-step", "python")
    CODE, OTHER = {"src/feature.py": "feature v2\n"}, {"README.md": "read by no language step\n"}

    def step(self, landing: Landing) -> str:
        return json.loads(landing.outputs["language-steps"])["python"]
