"""What a landing runs and takes over, through select, store, lookup and shared-lookup on fixture repositories with recorded runs."""

from __future__ import annotations

import io
import json
import unittest
from collections.abc import Collection
from contextlib import redirect_stderr, redirect_stdout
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
             finished: bool = True, attempt: int = 1) -> Landing:
        """Land a pull request, or files as a direct push, on ``onto`` and run the default branch's run of that commit."""
        run = next(self.run_ids)
        git(self.root, "checkout", "-q", "-B", "main", onto)
        if isinstance(change, PullRequest):
            git(self.root, "merge", "-q", "--squash", change.head)
            landed = self.commit(f"change (#{change.number})")
            pulls = [{"number": change.number, "merge_commit_sha": landed, "head": {"sha": change.head}}]
        else:
            landed, pulls = self.commit("direct push", change), []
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


class UnitCauseTests(LandingFixture):
    """The causes, keys and passes that a landing hands to the plan document for each unit."""

    LANGUAGE_STEPS = ("--language-step", "python")

    def causes(self, landing: Landing) -> dict[str, list[tuple[str, str]]]:
        return {name: [(cause["kind"], cause.get("file") or cause.get("digest", "")) for cause in row["causes"]]
                for name, row in landing.decisions["units"].items() if "causes" in row}

    def test_each_entry_file_names_the_files_and_digests_that_select_it_and_no_other_one_of_its_suite(self) -> None:
        first = self.passed_base()
        landing = self.land(first.commit, {"src/feature.py": "2\n", "src/other.py": "2\n", "src/moved.py": "2\n"}, self.DIGESTS | {"tool:node": "f" * 64})
        feature, moved = ("changed-file", "src/feature.py"), ("changed-file", "src/moved.py")
        self.assertEqual({"pr-only": [feature], "both": [feature, moved], "main-only": [moved], "windows": [feature], "per-entry:tests/test_one.py": [feature],
                          "per-entry:tests/test_two.py": [("changed-file", "src/other.py"), ("moved-digest", "tool:node")]}, self.causes(landing))
        rows = landing.decisions["units"]
        self.assertEqual(set(json.loads(landing.outputs["units"])), {row["key"] for row in rows.values()})
        python = landing.decisions["language-steps"]["python"]
        self.assertEqual((True, ["src/feature.py", "src/moved.py", "src/other.py"]), (python["run"], sorted(cause["file"] for cause in python["causes"])))
        shards = {name: sorted(item["entry"] for shard in landing.decisions[name] for item in shard["entries"]) for name in ("shards", "windows")}
        self.assertEqual({"shards": [entry for entry in self.EVERY if entry != "tests/test_win.py"], "windows": ["tests/test_win.py"]}, shards)

    def test_a_unit_has_the_sum_of_the_stored_durations_of_its_entry_files_as_estimate(self) -> None:
        def suite(name: str, durations: dict[str, float], **fields) -> dict:
            return {"name": name, "entries": ["tests/test_one.py", "tests/test_two.py"], "paths": ["src/**"], "command": ["python3", "-m", "unittest"],
                    "setups": ["python"], "entry_durations": durations} | fields

        durations = {"tests/test_one.py": 2.5, "tests/test_two.py": 4.0}
        per_entry = {"entry_selection": True, "entry_paths": {"tests/test_one.py": ["src/**"], "tests/test_two.py": ["src/**"]}}
        suites = {"always": [], "suites": [suite("whole", durations), suite("unmeasured", {"tests/test_one.py": 2.5}), suite("each", durations, **per_entry)]}
        landing = self.land(self.base, {"suites.json": json.dumps(suites, indent=2) + "\n"})
        self.assertEqual({"whole": 6.5, "unmeasured": None, "each:tests/test_one.py": 2.5, "each:tests/test_two.py": 4.0},
                         {name: row["estimate"] for name, row in landing.decisions["units"].items()})

    def test_a_pass_that_a_landing_takes_over_names_its_run_beside_the_causes(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {"src/feature.py": "2\n"})
        landing = self.land(first.commit, change)
        rows = landing.decisions["units"]
        self.assertEqual(["both", "per-entry:tests/test_one.py", "pr-only", "windows"], sorted(self.causes(landing)))
        self.assertEqual({(False, True, change.run)}, {(row["run"], row["reused"], row["reused-run"]) for row in rows.values() if "causes" in row})
        self.assertEqual({"run": False, "reason": "no changed file matches its path list"}, rows["main-only"])

    def test_a_unit_names_a_pass_that_only_a_moved_digest_keeps_it_from_taking_over(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {"src/feature.py": "2\n"})
        landing = self.land(first.commit, change, self.LINUX_MOVED)
        self.assertEqual({"pr-only": change.run, "both": change.run, "per-entry:tests/test_one.py": change.run, "main-only": first.run, "per-entry:tests/test_two.py": first.run},
                         {name: row["passed-under-other-digests"]["run"] for name, row in landing.decisions["units"].items() if row["run"]})
        self.assertEqual({("platform:linux",)}, {tuple(row["passed-under-other-digests"]["digests"]) for row in landing.decisions["units"].values() if row["run"]})
        changed = self.land(landing.commit, {"src/feature.py": "3\n"}, self.DIGESTS)
        self.assertEqual(["main-only", "per-entry:tests/test_two.py"],
                         sorted(name for name, row in changed.decisions["units"].items() if "passed-under-other-digests" in row),
                         "a unit whose own inputs changed since has no such pass")


class LandingTests(LandingFixture):
    FEATURE = {"src/feature.py": "feature v2\n"}
    MOVED = {"src/moved.py": "moved v2\n"}
    FAILED = "tests/test_main.py"

    def test_a_landing_without_a_last_passed_commit_runs_every_unit(self) -> None:
        change = self.pull_request(self.base, self.FEATURE)
        self.assertEqual(self.EVERY, change.ran, "the first pull request passes every unit")
        self.assertEqual(self.EVERY, self.land(self.base, change).ran)

    def test_a_landing_on_a_base_that_has_not_passed_runs_what_its_pull_request_did_not(self) -> None:
        for base in ("red", "unfinished"):
            with self.subTest(landing_base=base):
                self.setUp()
                first = self.passed_base()
                broken = self.land(first.commit, self.MOVED, failing=[self.FAILED], finished=base == "red")
                change = self.pull_request(broken.commit, self.FEATURE)
                self.assertEqual(self.READ_FEATURE, change.ran)
                landing = self.land(broken.commit, change)
                self.assertEqual([self.FAILED], landing.ran, "its tree equals the tested tree, but its pull request did not run what failed")

    def test_the_landings_after_a_red_one_run_what_failed_until_a_run_passes_it(self) -> None:
        for between in ("red", "unfinished"):
            with self.subTest(landing_in_between=between):
                self.setUp()
                first = self.passed_base()
                broken = self.land(first.commit, self.MOVED, failing=[self.FAILED])
                second = self.land(broken.commit, {"README.md": "second\n"}, failing=[self.FAILED], finished=between == "red")
                third = self.land(second.commit, {"README.md": "third\n"})
                self.assertIn(self.FAILED, third.ran)
                self.assertEqual([], self.land(third.commit, {"README.md": "after the green run\n"}).ran)

    def test_a_landing_takes_over_what_its_own_pull_request_passed_on_a_red_base(self) -> None:
        first = self.passed_base()
        broken = self.land(first.commit, self.MOVED, failing=[self.FAILED])
        repair = self.pull_request(broken.commit, {"src/moved.py": "moved v3\n"})
        self.assertIn(self.FAILED, repair.ran)
        self.assertEqual([], self.land(broken.commit, repair).ran)

    def test_a_unit_that_the_newer_base_can_affect_takes_over_no_pass_of_the_pull_request_until_that_base_passed(self) -> None:
        both, moved = "tests/test_both.py", ["tests/test_both.py", self.FAILED]
        for tree, files, passed, unpassed in (("the tested tree", self.FEATURE | self.MOVED, [], moved), ("another tree", self.FEATURE, [both], moved)):
            for base, expected in (("passed", passed), ("red", unpassed), ("unfinished", unpassed)):
                with self.subTest(landing_base=base, lands=tree):
                    self.setUp()
                    first = self.passed_base()
                    change = self.pull_request(first.commit, files)
                    newer = self.land(first.commit, self.MOVED, failing=[self.FAILED] if base == "red" else (), finished=base != "unfinished")
                    self.assertEqual(expected, self.land(newer.commit, change).ran)

    def test_a_landing_on_a_passed_base_with_the_tested_tree_runs_a_unit_only_after_a_digest_moved(self) -> None:
        linux = [entry for entry in self.EVERY if entry != "tests/test_win.py"]
        for label, landed_under, expected in (("unmoved", self.DIGESTS, []), ("moved", self.LINUX_MOVED, linux)):
            with self.subTest(digests=label):
                self.setUp()
                first = self.passed_base()
                landing = self.land(first.commit, self.pull_request(first.commit, self.FEATURE), landed_under)
                self.assertEqual((expected, {}), (landing.ran, landing.fallbacks))

    def test_a_pull_request_that_ran_under_the_moved_digests_spares_the_landing_that_run(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, self.FEATURE, self.LINUX_MOVED)
        self.assertEqual(self.EVERY, change.ran)
        self.assertEqual([], self.land(first.commit, change, self.LINUX_MOVED).ran)

    def test_a_landing_uses_what_the_newer_base_passed_after_the_pull_request_ran(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, self.FEATURE)
        newer = self.land(first.commit, {"README.md": "under the moved digest\n"}, self.LINUX_MOVED)
        landing = self.land(newer.commit, change, self.LINUX_MOVED)
        self.assertEqual([entry for entry in self.READ_FEATURE if entry != "tests/test_win.py"], landing.ran,
                         "the other units passed under the moved digest on the newer base")
        self.assertEqual({newer.run, change.run, landing.run}, set(self.default_passes()["passed"].values()))

    def test_of_two_passes_with_the_same_inputs_a_landing_takes_over_the_newest(self) -> None:
        change = self.pull_request(self.base, {"README.md": "read by no suite\n"})
        newer = self.land(self.base, {"src/other.py": "other v2\n"})
        self.without_digests(newer.run)
        self.assertEqual(self.EVERY, change.ran)
        landing = self.land(newer.commit, change)
        self.assertEqual(([], {newer.run}), (landing.ran, set(landing.reused.values())))

    def test_every_pass_in_the_default_branch_record_names_a_run_that_executed_the_unit(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, self.FEATURE)
        landing = self.land(first.commit, change)
        passes = self.default_passes()["passed"]
        self.assertEqual([], landing.ran)
        self.assertEqual({first.run: 2, change.run: 4}, {run: list(passes.values()).count(run) for run in set(passes.values())},
                         "a pass that is taken over stays with the run that earned it")
        self.assertLessEqual(set(passes.items()), self.earned)

        # With the record gone, the units that no run proves again are absent, whatever tree passed.
        change = self.pull_request(landing.commit, {"src/other.py": "other v2\n"})
        self.default_record.unlink()
        landing = self.land(landing.commit, change)
        self.assertEqual([], landing.ran)
        self.assertEqual([change.run], list(self.default_passes()["passed"].values()))

    def test_a_landing_whose_pull_request_record_cannot_be_read_runs_what_it_would_have_taken_over(self) -> None:
        def missing(change: PullRequest) -> None:
            self.api.json(f"actions/runs/{change.run}/artifacts?name=pull-request-record", {"total_count": 0, "artifacts": []})

        def serve(change: PullRequest, content: dict | bytes) -> None:
            self.api.artifact(change.run, 10 * change.run + 1, "pull-request-record",
                              content if isinstance(content, bytes) else {"record.json": json.dumps(content).encode()})

        def record(change: PullRequest) -> dict:
            return json.loads(self.record_of(change.run).read_text(encoding="utf-8"))

        for label, damage, fallback in (
                ("missing", missing, "missing-pr-results"),
                ("no archive", lambda change: serve(change, b"no archive"), "missing-pr-results"),
                ("a record of an older version", lambda change: serve(change, {"passed": record(change)["passed"]}), "unreadable-pr-results"),
                ("a record of another run", lambda change: serve(change, record(change) | {"run_id": 1}), "unreadable-pr-results")):
            with self.subTest(record=label):
                self.setUp()
                first = self.passed_base()
                change = self.pull_request(first.commit, self.FEATURE)
                damage(change)
                landing = self.land(first.commit, change)
                self.assertEqual((self.READ_FEATURE, {fallback: 1}), (landing.ran, landing.fallbacks))

    def test_a_late_or_failed_answer_for_the_record_or_the_plan_is_asked_again(self) -> None:
        for artifact in ("pull-request-record", "ci-plan"):
            for label, answer in (("empty", {"total_count": 0, "artifacts": []}), ("failed", None)):
                with self.subTest(artifact=artifact, answer=label):
                    self.setUp()
                    first = self.passed_base()
                    change = self.pull_request(first.commit, self.FEATURE)
                    if artifact == "ci-plan":
                        self.default_record.unlink()
                    run = change.run if artifact == "pull-request-record" else first.run
                    self.api.first_answer(f"actions/runs/{run}/artifacts?name={artifact}", answer)
                    landing = self.land(first.commit, change)
                    self.assertEqual(([], {} if artifact == "pull-request-record" else {"missing-default-branch-record": 1}), (landing.ran, landing.fallbacks))

    def test_without_the_default_branch_record_the_plan_of_the_last_passed_commit_gives_the_digests(self) -> None:
        gone = {"missing-default-branch-record": 1}
        for label, landed_under, plan, expected in (
                ("the same digests", self.DIGESTS, True, []),
                ("a moved digest", self.DIGESTS | {"tool:node": "f" * 64}, True, ["tests/test_two.py"]),
                ("an expired plan", self.DIGESTS, False, [self.FAILED, "tests/test_two.py"])):
            with self.subTest(plan=label):
                self.setUp()
                first = self.passed_base()
                change = self.pull_request(first.commit, self.FEATURE)
                self.default_record.unlink()
                if not plan:
                    self.expire_plan(first.run)
                landing = self.land(first.commit, change, landed_under)
                self.assertEqual((expected, gone), (landing.ran, landing.fallbacks))

    def test_the_digests_of_a_record_of_another_commit_do_not_stand_for_the_last_passed_commit(self) -> None:
        first = self.land(self.base, {"README.md": "first\n"}, self.LINUX_MOVED)
        kept = self.default_record.read_text(encoding="utf-8")
        second = self.land(first.commit, self.MOVED)
        self.default_record.write_text(kept, encoding="utf-8")
        landing = self.land(second.commit, {"README.md": "third\n"}, self.LINUX_MOVED)
        self.assertEqual(["tests/test_both.py", self.FAILED], landing.ran, "no run passed the second landing's change under these digests")
        self.assertEqual({first.run}, set(landing.reused.values()) - {second.run})

    def test_a_re_run_takes_over_nothing_and_selects_since_the_last_passed_commit(self) -> None:
        first = self.passed_base()
        broken = self.land(first.commit, self.MOVED, failing=[self.FAILED])
        landing = self.land(broken.commit, self.pull_request(broken.commit, self.FEATURE), attempt=2)
        self.assertEqual(sorted([self.FAILED, *self.READ_FEATURE]), landing.ran)
        self.without_digests(landing.run)
        self.assertEqual(self.EVERY, self.land(landing.commit, {"README.md": "again\n"}, attempt=2).ran)


class ToolDigestLandingTests(LandingFixture):
    """Landings under a suite list that defines its setups, one of them with another name than its tool."""

    DIGESTS = LandingFixture.DIGESTS | {"tool:python": "4" * 64}
    NODE_MOVED = DIGESTS | {"tool:node": "f" * 64}
    # A run from before Python had a digest, as its record and its plan hold them.
    BEFORE_PYTHON = LandingFixture.DIGESTS
    CHANGE = {"src/feature.py": "feature v2\n"}

    def setUp(self) -> None:
        super().setUp()
        suites = json.loads(json.dumps(SUITES).replace('"node"', '"commit-rules"')) | {"setups": {
            "python": {"script": "ci/setup.sh", "tool": "python", "version": "3.13"},
            "commit-rules": {"script": "ci/setup.sh", "tool": "node", "version": "24.0.0"}}}
        self.base = self.commit("define the setups", {"suites.json": json.dumps(suites, indent=2) + "\n", "ci/setup.sh": "exit 0\n"})

    def test_a_landing_runs_the_units_whose_setups_name_a_tool_with_a_moved_or_a_new_digest(self) -> None:
        for label, before, landed_under, expected in (
                ("another digest of the tool", self.DIGESTS, self.NODE_MOVED, ["tests/test_two.py"]),
                ("no digest of the tool yet", self.BEFORE_PYTHON, self.DIGESTS, self.EVERY)):
            for source in ("record", "plan"):
                with self.subTest(before=label, source=source):
                    self.setUp()
                    first = self.land(self.base, {"README.md": "first\n"}, before)
                    change = self.pull_request(first.commit, self.CHANGE, before)
                    if source == "plan":
                        self.default_record.unlink()
                    landing = self.land(first.commit, change, landed_under)
                    self.assertEqual(expected, landing.ran, "no pass from before the move counts")
                    self.assertEqual({} if source == "record" else {"missing-default-branch-record": 1}, landing.fallbacks)

    def test_a_pull_request_that_ran_under_the_moved_tool_digest_spares_the_landing_that_run(self) -> None:
        first = self.land(self.base, {"README.md": "first\n"}, self.DIGESTS)
        change = self.pull_request(first.commit, self.CHANGE, self.NODE_MOVED)
        self.assertEqual(sorted([*self.READ_FEATURE, "tests/test_two.py"]), change.ran)
        self.assertEqual([], self.land(first.commit, change, self.NODE_MOVED).ran)


class UnlistedLandingTests(LandingFixture):
    """Units without a stored list, whose inputs are unknown: a suite without paths and an entry file without a list."""

    UNLISTED = ["tests/test_new.py", "tests/test_no_list.py"]
    NAMES = ["unlisted:no-list", "unlisted:part-listed:tests/test_new.py"]

    def setUp(self) -> None:
        super().setUp()
        self.base = self.commit("units without a stored list", {
            "suites.json": json.dumps(UNLISTED_SUITES, indent=2) + "\n", **{entry: entry + "\n" for entry in self.UNLISTED}})

    def test_only_a_landing_with_exactly_the_tested_tree_and_digests_takes_over_a_unit_without_a_stored_list(self) -> None:
        for label, newer_files, landed_under, expected in (
                ("the tested tree and digests", None, self.DIGESTS, []),
                ("another tree", {"docs.md": "read by no listed suite\n"}, self.DIGESTS, self.UNLISTED),
                ("a moved digest", None, self.DIGESTS | {"tool:node": "f" * 64}, [*self.UNLISTED, "tests/test_two.py"])):
            with self.subTest(lands=label):
                self.setUp()
                onto = self.passed_base()
                change = self.pull_request(onto.commit, {"README.md": "read by no listed suite\n"})
                self.assertEqual(self.UNLISTED, change.ran)
                if newer_files is not None:
                    onto = self.land(onto.commit, newer_files)
                landing = self.land(onto.commit, change, landed_under)
                self.assertEqual(expected, landing.ran)
                stored = self.default_passes()["passed_on_tree"]
                self.assertEqual(dict.fromkeys(self.NAMES, landing.run if expected else change.run), stored)
                self.assertLessEqual(set(stored.items()), self.earned)

    def test_a_later_push_of_the_pull_request_runs_a_unit_without_a_stored_list_again(self) -> None:
        first = self.passed_base()
        pushed = self.pull_request(first.commit, {"README.md": "read by no listed suite\n"})
        again = self.pull_request(first.commit, {"README.md": "read by no listed suite\n"}, cached=self.record_of(pushed.run))
        self.assertEqual(self.UNLISTED, again.ran)

    def test_on_a_newer_base_that_has_not_passed_the_tested_tree_does_not_spare_a_unit_without_a_stored_list(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {"README.md": "read by no listed suite\n", "docs.md": "docs\n"})
        newer = self.land(first.commit, {"docs.md": "docs\n"}, failing=["tests/test_no_list.py"])
        self.assertEqual(self.UNLISTED, self.land(newer.commit, change).ran)


class IgnoreRuleLandingTests(LandingFixture):
    """What a landing takes over when the ignore rules changed since the pass."""

    RULES, FEWER, MORE = "build/\ndist/\n", "build/\n", "build/\ndist/\nout/\n"

    def setUp(self) -> None:
        super().setUp()
        self.base = self.commit("ignore rules", {".gitignore": self.RULES})

    def test_a_landing_carries_each_pass_with_the_rules_it_ran_under(self) -> None:
        first = self.passed_base()
        added = self.land(first.commit, {".gitignore": self.MORE})
        self.assertEqual([], added.ran)
        self.assertEqual([], self.land(added.commit, {".gitignore": self.RULES}).ran, "the passes ran under exactly these rules")
        self.assertEqual({first.run}, set(self.default_passes()["passed"].values()))

    def test_a_removed_pattern_lets_no_pass_under_the_former_rules_stand(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {".gitignore": self.FEWER})
        self.assertEqual(self.EVERY, change.ran)
        landing = self.land(first.commit, change)
        self.assertEqual(([], {change.run}), (landing.ran, set(landing.reused.values())))


class LanguageStepLandingTests(LandingFixture):
    """The Python language step, which has no reuse key: its pass holds for exactly the tested tree and digests."""

    STEP = "language:python"
    LANGUAGE_STEPS = ("--language-step", "python")
    CODE, OTHER = {"src/feature.py": "feature v2\n"}, {"README.md": "read by no language step\n"}

    def step(self, landing: Landing) -> str:
        return json.loads(landing.outputs["language-steps"])["python"]

    def test_the_landings_after_a_red_language_step_run_it_until_a_run_passes_it(self) -> None:
        for between in ("red", "unfinished"):
            with self.subTest(landing_in_between=between):
                self.setUp()
                first = self.passed_base()
                broken = self.land(first.commit, self.CODE, failing=[self.STEP])
                second = self.land(broken.commit, self.pull_request(broken.commit, self.OTHER), failing=[self.STEP], finished=between == "red")
                third = self.land(second.commit, self.OTHER | {"docs.md": "docs\n"})
                self.assertEqual(["run", "run", "run"], [self.step(landing) for landing in (broken, second, third)])
                self.assertEqual("skip", self.step(self.land(third.commit, {"docs.md": "after the green run\n"})))

    def test_a_landing_takes_over_the_language_step_that_its_pull_request_passed_on_the_landed_tree_and_digests(self) -> None:
        moved = self.DIGESTS | {self.STEP: "f" * 64}
        for base in ("passed", "red"):
            for label, digests, expected in (("unmoved", self.DIGESTS, "skip"), ("moved", moved, "run")):
                with self.subTest(landing_base=base, digests=label):
                    self.setUp()
                    onto = self.passed_base()
                    if base == "red":
                        onto = self.land(onto.commit, {"src/moved.py": "moved v2\n"}, failing=[self.STEP])
                    change = self.pull_request(onto.commit, self.CODE)
                    landing = self.land(onto.commit, change, digests)
                    self.assertEqual(expected, self.step(landing))
                    self.assertEqual({self.STEP: change.run if expected == "skip" else landing.run}, self.default_passes()["passed_on_tree"])

    def test_a_landing_on_a_newer_base_runs_the_language_step_when_that_base_can_affect_it(self) -> None:
        for label, files, newer_files, passed, expected in (
                ("both can affect it", self.CODE, {"src/moved.py": "moved v2\n"}, True, "run"),
                ("only the pull request can", self.CODE, self.OTHER, True, "skip"),
                ("only the pull request can, and the base has not passed", self.CODE, self.OTHER, False, "skip"),
                ("only the newer base can, and it passed", {"docs.md": "docs\n"}, self.CODE, True, "skip"),
                ("only the newer base can, and it has not passed", {"docs.md": "docs\n"}, self.CODE, False, "run")):
            with self.subTest(label):
                self.setUp()
                first = self.passed_base()
                change = self.pull_request(first.commit, files)
                newer = self.land(first.commit, newer_files, finished=passed)
                self.assertEqual(expected, self.step(self.land(newer.commit, change)))

    def test_a_re_run_and_a_landing_without_a_last_passed_commit_run_the_language_step(self) -> None:
        self.assertEqual("run", self.step(self.land(self.base, self.pull_request(self.base, self.OTHER))))
        first = self.passed_base()
        self.assertEqual("run", self.step(self.land(first.commit, self.pull_request(first.commit, self.CODE), attempt=2)))


class NamedCheckRecordTests(LandingFixture):
    """The passes of checks without a reuse key that a consumer without suites hands over in ``--checks``."""

    CHECKS = {"hygiene:markdown": 5001, "hygiene:zizmor": 4000, "language:python": 5001}

    def store(self, checks: object, plan: dict, *extra: str) -> tuple[int, dict | None]:
        needs, passes, record, passed = (self.root.parent / name for name in ("needs.json", "checks.json", "record.json", "passed"))
        needs.write_text(json.dumps({"plan": plan}), encoding="utf-8")
        passes.write_text(json.dumps(checks), encoding="utf-8")
        record.unlink(missing_ok=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = suite_selection.main(["store", "--needs", str(needs), "--selection-job", "plan", "--passed", str(passed), "--checks", str(passes),
                                         "--run-id", "5001", "--commit", self.base, "--tree", git(self.root, "rev-parse", "HEAD^{tree}"),
                                         "--digests", json.dumps(self.DIGESTS), "--output", str(record), *extra])
        return code, json.loads(record.read_text(encoding="utf-8")) if record.exists() else None

    def test_a_run_without_suites_stores_the_checks_that_passed(self) -> None:
        outputs = {"plan": "written", "units": "", "reused": "", "selection": "skipped"}
        for label, plan, extra in (("a green pull request", {"result": "success", "outputs": outputs}, ()),
                                   ("a pull request with a failed light check", {"result": "failure", "outputs": outputs}, ()),
                                   ("a green landing", {"result": "success", "outputs": outputs}, ("--default-branch",))):
            with self.subTest(label):
                code, record = self.store(self.CHECKS, plan, *extra)
                self.assertEqual((0, {}, self.CHECKS), (code, record["passed"], record["passed_on_tree"]))
        self.assertEqual((0, None), self.store(self.CHECKS, {"result": "failure", "outputs": outputs}, "--default-branch"))

    def test_a_check_under_an_unknown_name_or_without_its_run_is_refused(self) -> None:
        for checks in ({"zizmor": 5001}, {"hygiene:zizmor": "5001"}, ["hygiene:zizmor"]):
            with self.subTest(checks=checks):
                self.assertEqual((2, None), self.store(checks, {"result": "success", "outputs": {"plan": "written"}}))

    def test_the_shared_lookup_hands_on_the_named_passes_only_for_the_tested_tree_and_digests(self) -> None:
        first = self.passed_base()
        change = self.pull_request(first.commit, {"src/feature.py": "feature v2\n"})
        record = json.loads(self.record_of(change.run).read_text(encoding="utf-8")) | {"passed_on_tree": self.CHECKS}
        self.api.artifact(change.run, 10 * change.run + 1, "pull-request-record", {"record.json": json.dumps(record).encode()})
        for label, onto, digests, expected in (("the tested tree and digests", first.commit, self.DIGESTS, self.CHECKS),
                                               ("a moved digest", first.commit, self.LINUX_MOVED, {}),
                                               ("another tree", self.land(first.commit, {"README.md": "newer\n"}).commit, self.DIGESTS, {})):
            with self.subTest(label):
                self.land(onto, change, digests)
                shared = json.loads((self.root.parent / "shared.json").read_text(encoding="utf-8"))
                self.assertEqual((expected, None), (shared["passed_on_tree"], shared["record_fallback"]))


class FullRecordingTests(LandingFixture):
    """What the runs after a full recording take over from it. The suite ``pair`` is selected as a whole."""

    PAIR = ["tests/test_pair_one.py", "tests/test_pair_two.py"]
    FAILED, ADDED = "tests/test_main.py", "tests/test_two.py"

    def setUp(self) -> None:
        super().setUp()
        pair = {"name": "pair", "entries": self.PAIR, "paths": self.PAIR, "command": ["python3", "-m", "unittest"], "setups": ["python"]}
        self.base = self.commit("a suite of two entry files", {"suites.json": json.dumps(SUITES | {"suites": [*SUITES["suites"], pair]}, indent=2) + "\n",
                                                               **{entry: entry + "\n" for entry in self.PAIR}})

    def full_recording(self, commit: str, digests: dict[str, str], failing: Collection[str] = (), with_additions: Collection[str] = ()) -> tuple[int, bool]:
        """Store what a full recording of ``commit`` passed: its run and whether it wrote a record."""
        run = next(self.run_ids)
        git(self.root, "checkout", "-q", "--detach", commit)
        results, output = self.root.parent / f"recording-{run}", self.root.parent / f"recording-{run}.txt"
        suites = json.loads((self.root / "suites.json").read_text(encoding="utf-8"))["suites"]
        for system in ("linux", "windows"):
            entries = [{"suite": suite["name"], "entry": entry, "exit_code": 1 if entry in failing else 0, "additions": entry in with_additions}
                       for suite in suites if suite.get("os", "linux") == system for entry in suite["entries"]]
            (results / system).mkdir(parents=True)
            (results / system / "full-recording.json").write_text(json.dumps({"kind": "full-recording", "suite_list": "suites.json", "entries": entries}),
                                                                  encoding="utf-8")
        self.command("store-recording", "--root", str(self.root), "--suites", str(self.root / "suites.json"), "--digests", json.dumps(digests),
                     "--recording", str(results), "--run-id", str(run), "--record", str(self.default_record), "--github-output", str(output))
        return run, output.read_text(encoding="utf-8") == "stored=true\n"

    def test_a_later_run_repeats_only_what_failed_or_had_additions_in_the_recording(self) -> None:
        first = self.passed_base()
        before = self.default_passes() | {"passed_on_tree": {"hygiene:markdown": first.run, "language:python": first.run}}
        self.default_record.write_text(json.dumps(before), encoding="utf-8")
        run, stored = self.full_recording(first.commit, self.LINUX_MOVED, failing=[self.FAILED, self.PAIR[1]], with_additions=[self.ADDED])
        after = self.default_passes()
        self.assertTrue(stored)
        self.assertEqual({**before, "passed": None, "ignore_rules": None}, {**after, "passed": None, "ignore_rules": None}, "the commit, tree, digests and passes by name stay those of the landing")
        self.assertLessEqual(before["passed"].items(), after["passed"].items())
        repeated = sorted([self.FAILED, self.ADDED, *self.PAIR])
        change = self.pull_request(first.commit, {"README.md": "read by no suite\n"}, self.LINUX_MOVED)
        self.assertEqual(repeated, change.ran, "the digest that moved before the recording still selects every Linux unit")
        landing = self.land(first.commit, {"README.md": "read by no suite either\n"}, self.LINUX_MOVED)
        self.assertEqual(repeated, landing.ran)
        self.assertIn(run, landing.reused.values())

    def test_a_recording_that_finishes_after_a_newer_landing_adds_to_the_record_of_that_landing(self) -> None:
        first = self.passed_base()
        newer = self.land(first.commit, {"src/moved.py": "moved v2\n"})
        before = self.default_passes()
        run, _ = self.full_recording(first.commit, self.LINUX_MOVED)
        after = self.default_passes()
        self.assertEqual((newer.commit, newer.run, before["tree"], before["digests"]), tuple(after[name] for name in ("commit", "run_id", "tree", "digests")))
        self.assertLessEqual(before["passed"].items(), after["passed"].items(), "a pass that the landing holds keeps its run, and so its ignore rules")
        landing = self.land(newer.commit, {"README.md": "read by no suite\n"}, self.LINUX_MOVED)
        self.assertEqual(["tests/test_both.py", self.FAILED], landing.ran, "the recording did not run them on the newer landing's change")
        self.assertIn(run, landing.reused.values())

    def test_the_passes_of_a_recording_ran_under_the_ignore_rules_of_the_recorded_tree(self) -> None:
        self.base = self.commit("ignore rules", {".gitignore": "build/\ndist/\n"})
        first = self.passed_base()
        newer = self.land(first.commit, {".gitignore": "build/\n"})
        self.full_recording(first.commit, self.LINUX_MOVED)
        landing = self.land(newer.commit, {"README.md": "read by no suite\n"}, self.LINUX_MOVED)
        self.assertEqual(sorted({*self.EVERY, *self.PAIR} - {"tests/test_win.py"}), landing.ran)

    def test_without_a_readable_default_branch_record_a_recording_stores_nothing(self) -> None:
        first = self.passed_base()
        for label, content in (("missing", None), ("an older version", json.dumps(self.default_passes() | {"version": 1}))):
            with self.subTest(record=label):
                self.default_record.unlink(missing_ok=True)
                if content is not None:
                    self.default_record.write_text(content, encoding="utf-8")
                self.assertFalse(self.full_recording(first.commit, self.DIGESTS)[1])
                self.assertEqual(content, self.default_record.read_text(encoding="utf-8") if self.default_record.exists() else None)

    def test_a_recording_stores_no_pass_of_a_unit_without_a_stored_list(self) -> None:
        self.base = self.commit("units without a stored list", {"suites.json": json.dumps(UNLISTED_SUITES, indent=2) + "\n",
                                                                "tests/test_new.py": "new\n", "tests/test_no_list.py": "no list\n"})
        first = self.passed_base()
        self.full_recording(first.commit, self.DIGESTS)
        self.assertEqual({first.run}, set(self.default_passes()["passed_on_tree"].values()))


if __name__ == "__main__":
    unittest.main()
