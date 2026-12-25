"""The inputs that shape a unit's run but that no recording sees: what a change to each selects, and what the reuse key holds.

A unit is a suite, or an entry file of a suite selected per entry file. This module keeps the unrecorded inputs per
entry file (``EntryUnit``): a suite selected as a whole runs when a change reaches any of its entry files, and its reuse
key holds the inputs of all of them. The unrecorded inputs of an entry file are the fields of its suite in the suite
list, its own appearance among the tracked files, the parts of the calling workflow and the workflows it calls that apply to the jobs running it, and the files of
the recording step. ``parts`` names the content of each such input per entry file on one side of a change: a revision of
the checkout, or its working tree. An entry file whose part differs between the two sides is selected; the reuse key
holds the parts of the tested tree.

- A suite job is a job that runs entry files under the selection. In the shared workflow of the suite jobs, and in a
  consumer's own validation workflow in that form, it is a Linux shard job or the Windows job; in a consumer's
  validation workflow that still gates its jobs per suite, it is a job whose gate names its suites or entry files.
  Every suite job records its entry files, so a job that uses the recording step is a suite job, apart from a job that
  runs ``select``, which loads the recording step only to take the shared digests; a test on the shared workflow shows
  that each of its jobs is one. A job whose condition, strategy or environment reads the ``shards`` output of ``select``
  runs every Linux entry file, one that reads its ``windows`` output every Windows entry file; any other suite job runs
  the units its gate names, or every unit without a gate. The shard job and the Windows job of the shared workflow read
  ``shards`` and ``windows`` as inputs of the called workflow and have no gate, so each of them runs every unit: a
  change to either job runs every suite. A repository reaches the shared workflow of the suite jobs in this walk only
  by local path, as the repository that holds the shared CI does; a consumer that calls the pipeline at ``v1`` learns of
  a change to it from the digest of the shared recording step.
- The jobs above a suite job are the jobs it needs, directly or through other jobs, other than the jobs that only run
  ``select`` (through the suite-selection workflow, or a step that runs ``select`` of the suite selection), and the
  caller job of the workflow that holds it, with the jobs above that caller. A job that calls a workflow which runs
  ``select`` and also reaches suite jobs, as the caller job of the pipeline does, is above those suite jobs.
- A step of a suite job with a suite or entry-file gate belongs to the units of its gate, one whose condition names setups
  to the entry files of the job that state any of them, one whose condition requires a tool of the job to the entry files
  whose setups name that tool, and one whose condition names a language step to that language step. A step after the last step that runs entry files and that uses no recording step only stores or reports results
  and belongs to no unit. Every other step, and the job's other keys, belong to every unit of the job.
- ``permissions``, ``env`` and ``defaults`` of a workflow that holds suite jobs belong to every unit of its suite jobs,
  and ``permissions`` of the calling workflow to every unit it reaches. ``on``, ``concurrency``, names and comments
  belong to no unit.
- The tracked files of a local recording step's folder and the modules it loads when it runs belong to every unit of the
  jobs that use it, a file of one platform's recording only to that platform's entry files, and a file that decides no
  result to none (``recording_modules.platform_files``).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import ci_definition
import recording_modules
from reuse import content_digest
from suite_list import OPERATING_SYSTEMS

SELECTION_WORKFLOW = "suite-selection.yml"
SELECT_COMMAND = re.compile(r"suite_selection\.py\"?\s+select\b")
RECORDING_ACTION = "actions/recording"
SELECTION_TOOL = Path(__file__).resolve().parent.name
ENTRY_STEP = re.compile(r"\bexec\b[^\n]*--entry\b")
SETUP_TERM = re.compile(
    r"contains\(\s*(?:[A-Za-z_][\w.-]*\.(?:setups|pinned)|fromJSON\(\s*[\w.-]*(?:setups|pinned)[\w.-]*\s*\)|fromJSON\(\s*[\w.-]+\s*\)\.(?:setups|pinned))\s*,\s*'([^']+)'\s*\)",
    re.IGNORECASE,
)
SHARDS_OUTPUT = re.compile(r"\.outputs\.shards\b")
WINDOWS_OUTPUT = re.compile(r"\.outputs\.windows\b")


class EntryFile(NamedTuple):
    """An entry file of a suite, the same on both sides of a change."""

    suite: str
    entry: str


@dataclass(frozen=True)
class EntryUnit:
    """An entry file with what the workflow reads of it on one side: its suite's operating system, its setups and the
    tools that the suite job installs for them."""

    file: EntryFile
    os: str
    setups: tuple[str, ...]
    tools: tuple[str, ...]


class Cause(NamedTuple):
    """Why a change selects an entry file: the changed file and the reason."""

    file: str
    reason: str


@dataclass(frozen=True)
class Part:
    """The content of one unrecorded input, with the files that hold it."""

    files: tuple[str, ...]
    digest: str


@dataclass
class Parts:
    """The parts of one side per entry file, and per language step the parts of the steps that name it."""

    entries: dict[EntryFile, dict[str, Part]] = field(default_factory=dict)
    languages: dict[str, dict[str, Part]] = field(default_factory=dict)


class Side:
    """One side of a change: a revision of the checkout, or its working tree when ``revision`` is None."""

    def __init__(self, root: Path, revision: str | None, tracked: frozenset[str]) -> None:
        self.root = root
        self.revision = revision
        self.tracked = tracked
        self._data: dict[str, bytes | None] = {}

    def data(self, path: str) -> bytes | None:
        if path not in self._data:
            if self.revision is None:
                target = self.root / path
                self._data[path] = target.read_bytes() if target.is_file() else None
            else:
                shown = subprocess.run(["git", "-C", str(self.root), "show", f"{self.revision}:{path}"], capture_output=True, check=False)
                self._data[path] = shown.stdout if shown.returncode == 0 else None
        return self._data[path]

    def text(self, path: str) -> str | None:
        data = self.data(path)
        return data.decode("utf-8", errors="replace") if data is not None else None

    def tracked_text(self, path: str) -> str | None:
        return self.text(path) if path in self.tracked else None


def entry_units(suite_list) -> list[EntryUnit]:
    """Every entry file of a resolved suite list with its suite's operating system, its setups and their tools."""
    return [EntryUnit(EntryFile(suite.name, entry), suite.os, suite.setups_of(entry), suite_list.tools_of(suite.setups_of(entry)))
            for suite in suite_list.suites for entry in suite.entries]


# --- the suite list ------------------------------------------------------------------------------------------


def suite_fields(suite) -> dict:
    """The fields of a suite whose change runs every entry file of the suite."""
    return {"command": suite.command, "setups": suite.setups, "os": suite.os, "entry_selection": suite.entry_selection}


def stored_reads(suite, entry: str) -> tuple[set, set, set, set]:
    """The content patterns, directory memberships, existence reads and lookup directories of an entry file, extra reads
    included."""
    return set(suite.patterns_of(entry)), set(suite.memberships_of(entry)), set(suite.existence_reads_of(entry)), set(suite.lookup_directories_of(entry))


def removed_lookups(previous, current, old, suite, entry: str) -> bool:
    """Whether the change removes a module lookup of a directory in which the entry file looks up modules."""
    return any(set(previous.unit_lookups_in(old, entry, directory)) - set(current.unit_lookups_in(suite, entry, directory))
               for directory in old.lookup_directories_of(entry))


def suite_list_changes(previous, current, list_path: str) -> dict[EntryFile, str]:
    """The entry files that a change of the suite list selects, with the reason: every entry file of a suite whose
    command, setups, operating system or selection per entry file changed, or the job of whose operating system changed;
    an entry file that the change adds, whose own setups it changes, or the definition of one of whose setups it changes; and an entry file from whose lists, or from whose suite's lists, the change removes a read,
    a module lookup of a directory in which it looks up modules included."""
    before = {suite.name: suite for suite in previous.suites}
    selected: dict[EntryFile, str] = {}
    if set(previous.always) - set(current.always):
        for suite in current.suites:
            selected.update({EntryFile(suite.name, entry): f"`{list_path}` removes patterns from `always`" for entry in suite.entries})
        return selected
    for suite in current.suites:
        old = before.get(suite.name)
        if old is None:
            selected.update({EntryFile(suite.name, entry): f"the suite is new in `{list_path}`" for entry in suite.entries})
            continue
        if suite_fields(old) != suite_fields(suite):
            selected.update({EntryFile(suite.name, entry): f"its command, setups, operating system or selection per entry file in `{list_path}` changed"
                             for entry in suite.entries})
            continue
        if previous.job(suite.os) != current.job(suite.os):
            selected.update({EntryFile(suite.name, entry): f"the job of its operating system in `{list_path}` changed" for entry in suite.entries})
            continue
        for entry in suite.entries:
            setup = next((name for name in suite.setups_of(entry) if previous.setups_by_name.get(name) != current.setups_by_name.get(name)), None)
            if setup is not None:
                selected[EntryFile(suite.name, entry)] = f"the setup `{setup}` in `{list_path}` changed"
            elif entry not in old.entries:
                selected[EntryFile(suite.name, entry)] = f"`{entry}` is new in `{list_path}`"
            elif dict(old.entry_setups).get(entry, ()) != dict(suite.entry_setups).get(entry, ()):
                selected[EntryFile(suite.name, entry)] = f"the setups of `{entry}` in `{list_path}` changed"
            elif old.paths is not None and suite.paths is not None and (any(
                    before_reads - now_reads for before_reads, now_reads in zip(stored_reads(old, entry), stored_reads(suite, entry)))
                    or removed_lookups(previous, current, old, suite, entry)):
                holder = f"`{entry}`" if suite.entry_selection else "the suite"
                selected[EntryFile(suite.name, entry)] = f"`{list_path}` removes reads from the lists of {holder}"
    return selected


def added_entry_files(current, before: frozenset[str], now: frozenset[str]) -> dict[EntryFile, Cause]:
    """The entry files that the change adds as tracked files, each with its cause: an entry file of the resolved suite
    list that the tracked files after the change hold and those before it lack. A file that a pattern of ``entries``
    starts to match is new this way without a change of the suite list."""
    return {unit.file: Cause(unit.file.entry, f"`{unit.file.entry}` is a new entry file")
            for unit in entry_units(current) if unit.file.entry in now and unit.file.entry not in before}


# --- the workflows -------------------------------------------------------------------------------------------


def uses_path(value: object) -> str:
    """The path of a ``uses`` value without its ref and, for a local reference, without its prefix."""
    text = str(value or "").split("@", 1)[0].strip()
    for prefix in ci_definition.LOCAL_PREFIXES:
        if text.startswith(prefix):
            return ci_definition.repository_path(text[len(prefix):]) or ""
    return text


def is_local(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ci_definition.LOCAL_PREFIXES)


def uses_recording(step: object) -> bool:
    return isinstance(step, dict) and uses_path(step.get("uses")).endswith(RECORDING_ACTION)


def _safe_narrow_terms(condition: str, pattern: re.Pattern[str]) -> frozenset[str] | None:
    """Extract narrowed names from ``condition`` only when the condition is not negated or disjoined with an
    unevaluable branch; otherwise return None so the step falls back to selecting more."""
    if not pattern.search(condition):
        return None
    # A negated match or an OR branch that does not match the pattern can run outside the named set.
    if re.search(r"!\s*" + pattern.pattern, condition, re.IGNORECASE):
        return None
    if "||" in condition:
        branches = [branch.strip() for branch in condition.split("||")]
        if not all(pattern.search(branch) and not re.search(r"!\s*" + pattern.pattern, branch, re.IGNORECASE) for branch in branches):
            return None
    return frozenset(pattern.findall(condition))


def step_role(step: dict, index: int, last_entry_step: int) -> tuple[str, frozenset[str] | ci_definition.Gate | None]:
    """What a step of a suite job belongs to: ``gate`` (its suite or entry-file gate), ``setups`` (the setups its
    condition names), ``tools`` (the tools its condition requires), ``language`` (the language steps its condition
    names), ``result`` (a step after the entry files that only stores or reports results) or ``job`` (every unit of the
    job)."""
    condition = ci_definition.condition_text(step)
    try:
        gate = ci_definition.condition_gate(condition)
    except ci_definition.WorkflowReadError:
        return "job", None
    if gate.suites:
        return "gate", gate
    if tools := ci_definition.required_names(condition, ci_definition.TOOL_TERM):
        return "tools", tools
    if setups := _safe_narrow_terms(condition, SETUP_TERM):
        return "setups", setups
    if languages := _safe_narrow_terms(condition, ci_definition.LANGUAGE_TERM):
        return "language", languages
    if index > last_entry_step and not uses_recording(step):
        return "result", None
    return "job", None


def suite_job_roles(job: dict) -> list[tuple[str, frozenset[str] | ci_definition.Gate | None]]:
    """The role of each step of a suite job, in step order."""
    steps = job.get("steps") if isinstance(job.get("steps"), list) else []
    entry_steps = [index for index, step in enumerate(steps) if isinstance(step, dict) and ENTRY_STEP.search(str(step.get("run") or ""))]
    last = entry_steps[-1] if entry_steps else len(steps)
    return [step_role(step if isinstance(step, dict) else {}, index, last) for index, step in enumerate(steps)]


def is_suite_job(job: object) -> bool:
    """Whether a job runs entry files under the recording: it uses the recording step and runs no ``select``, whose job
    loads the recording step only to take the shared digests."""
    return (isinstance(job, dict) and isinstance(job.get("steps"), list) and any(uses_recording(step) for step in job["steps"])
            and not runs_select(job))


def runs_select(job: object) -> bool:
    """Whether a step of the job runs ``select`` of the suite selection."""
    steps = job.get("steps") if isinstance(job, dict) else None
    return isinstance(steps, list) and any(isinstance(step, dict) and SELECT_COMMAND.search(str(step.get("run") or "")) for step in steps)


def in_gate(gate: ci_definition.Gate, unit: EntryUnit) -> bool:
    if unit.file.suite not in gate.suites:
        return False
    restricted = dict(gate.entries).get(unit.file.suite)
    return restricted is None or unit.file.entry in restricted


def job_units(job: dict, units: list[EntryUnit]) -> list[EntryUnit]:
    """The entry files a suite job runs: every Linux or Windows entry file for a job driven by the ``shards`` or
    ``windows`` output, otherwise those of the units its gate names, or every entry file for a job without a gate."""
    driven = json.dumps({key: value for key, value in job.items() if key in ("if", "strategy", "env")})
    if SHARDS_OUTPUT.search(driven):
        return [unit for unit in units if unit.os == "linux"]
    if WINDOWS_OUTPUT.search(driven):
        return [unit for unit in units if unit.os == "windows"]
    try:
        gate = ci_definition.condition_gate(job.get("if"))
    except ci_definition.WorkflowReadError:
        return list(units)
    if not gate.suites:
        return list(units)
    return [unit for unit in units if in_gate(gate, unit)]


def job_needs(job: object) -> list[str]:
    value = job.get("needs") if isinstance(job, dict) else None
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("[") and text.endswith("]"):
            return [item.strip().strip("'\"") for item in text[1:-1].split(",") if item.strip()]
        return [text]
    return [str(item) for item in value] if isinstance(value, list) else []


def needed_jobs(name: str, needs: dict[str, set[str]]) -> set[str]:
    """The jobs that a job needs, directly or through other jobs."""
    found: set[str] = set()
    pending = list(needs.get(name, ()))
    while pending:
        other = pending.pop()
        if other not in found:
            found.add(other)
            pending.extend(needs.get(other, ()))
    return found


class CanonicalForms:
    """The canonical form of jobs and steps on one side: without names and without the comments of their scripts, with
    the document of each local action a step uses beside its reference. The recording step stands for itself, as its
    files are parts of their own."""

    def __init__(self, side: Side) -> None:
        self.side = side

    def of(self, node: object) -> tuple[object, frozenset[str]]:
        """The canonical form of a node and the local action and referenced files it reads."""
        files: set[str] = set()
        canonical = self._canonical(node, frozenset(), files)
        referenced = self._referenced_files(node, files)
        if referenced and isinstance(canonical, dict):
            canonical = {**canonical, "referenced-files": referenced}
        return canonical, frozenset(files)

    def _referenced_files(self, node: object, files: set[str]) -> dict[str, str]:
        """Hash tracked files referenced in ``run``, ``with`` and ``working-directory`` of ``node`` (excluding recording files)."""
        digests: dict[str, str] = {}
        try:
            refs = ci_definition._references(node)
        except ci_definition.WorkflowReadError:
            return digests
        for kind, value, _gate, directory in refs:
            if kind == "uses":
                continue
            for token in ci_definition._tokens(value, script=kind == "run"):
                relative = ci_definition.repository_path(token, directory if kind == "run" else "")
                if relative is None or relative not in self.side.tracked:
                    continue
                if relative.startswith(RECORDING_ACTION + "/"):
                    continue
                if relative not in digests:
                    digests[relative] = hashlib.sha256(self.side.data(relative) or b"").hexdigest()
                    files.add(relative)
        return digests

    def _canonical(self, node: object, seen: frozenset[str], files: set[str]) -> object:
        if isinstance(node, list):
            return [self._canonical(item, seen, files) for item in node]
        if not isinstance(node, dict):
            return node
        result = {}
        for key, value in node.items():
            if key == "name" and isinstance(value, str):
                continue
            if key == "run" and isinstance(value, str):
                result[key] = ci_definition.without_comments(value)
            elif (key == "uses" and is_local(value) and not uses_path(value).endswith(ci_definition.WORKFLOW_SUFFIXES)
                  and not uses_path(value).endswith(RECORDING_ACTION)):
                result[key] = value
                result["uses-document"] = self._action(value, seen, files)
            else:
                result[key] = self._canonical(value, seen, files)
        return result

    def _action(self, value: str, seen: frozenset[str], files: set[str]) -> object:
        """The document of a local action, with the documents of the local actions its steps use."""
        folder = uses_path(value)
        file = next((f"{folder}/{name}" for name in ci_definition.ACTION_FILES if f"{folder}/{name}" in self.side.tracked), None)
        text = self.side.text(file) if file is not None else None
        if text is None or folder in seen:
            return None
        files.add(file)
        try:
            document = ci_definition.read_yaml(text, file)
        except ci_definition.WorkflowReadError:
            return text
        return self._canonical(document, seen | {folder}, files)


class PartsCollection:
    """The parts of every entry file as a walk over the workflows finds them."""

    def __init__(self, units: list[EntryUnit]) -> None:
        self.parts = Parts({unit.file: {} for unit in units})
        self.steps: dict[EntryFile | str, dict[str, dict[str, list[str]]]] = {}  # per entry file or language step, workflow and job
        self.step_files: dict[EntryFile | str, set[str]] = {}
        self.recording_units: dict[str, list[EntryUnit]] = {}  # per folder of a local recording step

    def add(self, units, label: str, files, content: object) -> None:
        part = Part(tuple(sorted(files)), content_digest(content))
        for unit in units:
            self.parts.entries[unit.file][label] = part

    def add_step(self, holder: EntryFile | str, workflow: str, job: str, content: object, files) -> None:
        """A step of a job that belongs to an entry file, or to a language step by its name."""
        self.steps.setdefault(holder, {}).setdefault(workflow, {}).setdefault(job, []).append(content_digest(content))
        self.step_files.setdefault(holder, {workflow}).update(files)

    def finish(self) -> Parts:
        for holder, workflows in self.steps.items():
            for workflow, jobs in workflows.items():
                part = Part(tuple(sorted(self.step_files[holder])), content_digest(jobs))
                target = self.parts.entries[holder] if isinstance(holder, EntryFile) else self.parts.languages.setdefault(holder, {})
                target[f"its step in `{workflow}`"] = part
        return self.parts


class WorkflowWalk:
    """A walk from the calling workflow over the jobs of the workflows it calls, adding each part to the entry files it
    applies to."""

    def __init__(self, side: Side, units: list[EntryUnit], collection: PartsCollection) -> None:
        self.side = side
        self.units = units
        self.collection = collection
        self.forms = CanonicalForms(side)

    def workflow(self, path: str, above: list[tuple[str, object, frozenset[str]]], calling: tuple[str, ...] = ()) -> list[EntryUnit]:
        """Add the parts of a workflow and of the workflows its jobs call, and return the entry files of its suite jobs.
        A workflow that ``calling``, the chain of workflows that led to it, already holds adds nothing."""
        text = self.side.text(path)
        if text is None or path in calling:
            return []
        try:
            document = ci_definition.read_yaml(text, path)
            jobs = document.get("jobs") if isinstance(document, dict) else None
            if not isinstance(jobs, dict):
                return []
            return self._jobs(path, document, jobs, above, calling + (path,))
        except ci_definition.WorkflowReadError:
            return []

    def selection_job(self, job: object) -> bool:
        """Whether a job only runs ``select``: it calls the suite-selection workflow, it runs ``select`` in a step, or a
        local workflow it calls runs ``select`` in a step and reaches no suite job. A job that calls a workflow with
        suite jobs, such as the caller job of the pipeline, is above those suite jobs."""
        if not isinstance(job, dict):
            return False
        called = uses_path(job.get("uses"))
        if PurePosixPath(called).name == SELECTION_WORKFLOW or runs_select(job):
            return True
        if not is_local(job.get("uses")) or not called.endswith(ci_definition.WORKFLOW_SUFFIXES):
            return False
        jobs = self._jobs_of(called)
        return any(runs_select(other) for other in jobs.values()) and not self.reaches_suite_job(called)

    def _jobs_of(self, path: str) -> dict:
        """The jobs of a workflow on this side; none when it cannot be read."""
        try:
            document = ci_definition.read_yaml(self.side.text(path) or "", path)
        except ci_definition.WorkflowReadError:
            return {}
        jobs = document.get("jobs") if isinstance(document, dict) else None
        return jobs if isinstance(jobs, dict) else {}

    def reaches_suite_job(self, path: str, seen: frozenset[str] = frozenset()) -> bool:
        """Whether a workflow holds a suite job, itself or in a local workflow that one of its jobs calls."""
        if path in seen:
            return False
        for job in self._jobs_of(path).values():
            if is_suite_job(job):
                return True
            called = uses_path(job.get("uses")) if isinstance(job, dict) else ""
            if isinstance(job, dict) and is_local(job.get("uses")) and called.endswith(ci_definition.WORKFLOW_SUFFIXES) \
                    and self.reaches_suite_job(called, seen | {path}):
                return True
        return False

    def _job_part(self, path: str, name: str, job: object) -> tuple[str, object, frozenset[str]]:
        content, files = self.forms.of(job)
        return f"the job `{name}` of `{path}`", content, files | {path}

    def _jobs(self, path: str, document: dict, jobs: dict, above: list[tuple[str, object, frozenset[str]]],
              calling: tuple[str, ...]) -> list[EntryUnit]:
        units_by_job: dict[str, list[EntryUnit]] = {name: job_units(job, self.units) for name, job in jobs.items() if is_suite_job(job)}
        needs = {name: set(job_needs(job)) for name, job in jobs.items()}
        jobs_above = {name: [other for other in sorted(needed_jobs(name, needs)) if other in jobs and not self.selection_job(jobs[other])]
                      for name in jobs}
        # A job that calls another workflow is above that workflow's suite jobs, with the jobs above it.
        for name, job in jobs.items():
            if isinstance(job, dict) and is_local(job.get("uses")) and not self.selection_job(job):
                called = uses_path(job.get("uses"))
                if called.endswith(ci_definition.WORKFLOW_SUFFIXES):
                    chain = above + [self._job_part(path, name, job)] + [self._job_part(path, other, jobs[other]) for other in jobs_above[name]]
                    units_by_job[name] = units_by_job.get(name, []) + self.workflow(called, chain, calling)
        suite_units: set[EntryUnit] = set()
        for name, job in jobs.items():
            if not is_suite_job(job):
                continue
            units = units_by_job[name]
            suite_units.update(units)
            for label, content, files in above + [self._job_part(path, other, jobs[other]) for other in jobs_above[name]]:
                self.collection.add(units, label, files, content)
            content, files = self.forms.of({key: value for key, value in job.items() if key != "steps"})
            self.collection.add(units, f"the job `{name}` of `{path}`", files | {path}, content)
            self._steps(path, name, job, units)
            folder = next((uses_path(step.get("uses")) for step in job["steps"] if uses_recording(step) and is_local(step.get("uses"))), None)
            if folder is not None:
                self.collection.recording_units.setdefault(folder, []).extend(units)
        reached = sorted({unit for units in units_by_job.values() for unit in units}, key=lambda unit: unit.file)
        for key in ("permissions", "env", "defaults") if reached else ():
            self.collection.add(reached, f"`{key}` of `{path}`", {path}, document.get(key))
        return reached

    def _steps(self, path: str, name: str, job: dict, units: list[EntryUnit]) -> None:
        for step, (role, value) in zip(job["steps"], suite_job_roles(job)):
            content, files = self.forms.of(step)
            if role == "language":
                for language in value:
                    self.collection.add_step(language, path, name, content, files)
                continue
            if role == "gate":
                covered = [unit for unit in self.units if in_gate(value, unit)]
            elif role == "setups":
                covered = [unit for unit in units if set(unit.setups) & value]
            elif role == "tools":
                covered = [unit for unit in units if set(unit.tools) & value]
            else:
                covered = [] if role == "result" else units
            for unit in covered:
                self.collection.add_step(unit.file, path, name, content, files)


def recording_files(side: Side, folder: str, platform: str) -> list[str]:
    """The tracked files that shape the results of ``platform`` in a repository that holds the recording step itself."""
    search = [str(PurePosixPath(folder).parent / SELECTION_TOOL), folder]
    return recording_modules.platform_files(folder, side.tracked, side.tracked_text, search, platform)


def parts(side: Side, workflow: str, units: list[EntryUnit]) -> Parts:
    """The unrecorded parts of every entry file on one side, from the calling workflow and the workflows it calls."""
    collection = PartsCollection(units)
    reached = WorkflowWalk(side, units, collection).workflow(workflow, [])
    try:
        caller = ci_definition.read_yaml(side.text(workflow) or "", workflow)
    except ci_definition.WorkflowReadError:
        caller = None
    if isinstance(caller, dict):
        for key in ("permissions", "env", "defaults"):
            collection.add(reached, f"`{key}` of `{workflow}`", {workflow}, caller.get(key))
    for folder, units_of_folder in collection.recording_units.items():
        for platform in OPERATING_SYSTEMS:
            of_platform = [unit for unit in units_of_folder if unit.os == platform]
            for file in recording_files(side, folder, platform) if of_platform else ():
                collection.add(of_platform, f"the recording step's file `{file}`", {file}, hashlib.sha256(side.data(file) or b"").hexdigest())
    return collection.finish()


def changes(previous: Parts, current: Parts, changed: set[str]) -> tuple[dict[EntryFile, Cause], set[str]]:
    """The entry files whose parts differ between the two sides, each with its cause, and the language steps whose steps
    differ; a part counts only when one of its files is among the changed files."""
    def difference(before: dict[str, Part], now: dict[str, Part]) -> Cause | None:
        for label in list(now) + [label for label in before if label not in now]:
            if before.get(label) == now.get(label):
                continue
            files = set((before.get(label) or now[label]).files) | set((now.get(label) or before[label]).files)
            file = next((file for file in sorted(files) if file in changed), None)
            if file is not None:
                return Cause(file, f"{label} changed")
        return None

    selected: dict[EntryFile, Cause] = {}
    for entry_file, now in current.entries.items():
        cause = difference(previous.entries.get(entry_file, {}), now)
        if cause is not None:
            selected[entry_file] = cause
    started = {language for language in set(current.languages) | set(previous.languages)
               if difference(previous.languages.get(language, {}), current.languages.get(language, {})) is not None}
    return selected, started


def unit_content(current: Parts, suite, entries) -> dict:
    """What the reuse key holds of a unit's unrecorded inputs: its suite's fields and the parts of its entry files."""
    return {"suite": suite_fields(suite) | {"entry_setups": {entry: list(dict(suite.entry_setups).get(entry, ())) for entry in entries}},
            "parts": {entry: {label: part.digest for label, part in sorted(current.entries.get(EntryFile(suite.name, entry), {}).items())}
                      for entry in entries}}
