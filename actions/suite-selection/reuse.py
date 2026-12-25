"""The reuse key, the records of passed results and the result store of the suite selection.

The reuse key of a unit holds the content of its reads in the tested tree, its command, the versions its setups pin, the
runner label of its job, the content of every unrecorded input that selects it (``unrecorded.py``) and the shared CI
digests of its platform, tools and language steps. A key cannot tell an added ignore pattern from a removed one, so a
record holds the ignore rules that its passes ran under beside them.
``store`` writes the record of the passed results (``Record``) of a pull-request run or, with ``--default-branch``, of a
passed default-branch run, and ``store-recording`` adds the passes of a full recording to the latter. ``reused_passes``
is the one rule for what a run takes over from these two records, for the units of the suite selection and for the
pipeline's parts.
``landing_lookup.py`` asks GitHub which commit, run and digests count for a landing. ``suite_selection.py`` runs the
commands; ``docs/maintaining.md`` documents them.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from ignore_change import IgnoreState, parse_state
from landing_lookup import FAILED_JOB_CONCLUSIONS, FULL_SHA, HEX_DIGEST, Lookup, RecordError, parse_digests
from revisions import git
from suite_selection import module_name

if TYPE_CHECKING:
    from suite_selection import KeyedUnit

DIGEST_STEP = "Take the shared CI digests"  # the step of plan / suite-selection.yml that prints them
RECORD_VERSION = 3
# The artifact of a shard's passed list in the workflow of the suite jobs, or of the empty list with which a shard that
# runs again starts. A download gives each artifact a folder of its name, except when it finds only one.
ATTEMPT_LIST = re.compile(r"(?P<shard>.+)-attempt-(?P<attempt>[0-9]+)(?:-started)?")
UNLISTED_PREFIX = "unlisted:"  # starts the name under which a unit without a stored list stands in place of its key
# What starts the name of a check without a key: such a unit, a hygiene check or a language step.
NAME_PREFIXES = (UNLISTED_PREFIX, "hygiene:", "language:")


def fallback_notice(reason: str, detail: str) -> str:
    """GitHub Actions notice emitted whenever selection or lookup falls back to running more."""
    return f"::notice title=ci-fallback::{reason}: {detail}"


# --- the reuse key --------------------------------------------------------------------------------------------


def tree_entries(root: Path, revision: str = "HEAD") -> dict[str, str]:
    """Every tracked path of a revision with its mode and object id."""
    listing = git(root, "ls-tree", "-r", "-z", "--full-tree", revision)
    if listing.returncode != 0:
        raise RecordError(f"the tested tree {revision} could not be read: {listing.stderr.strip()}")
    entries = {}
    for item in listing.stdout.split("\0"):
        if item:
            meta, path = item.split("\t", 1)
            mode, _, object_id = meta.split(" ")
            entries[path] = f"{mode} {object_id}"
    return entries


def tree_id(root: Path, revision: str) -> str:
    found = git(root, "rev-parse", f"{revision}^{{tree}}")
    if found.returncode != 0:
        raise RecordError(f"the tree of {revision} could not be read: {found.stderr.strip()}")
    return found.stdout.strip()


def membership_names(membership: str, files: frozenset[str], matches) -> list[str]:
    """The names a directory membership or a glob membership pattern sees in a set of tracked files."""
    if any(character in membership for character in ("*", "?")):
        directories = {path[:index] for path in files for index, char in enumerate(path) if char == "/"}
        candidates = directories if membership.endswith("/") else set(files) | directories
        return sorted(path for path in candidates if matches(membership.rstrip("/"), path))
    prefix = "" if membership in ("", ".") else membership.strip("/") + "/"
    return sorted({path[len(prefix):].split("/", 1)[0] for path in files if path.startswith(prefix)})


def exists_in(path: str, kind: str, files: frozenset[str]) -> bool:
    """Whether ``path``, as ``ExistenceRead.path_on`` gives it, is in the tree as ``kind``."""
    file = path in files
    directory = path == "." or any(name.startswith(path + "/") for name in files)
    return file if kind == "file" else directory if kind == "directory" else file or directory


class Tree:
    """The tested tree, with each pattern's matching paths computed once."""

    def __init__(self, entries: dict[str, str], matches) -> None:
        self.entries = entries
        self.files = frozenset(entries)
        self.matches = matches
        self._matching: dict[str, tuple[str, ...]] = {}

    def matching(self, pattern: str) -> tuple[str, ...]:
        if pattern not in self._matching:
            self._matching[pattern] = tuple(path for path in sorted(self.entries) if self.matches(pattern, path))
        return self._matching[pattern]

    def reads(self, patterns, memberships, existence, lookups=(), *, system: str) -> dict:
        """The content of a unit's reads: the paths its patterns match with their objects, the names its memberships
        see, the value of its existence reads, and per directory in which it looks up modules the names that it looks
        up there with the names in it that carry one of them. ``lookups`` holds (directory, module names) pairs;
        ``system`` is the operating system of the unit's suite, which decides the path an existence read names."""
        files = sorted({path for pattern in patterns for path in self.matching(pattern)})
        return {"patterns": sorted(set(patterns)), "files": [[path, self.entries[path]] for path in files],
                "memberships": [[membership, membership_names(membership, self.files, self.matches)] for membership in sorted(set(memberships))],
                "existence": sorted([read.path, read.kind, exists_in(read.path_on(system), read.kind, self.files)] for read in set(existence)),
                "lookups": [[directory, sorted(names), [name for name in membership_names(directory, self.files, self.matches)
                                                         if module_name(name) in names]] for directory, names in sorted(lookups)]}

    def entry_files(self, entries) -> list:
        """The entry files of a unit with their objects; an entry file that the tested tree lacks has none."""
        return [[entry, self.entries.get(entry)] for entry in entries]


def content_digest(document: object) -> str:
    """The SHA-256 of a JSON document, independent of the order of its keys."""
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def unit_context(command, setups, versions: dict[str, str], label: str, shared_digests: dict[str, str] | None = None, *,
                 unrecorded: dict | None = None) -> str:
    """The part of the reuse key that the stored lists do not decide: the digest of the command, the versions the setups
    pin, the runner label, the shared CI digests of the platform, tools and language steps the unit uses, and the content
    of the unit's unrecorded inputs. ``store`` takes it from ``select`` to key a unit under the lists with applied
    additions."""
    return content_digest({"command": list(command or ()), "setups": {setup: versions.get(setup, "") for setup in setups},
                           "image": label, "digests": dict(sorted((shared_digests or {}).items())),
                           "unrecorded": unrecorded or {}})


def unit_key(reads: dict, context: str) -> str:
    """The reuse key: the content of the reads, as ``Tree.reads`` gives it, with the unit's context (``unit_context``)."""
    return content_digest({"reads": reads, "context": context})


def ignore_rules_document(ran_under: dict[int, IgnoreState]) -> list[dict]:
    """The ignore rules of runs, each state once with the runs that tested a tree with it."""
    runs: dict[IgnoreState, list[int]] = {}
    for run, state in sorted(ran_under.items()):
        runs.setdefault(state, []).append(run)
    return [state.document() | {"runs": numbers} for state, numbers in runs.items()]


def parse_ignore_rules(raw: object) -> dict[int, IgnoreState]:
    """The ignore rules by run that ``ignore_rules_document`` wrote."""
    ran_under = {}
    for item in raw if isinstance(raw, list) else [None]:
        state = parse_state(item)
        if state is None or not isinstance(item.get("runs"), list) or not all(type(run) is int for run in item["runs"]):
            raise RecordError("the ignore rules of the passed results have an invalid structure")
        ran_under.update(dict.fromkeys(item["runs"], state))
    return ran_under


@dataclass(frozen=True)
class Record:
    """The passed results of a pull request or of the default branch, as one run wrote them. Each pass names the run
    that earned it, also when a later run took it over."""

    version: int
    run_id: int
    commit: str  # the tested commit: the merge commit of a pull request, or the commit on the default branch
    tree: str
    digests: dict[str, str] | None
    passed: dict[str, int]  # by reuse key
    passed_on_tree: dict[str, int]  # by name: passes of checks without a key, valid only for this tree and these digests
    ran_under: dict[int, IgnoreState] = field(default_factory=dict)  # by run: the ignore rules of the tree that it tested

    def document(self) -> dict:
        return {
            "version": self.version,
            "run_id": self.run_id,
            "commit": self.commit,
            "tree": self.tree,
            "digests": self.digests,
            "passed": dict(sorted(self.passed.items())),
            "passed_on_tree": dict(sorted(self.passed_on_tree.items())),
            "ignore_rules": ignore_rules_document({run: state for run, state in self.ran_under.items() if run in self.passed.values()}),
        }

    def add_pass(self, name: str, run: int) -> None:
        """Add a pass under a reuse key, or under the name of a check without a key."""
        if HEX_DIGEST.fullmatch(name):
            self.passed[name] = run
        elif name.startswith(NAME_PREFIXES):
            self.passed_on_tree[name] = run
        else:
            raise RecordError(f"the pass {name!r} of run {run} has neither a reuse key nor the name of a check without one")

    def admitted(self, admits: Callable[[IgnoreState], bool]) -> Record:
        """This record with the passes by key whose ignore rules ``admits`` accepts; a pass without rules is not one of them."""
        accepted = {state: admits(state) for state in set(self.ran_under.values())}
        runs = {run for run, state in self.ran_under.items() if accepted[state]}
        return dataclasses.replace(self, passed={key: run for key, run in self.passed.items() if run in runs})

    def named_passes(self, tree: str, digests: dict[str, str] | None) -> dict[str, int]:
        """The passes by name, when a landing has exactly this record's tree and shared CI digests."""
        return self.passed_on_tree if tree == self.tree and digests is not None and digests == self.digests else {}

    def passes(self, tree: str, digests: dict[str, str] | None) -> dict[str, int]:
        """The passes that hold for a landing with ``tree`` and the shared CI ``digests``, by key or name."""
        return self.passed | self.named_passes(tree, digests)


def is_run_map(value: object) -> bool:
    return (isinstance(value, dict)
            and all(isinstance(k, str) and k and isinstance(v, int) and not isinstance(v, bool) for k, v in value.items()))


def read_record(path: Path) -> Record:
    """Read and validate the record of a pull request or of the default branch."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RecordError(f"{path} cannot be read: {error}") from error
    if not isinstance(raw, dict):
        raise RecordError(f"{path} must be a JSON object")
    version, run_id, commit, tree = (raw.get(name) for name in ("version", "run_id", "commit", "tree"))
    passed, passed_on_tree = raw.get("passed"), raw.get("passed_on_tree")
    if (version != RECORD_VERSION or isinstance(version, bool)
            or not isinstance(run_id, int) or isinstance(run_id, bool)
            or not isinstance(commit, str) or not FULL_SHA.fullmatch(commit)
            or not isinstance(tree, str) or not FULL_SHA.fullmatch(tree)
            or not is_run_map(passed) or not all(HEX_DIGEST.fullmatch(key) for key in passed)
            or not is_run_map(passed_on_tree) or any(HEX_DIGEST.fullmatch(name) for name in passed_on_tree)):
        raise RecordError(f"{path} has an invalid structure")
    digests = parse_digests(raw.get("digests")) if raw.get("digests") is not None else None
    return Record(version, run_id, commit, tree, digests, dict(passed), dict(passed_on_tree), parse_ignore_rules(raw.get("ignore_rules")))


def read_default_record(path: Path | None) -> tuple[Record | None, str | None, str]:
    """The default-branch record as ``(record, fallback_reason, detail)``. Never raises on a missing, evicted or
    unreadable record so callers always fall back to running more."""
    if path is None or not path.is_file():
        where = f" {path}" if path is not None else ""
        return None, "missing-default-branch-record", f"the default-branch record{where} is missing or evicted"
    try:
        return read_record(path), None, ""
    except RecordError as error:
        return None, "unreadable-default-branch-record", f"the default-branch record {error}"


def read_pr_record_safe(path: Path, found: Lookup | None = None) -> tuple[Record | None, str | None, str]:
    """The pull request's record as ``(record, fallback_reason, detail)``. A pull-request run restores it from its cache
    and may be the first one, without a record. A landing (``found``) reads the record of the run that tested it, which
    must be there and name that run and its commit."""
    if not path.is_file():
        if found is None or found.tested_run is None:
            return None, None, ""
        return None, "missing-pr-results", f"run {found.tested_run} of pull request #{found.pull_request} left no record of its passed results"
    try:
        record = read_record(path)
    except RecordError as error:
        return None, "unreadable-pr-results", f"the pull request's record {error}"
    if found is not None and (record.run_id, record.commit) != (found.tested_run, found.tested_merge):
        return None, "unreadable-pr-results", f"the pull request's record is of run {record.run_id} on {record.commit} and not of the run that tested the landing"
    return record, None, ""


class EarlierKey(NamedTuple):
    """The key that a check with the same inputs of its own has under other shared CI digests, and the digests that differ."""

    key: str
    moved: Collection[str]


@dataclass(frozen=True)
class OtherDigestPass:
    """A pass that a check would take over if the shared CI digests in ``moved`` had not moved since ``run`` earned it."""

    run: int
    moved: tuple[str, ...]

    def document(self) -> dict:
        return {"run": self.run, "digests": list(self.moved)}


class ReusedPasses(NamedTuple):
    """The passes that a run uses instead of running their checks, by key or name, each with the run that earned it."""

    taken_over: dict[str, int]  # of selected checks, which therefore do not run
    carried: dict[str, int]  # of checks that a landing does not select, for the new default-branch record
    other_digests: dict[str, OtherDigestPass]  # of selected checks that run; it decides nothing and is recorded for the Measurement


def reused_passes(root: Path, found: Lookup | None, selected: Collection[str], every: Collection[str], default: Record | None,
                  pull_request: Record | None, affected: Callable[[str, str], Collection[str]], digests: dict[str, str] | None,
                  *, re_run: bool, earlier_keys: Callable[[dict[str, str]], dict[str, EarlierKey]] | None = None) -> ReusedPasses:
    """What the ``selected`` checks take over from the two records and, on a landing (``found``), what the rest of
    ``every`` check carries on, each check by its key or name. A re-run and a landing without a last passed commit take
    over nothing. On a landing the newest run that a record names for a pass counts. While the landing base has not
    passed, no pass of the pull request stands for a check that the newer base can affect: ``affected`` gives the checks
    that the changes between two commits can affect. ``earlier_keys`` gives the keys of the checks under the digests of a
    record; with it, the result also names each pass that only a moved digest keeps a selected check from taking over."""
    tree = tree_id(root, found.head) if found is not None else ""
    newer_base = found is not None and not found.landing_base_passed and found.tested_base != found.landing_base
    blocked = affected(found.tested_base, found.landing_base) if newer_base and pull_request is not None else ()

    def valid(default: Record | None, pull_request: Record | None) -> dict[str, int]:
        if found is None:
            return (default.passed if default is not None else {}) | (pull_request.passed if pull_request is not None else {})
        passes = default.passes(tree, digests) if default is not None else {}
        for key, run in (pull_request.passes(tree, digests) if pull_request is not None else {}).items():
            if key not in blocked:
                passes[key] = max(run, passes.get(key, run))
        return passes

    passes = valid(default, pull_request)
    takes_over = not re_run and (found is None or found.last_passed is not None)
    taken_over = {key: passes[key] for key in selected if takes_over and key in passes}
    other_digests: dict[str, OtherDigestPass] = {}
    if takes_over and earlier_keys is not None and digests is not None and len(taken_over) < len(selected):
        moved: dict[tuple[str, int], tuple[str, ...]] = {}

        def rekeyed(record: Record | None) -> Record | None:
            """The record with each pass under the key that its check has now."""
            if record is None or record.digests is None or record.digests == digests:
                return None
            earlier = {key: then for key, then in earlier_keys(record.digests).items()
                       if then.moved and then.key in record.passed and key in selected and key not in taken_over}
            moved.update({(key, record.passed[then.key]): tuple(sorted(then.moved)) for key, then in earlier.items()})
            return dataclasses.replace(record, passed={key: record.passed[then.key] for key, then in earlier.items()}, passed_on_tree={})

        other_digests = {key: OtherDigestPass(run, moved[key, run]) for key, run in valid(rekeyed(default), rekeyed(pull_request)).items()}
    return ReusedPasses(taken_over, {key: passes[key] for key in every if found is not None and key in passes and key not in selected}, other_digests)


def has_failing_job(needs: dict) -> bool:
    """Whether any job in ``needs`` failed, was cancelled, or timed out."""
    return any(isinstance(job, dict) and job.get("result") in FAILED_JOB_CONCLUSIONS for job in needs.values())


# --- the store ------------------------------------------------------------------------------------------------


def read_checks(path: Path | None) -> dict[str, int]:
    """The passes of a run's checks other than its units, by key or name, each with the run that earned it."""
    if path is None:
        return {}
    try:
        checks = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RecordError(f"the passed checks {path} cannot be read: {error}") from error
    if not is_run_map(checks):
        raise RecordError(f"{path} must be a JSON object from each passed check to a run")
    return checks


def read_passed(directory: Path) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """The entry files that passed in a run's jobs, from every JSON file under the directory: those without additions,
    and those that ``recording.py keep`` marked with ``additions: true``. Of a shard whose lists several attempts of the
    run uploaded (``ATTEMPT_LIST``), only the newest attempt counts, also when it uploaded no more than its empty list."""
    passed, with_additions = set(), set()
    lists = [(path, ATTEMPT_LIST.fullmatch(path.parent.name)) for path in sorted(directory.rglob("*.json"))] if directory.is_dir() else []
    newest: dict[str, int] = {}
    for _, attempt in lists:
        if attempt:
            newest[attempt["shard"]] = max(int(attempt["attempt"]), newest.get(attempt["shard"], 0))
    for path in (path for path, attempt in lists if attempt is None or int(attempt["attempt"]) == newest[attempt["shard"]]):
        try:
            items = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as error:
            raise RecordError(f"the passed entry files {path} cannot be read: {error}") from error
        if not isinstance(items, list) or not all(isinstance(item, dict) and isinstance(item.get("suite"), str)
                                                  and isinstance(item.get("entry"), str) and isinstance(item.get("additions", False), bool)
                                                  for item in items):
            raise RecordError(f"{path} must be a list of objects with a suite and an entry, and optionally additions true")
        for item in items:
            (with_additions if item.get("additions") is True else passed).add((item["suite"], item["entry"]))
    return passed, with_additions


def selection_job_outputs(needs: dict, selection_job: str) -> dict | None:
    """The ``outputs`` dict of ``selection_job`` when it ran ``select`` to completion or had no suites to select, or None
    otherwise. Accepts a failed job whose ``plan`` output is non-empty and whose ``selection`` output is ``success`` or
    ``skipped``, so a failed light hygiene check in ``plan`` does not drop passed pull-request results;
    ``store_default_branch`` rejects any non-``success`` job before calling ``store``."""
    selection = needs.get(selection_job)
    if not isinstance(selection, dict):
        return None
    result = selection.get("result")
    outputs = selection.get("outputs") if isinstance(selection.get("outputs"), dict) else {}
    if result == "success":
        return outputs
    if result == "failure" and outputs.get("selection") in ("success", "skipped") and isinstance(outputs.get("plan"), str) and outputs.get("plan"):
        return outputs
    return None


def selection_outputs(needs: dict, selection_job: str) -> tuple[dict | None, dict | None]:
    """The outputs ``units`` and ``reused`` of the job that ran ``select``; None for both when it did not succeed
    (as ``selection_job_outputs`` says) or its outputs cannot be read."""
    outputs = selection_job_outputs(needs, selection_job)
    if outputs is None:
        return None, None
    try:
        units = json.loads(outputs.get("units") or "{}")
        reused = json.loads(outputs.get("reused") or "{}")
    except json.JSONDecodeError:
        return None, None
    if not isinstance(units, dict) or not isinstance(reused, dict):
        return None, None
    return units, reused


def reused_unit_outputs(needs: dict, selection_job: str) -> dict:
    """The output ``reused-units`` of the job that ran ``select``: each reused unit by its key with what ``store``
    needs to key it again under applied additions, or empty when absent or unreadable."""
    outputs = selection_job_outputs(needs, selection_job)
    if outputs is None:
        return {}
    try:
        reused_units = json.loads(outputs.get("reused-units") or "{}")
    except json.JSONDecodeError:
        return {}
    return reused_units if isinstance(reused_units, dict) else {}


def ignore_rules_output(needs: dict, selection_job: str, run_id: int) -> dict[int, IgnoreState]:
    """The ignore rules by run from the output ``ignore-rules`` of the job that ran ``select``: those of the passes it
    took over, and those of the tested tree for this run. Empty when the job gave none."""
    text = (selection_job_outputs(needs, selection_job) or {}).get("ignore-rules")
    if not text:
        return {}
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        raw = None
    tested = parse_state(raw.get("tested")) if isinstance(raw, dict) else None
    if tested is None:
        raise RecordError("the output ignore-rules of the selection has an invalid structure")
    return parse_ignore_rules(raw.get("taken_over")) | {run_id: tested}


def store(needs: dict, passed: set[tuple[str, str]], run_id: int, commit: str, tree: str, digests: dict[str, str] | None,
          selection_job: str = "select", *, checks: dict[str, int] | None = None,
          with_additions: set[tuple[str, str]] = frozenset(), applied: dict[str, str] | None = None) -> Record | None:
    """The record of a run that tested ``commit``: the results ``select`` took over, every unit that ran and passed with
    all its entry files, and the passes of the other ``checks`` by key or name, each with the run that earned it.
    ``selection_job`` names the job of the needs context that ran ``select``; returns None when
    ``selection_job_outputs`` does not accept it, so that nothing is stored. A job that failed or was cancelled, such as
    a shard that reached its time limit, costs the record only the units whose passes no job reports. A unit without a stored list
    passes only for this run's tree.

    In a run whose checks reported additions, ``with_additions`` holds the passed entry files that the additions name,
    and ``applied`` maps the key of each running or reused unit to its key under the suite list with every addition of
    the run applied. Every running unit all of whose entry files passed, with or without additions, is then also stored
    under that key, and a unit with additions only under it: the applied lists cover all that it read, and its own key
    does not. Every reused unit whose key is in ``applied`` is stored under its applied key as well, keeping the run id
    it originally passed in."""
    units, reused = selection_outputs(needs, selection_job)
    if units is None or reused is None:
        return None
    record = Record(RECORD_VERSION, run_id, commit, tree, digests, {}, {}, ignore_rules_output(needs, selection_job, run_id))
    for name, run in (checks or {}).items():
        record.add_pass(name, run)
    taken = {key: run for key, run in reused.items() if isinstance(run, int) and not isinstance(run, bool)}
    for key, run in taken.items():
        record.add_pass(key, run)
    if applied is not None:
        for key, run in taken.items():
            if key in applied:
                record.add_pass(applied[key], run)
    for key, unit in units.items():
        if not isinstance(unit, dict) or not unit.get("entries"):
            continue
        pairs = [(unit.get("suite"), entry) for entry in unit["entries"]]
        if all(pair in passed for pair in pairs):
            record.add_pass(key, run_id)
        if applied is not None and key in applied and all(pair in passed or pair in with_additions for pair in pairs):
            record.add_pass(applied[key], run_id)
    return record


def store_default_branch(needs: dict, passed: set[tuple[str, str]], run_id: int, commit: str, tree: str,
                         digests: dict[str, str] | None, selection_job: str = "plan", *,
                         checks: dict[str, int] | None = None) -> Record | None:
    """The default-branch record of a passed default-branch run, or None when any job failed or was cancelled."""
    selection = needs.get(selection_job)
    if not isinstance(selection, dict) or selection.get("result") != "success" or has_failing_job(needs):
        return None
    return (store(needs, passed, run_id, commit, tree, digests, selection_job, checks=checks)
            or Record(RECORD_VERSION, run_id, commit, tree, digests, {}, {}))


def read_recording(directory: Path) -> set[tuple[str, str]]:
    """The (suite, entry file) pairs that passed in a full recording with a clean recording check, from every
    ``full-recording.json`` under the directory: the entry file exited with 0 and read nothing outside its stored lists,
    and its recording is complete."""
    passed, other = set(), set()
    for path in sorted(directory.rglob("full-recording.json")):
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
            for item in entries:
                clean = item["exit_code"] == 0 and item.get("additions") is False and item.get("incomplete_recording") is None
                (passed if clean else other).add((item["suite"], item["entry"]))
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RecordError(f"the result of the full recording {path} cannot be read: {error!r}") from error
    return passed - other


def add_recording(record: Record, units: list[KeyedUnit], passed: set[tuple[str, str]], run_id: int, rules: IgnoreState) -> int:
    """Add to the default-branch record every one of ``units`` that it lacks and whose entry files all ``passed`` in the
    full recording ``run_id``, which ran under the ignore ``rules`` of the recorded tree, and return their number. The
    rest of the record stays that of the landing that wrote it, with each pass that this landing admitted under its own
    ignore rules. A unit without a stored list gets no pass: a recording has no list to check its reads against."""
    added = 0
    record.ran_under[run_id] = rules
    for unit in units:
        if not unit.unlisted and unit.key not in record.passed and all((unit.decision.suite, entry) in passed for entry in unit.entries):
            record.add_pass(unit.key, run_id)
            added += 1
    return added
