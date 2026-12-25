"""Count the checks of a run and those that were avoidable work, as ``GLOSSARY.md`` defines it.

``judge_work`` reads a run's plan document and measured times once and gives the counts that the store keeps, so they
outlive the plan. ``WorkTotals`` adds up the counts of a repository's runs. A check is a unit or a pipeline part, and each
script of ``powershell-test`` is one. The hygiene checks and the language steps are none.

The counts of one run are ``{"event", "commit", "checks", "avoidable"}``: ``checks`` holds the count of all checks that
ran, and ``avoidable`` the same count per cause. A count is ``{"checks", "seconds", "unmeasured"}``, where ``unmeasured``
is the number of its checks without a measured time of their own.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from causes import DIGESTS_UNKNOWN, INPUTS_UNKNOWN_KINDS, MOVED_DIGEST, SUBJECTS, read_causes

PLAN_FORMAT = 2  # the first format of the plan document that names every cause
UNCOMPARED_DIGESTS_LABEL = "digests not compared"
UNKNOWN_INPUTS_LABEL = "unknown inputs"
SECOND_RUN_LABEL = "second run of the same event"
SINGLE_RUN_EVENTS = frozenset({"push", "repository_dispatch"})  # a commit needs one run of these; a pull request can get several of one head
NOT_CHECKS = frozenset({"repository-hygiene", "suite-selection"})  # the floor, and the part whose checks are its units


def empty_count() -> dict:
    return {"checks": 0, "seconds": 0.0, "unmeasured": 0}


def add_count(total: dict, count: dict) -> None:
    for name in total:
        total[name] += count[name]


def valid_work(work: object) -> bool:
    """Whether ``work`` has the form that ``judge_work`` gives."""
    def number(value: object) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0

    def count(value: object) -> bool:
        return isinstance(value, dict) and value.keys() == empty_count().keys() and all(number(item) for item in value.values())

    return (isinstance(work, dict) and isinstance(work.get("event"), str) and isinstance(work.get("commit"), (str, type(None)))
            and count(work.get("checks")) and isinstance(work.get("avoidable"), dict)
            and all(isinstance(label, str) and count(value) for label, value in work["avoidable"].items()))


@dataclass
class _TimedChecks:
    """The running checks that one measured time covers; ``seconds`` is None when nothing measured it."""

    seconds: float | None
    rows: list[dict]


def _moved_label(digests: Iterable[str]) -> str:
    """One label for the same digests, in whatever order a plan names them."""
    return "moved " + ", ".join(f"`{name}`" for name in sorted(digests))


def _avoidable_label(row: dict, compared_with_last_passed: bool) -> str | None:
    """What makes a running check avoidable work, or None: only moved shared CI digests kept it from a pass with the same
    inputs of its own, or each of its causes is avoidable on its own. Those are a digest that moved since the last passed
    commit, digests that could not be compared, and unknown inputs. One label names all of them, so the check counts once."""
    passed = row.get("passed-under-other-digests")
    if passed is not None:
        return _moved_label(passed["digests"])
    causes = read_causes(row)
    kinds = {cause.kind for cause in causes}
    avoidable = INPUTS_UNKNOWN_KINDS | {DIGESTS_UNKNOWN} | ({MOVED_DIGEST} if compared_with_last_passed else set())
    if not kinds or not kinds <= avoidable:
        return None
    labels = [_moved_label(cause.subject for cause in causes if cause.kind == MOVED_DIGEST)] if MOVED_DIGEST in kinds else []
    labels += [UNCOMPARED_DIGESTS_LABEL] if DIGESTS_UNKNOWN in kinds else []
    labels += [UNKNOWN_INPUTS_LABEL] if kinds & INPUTS_UNKNOWN_KINDS else []
    return " and ".join(labels)


def _is_judged(row: dict) -> bool:
    """Whether a row of the plan counts as a check that ran: it runs itself, or in the job of the part that it is combined
    into. ``can_be_judged`` checks the content of these rows alone, so ``_units`` and ``_parts`` choose theirs here."""
    return row["run"] or "combined-into" in row


def _units(plan: dict, entry_seconds: dict[tuple[str, str], float]) -> list[_TimedChecks]:
    rows = {name: row for name, row in plan.get("units", {}).items() if _is_judged(row)}
    entries: dict[str, list[tuple[str, str]]] = {name: [] for name in rows}
    for shard in (*plan.get("shards", ()), *plan.get("windows", ())):
        for item in shard["entries"]:
            own = f"{item['suite']}:{item['entry']}"
            name = own if own in rows else item["suite"]
            if name in entries:
                entries[name].append((item["suite"], item["entry"]))
    timed = []
    for name, row in rows.items():
        measured = [entry_seconds.get(entry) for entry in entries[name]]
        timed.append(_TimedChecks(sum(filter(None, measured)) if measured and None not in measured else None, [row]))
    return timed


def _parts(plan: dict, job_seconds: dict[str, float]) -> list[_TimedChecks]:
    jobs: dict[str, list[dict]] = {}
    for name, part in plan["parts"].items():
        if name in NOT_CHECKS:
            continue
        job = part.get("combined-into", name)
        jobs.setdefault(job, []).extend(filter(_is_judged, part["scripts"].values() if "scripts" in part else [part]))
    return [_TimedChecks(job_seconds.get(job), rows) for job, rows in jobs.items() if rows]


def judge_work(plan: dict | None, job_seconds: dict[str, float], entry_seconds: dict[tuple[str, str], float]) -> dict | None:
    """The counts of a run, or None when it cannot be judged (``can_be_judged``).
    ``job_seconds`` holds the time of each part's jobs by part, ``entry_seconds`` that of each entry file by suite and path."""
    if not can_be_judged(plan):
        return None
    assert plan is not None
    compared = (plan.get("moved-digests") or {}).get("commit")
    compared_with_last_passed = compared is not None and compared == plan["commits"]["from"]
    checks = empty_count()
    avoidable: dict[str, dict] = {}
    for timed in (*_units(plan, entry_seconds), *_parts(plan, job_seconds)):
        labels = [_avoidable_label(row, compared_with_last_passed) for row in timed.rows]
        # The time of a job that several checks share is avoidable only when each of them is.
        shared_time = timed.seconds is not None and None not in labels
        for index, label in enumerate(labels):
            if label is not None:
                count = avoidable.setdefault(label, empty_count())
                add_count(count, {"checks": 1, "seconds": timed.seconds if shared_time and index == 0 else 0.0, "unmeasured": 0 if shared_time else 1})
        add_count(checks, {"checks": len(labels), "seconds": timed.seconds or 0.0, "unmeasured": len(labels) if timed.seconds is None else 0})
    return {"event": plan["event"], "commit": plan["commits"]["to"], "checks": checks, "avoidable": avoidable}


def can_be_judged(plan: dict | None) -> bool:
    """Whether a run has a plan that names its causes, which one from before ``PLAN_FORMAT`` does not, in the form that
    ``judge_work`` reads."""
    def mapping(value: object, holds: Callable[[object], bool]) -> bool:
        return isinstance(value, dict) and all(map(holds, value.values()))

    def listing(value: object, holds: Callable[[object], bool]) -> bool:
        return isinstance(value, (list, tuple)) and all(map(holds, value))

    def text(value: object) -> bool:
        return isinstance(value, str)

    def cause(item: object) -> bool:
        return isinstance(item, dict) and text(item.get("kind")) and text(item.get(SUBJECTS.get(item["kind"], ""), ""))

    def row(value: object) -> bool:
        if not isinstance(value, dict) or not isinstance(value.get("run"), bool):
            return False
        passed = value.get("passed-under-other-digests")
        return not _is_judged(value) or (listing(value.get("causes"), cause) and value["causes"] != []
                                         and (passed is None or (isinstance(passed, dict) and listing(passed.get("digests"), text))))

    def part(item: tuple[str, object]) -> bool:
        name, value = item
        if name in NOT_CHECKS:
            return True
        if not isinstance(value, dict) or not isinstance(value.get("run"), bool) or not text(value.get("combined-into", "")):
            return False
        return mapping(value["scripts"], row) if "scripts" in value else row(value)

    def shard(item: object) -> bool:
        return isinstance(item, dict) and listing(item.get("entries"), lambda entry: isinstance(entry, dict) and text(entry.get("suite")) and text(entry.get("entry")))

    if plan is None or not isinstance(plan.get("format"), int) or plan["format"] < PLAN_FORMAT:
        return False
    commits = plan.get("commits")
    return (text(plan.get("event")) and isinstance(commits, dict) and "from" in commits and isinstance(commits.get("to", 0), (str, type(None)))
            and isinstance(plan.get("moved-digests"), (dict, type(None))) and isinstance(plan.get("parts"), dict) and all(map(part, plan["parts"].items()))
            and mapping(plan.get("units", {}), row) and listing(plan.get("shards", ()), shard) and listing(plan.get("windows", ()), shard))


def second_runs(records: list[dict]) -> set[int]:
    """The ids of the judged runs among ``records`` that ran the same event for the same commit as an earlier one."""
    seen: set[tuple[str, str]] = set()
    found: set[int] = set()
    for record in sorted(records, key=lambda record: record["run_id"]):
        work = record.get("work")
        if work is None or work["event"] not in SINGLE_RUN_EVENTS or work["commit"] is None:
            continue
        if (work["event"], work["commit"]) in seen:
            found.add(record["run_id"])
        seen.add((work["event"], work["commit"]))
    return found


@dataclass
class WorkTotals:
    """The checks of a repository's runs and the avoidable ones among them, by cause."""

    judged_runs: int = 0
    not_judged_runs: int = 0
    second_runs: int = 0
    checks: dict = field(default_factory=empty_count)
    causes: dict[str, dict] = field(default_factory=dict)

    def add(self, work: dict | None, *, second_run: bool) -> None:
        if work is None:
            self.not_judged_runs += 1
            return
        self.judged_runs += 1
        self.second_runs += second_run
        add_count(self.checks, work["checks"])
        for label, count in ({SECOND_RUN_LABEL: work["checks"]} if second_run else work["avoidable"]).items():
            add_count(self.causes.setdefault(label, empty_count()), count)

    @property
    def avoidable(self) -> dict:
        total = empty_count()
        for count in self.causes.values():
            add_count(total, count)
        return total

    @property
    def share(self) -> float | None:
        """The avoidable part of the measured seconds."""
        return self.avoidable["seconds"] / self.checks["seconds"] if self.checks["seconds"] else None

    def document(self) -> dict:
        def rounded(count: dict) -> dict:
            return count | {"seconds": round(count["seconds"], 1)}

        return {"judged_runs": self.judged_runs, "not_judged_runs": self.not_judged_runs, "second_runs": self.second_runs, "share": self.share, "checks": rounded(self.checks),
                "avoidable": rounded(self.avoidable), "causes": {label: rounded(count) for label, count in sorted(self.causes.items())}}

    @property
    def text(self) -> str:
        not_judged = f"{self.not_judged_runs} run{'' if self.not_judged_runs == 1 else 's'} not judged"
        if not self.judged_runs:
            return not_judged if self.not_judged_runs else "n/a (0 runs)"

        def measured(count: dict) -> str:
            unmeasured = f", {count['unmeasured']} without a time" if count["unmeasured"] else ""
            return f"{count['checks']} in {count['seconds']:.0f}s{unmeasured}"

        def named(label: str) -> str:
            return f"{label} ({self.second_runs} run{'' if self.second_runs == 1 else 's'})" if label == SECOND_RUN_LABEL else label

        share = "n/a" if self.share is None else f"{self.share * 100:.1f}%"
        parts = [f"{share} of measured seconds ({measured(self.avoidable)}; all checks: {measured(self.checks)})",
                 *(f"{named(label)}: {measured(count)}" for label, count in sorted(self.causes.items()))]
        return "; ".join([*parts, not_judged] if self.not_judged_runs else parts)
