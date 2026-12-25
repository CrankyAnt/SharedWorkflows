#!/usr/bin/env python3
"""Take the shared CI digests, or check that they still equal the ones that the plan of the run took.

A shared digest is the SHA-256 over the parts of the shared CI that one kind of check uses, so that a move of ``v1``
reruns only the checks whose digest it moves. This program holds the one registration of what each digest covers:

- ``platform:<system>``: the files that run or check an entry file on that system (``recording_modules.platform_files``)
  and its job in the workflow of the suite jobs, without the steps that belong to one tool or to a language step.
- ``tool:<name>``: the steps of the suite jobs that install the tool, and what a verified download of it installs: the
  version and the SHA-256 sums of its pin. The installer's code is no part of it, as a verified download has the same
  content whichever code fetched it.
- ``pin:node``: the version of the pinned Node.js, which has no verified download. ``tool:node`` leaves it out, because a
  setup that names its own version of Node.js runs the same install steps.
- ``language:<name>``: the files, the tools and the suite job's steps of a shared language step.
- ``part:<name>``: the files that a pipeline part's job runs, its time limit and its job in the pipeline workflow.
- ``hygiene:<name>``: the scripts and the pins of a hygiene check, and the shared steps, the pipeline job or the pipeline
  step that runs it. For a check that a setting of the configuration file lets leave files out, also the programs and the
  schema that read that setting.

It decides no check's result, so no platform digest covers it. A suite job runs it with ``--expect`` before anything
else, because ``v1`` may move during a run. "A move of v1 in a consumer" in ``docs/maintaining.md`` states who reads the
digests.

    python3 digests.py [--expect <digests>] [--github-output <file>]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Collection
from pathlib import Path

SHARED_FOLDER = Path(__file__).resolve().parent.parent  # the folder of the shared CI's parts, in a checkout or a fetched action
SUITE_SELECTION = SHARED_FOLDER / "suite-selection"
sys.path.insert(0, str(SUITE_SELECTION))

import ci_definition  # noqa: E402
import recording_modules  # noqa: E402
from suite_list import OPERATING_SYSTEMS  # noqa: E402

RECORDING = Path(__file__).resolve().parent
WORKFLOWS = SHARED_FOLDER.parent / ".github" / "workflows"
SUITE_JOBS = WORKFLOWS / "suite-jobs.yml"  # the shared workflow that runs the entry files
PIPELINE_WORKFLOW = WORKFLOWS / "pipeline.yml"
TIMEOUTS_FILE = SHARED_FOLDER / "pipeline" / "timeouts.json"
HYGIENE_FOLDER = SHARED_FOLDER / "repository-hygiene"
PINS_FILE = HYGIENE_FOLDER / "pins.json"
TOOL_INSTALLER_FILES = (HYGIENE_FOLDER / "install_tools.py", HYGIENE_FOLDER / "pins.py")
LANGUAGE_STEP_FOLDERS = {"python": SHARED_FOLDER / "python-language-step"}
LANGUAGE_STEP_PYTHON_TOOLS = {"python": ("ruff", "mypy")}
# What a verified download installs: of a release asset per platform the archive's sum and the program taken from it, of
# a Python tool the locked packages and those that build them.
RELEASE_CONTENT = ("sha256", "binary", "binary-sha256")
PYTHON_CONTENT = ("version", "build", "packages")
# The shared folders whose files each pipeline part's job runs, apart from the consumer kit, which no job runs.
PART_DIGEST_FOLDERS: dict[str, tuple[Path, ...]] = {
    "custom": (),
    "dotnet-build": (SHARED_FOLDER / "dotnet-build",),
    "dotnet-test": (SHARED_FOLDER / "dotnet-test",),
    "dotnet-verify": (SHARED_FOLDER / "dotnet-verify",),
    "fs25-verify": (SHARED_FOLDER / "fs25-verify",),
    "node-test": (SHARED_FOLDER / "node-test",),
    "powershell-test": (SHARED_FOLDER / "powershell-test",),
    "python-test": (SHARED_FOLDER / "python-tests",),
    "python-verify": (SHARED_FOLDER / "python-tests",),
}
PART_DIGEST_FILES: dict[str, tuple[Path, ...]] = {
    "custom": (SHARED_FOLDER / "pipeline" / "schema" / "v1" / "setups.json",),
    "dotnet-build": (SHARED_FOLDER / "dotnet-test" / "msbuild.py",),
    "fs25-verify": (HYGIENE_FOLDER / "action.yml",),
}
PART_EXCLUDED_FOLDERS = ("consumer-kit",)
# Each hygiene check's scripts, tool pins and place in the pipeline workflow: a light check is one step of ``plan``. The
# checks that install a tool are the steps of one action, which the job ``repository-hygiene`` or a step of ``plan`` runs.
HYGIENE_CHECKS_ACTION = SHARED_FOLDER / "hygiene-checks" / "action.yml"
HYGIENE_CHECKS_WORKFLOW = (("job", "repository-hygiene"), ("plan-step", "hygiene-checks"))
HYGIENE_DIGEST_SCRIPTS: dict[str, tuple[str, ...]] = {
    "actionlint": ("hygiene.py", "install_tools.py", "pins.py"),
    "zizmor": ("hygiene.py", "install_tools.py", "pins.py"),
    "zizmor-policy": ("zizmor-policy.yml",),
    "packages": ("hygiene.py", "dependabot_coverage.py", "package-ecosystems.json"),
    "markdown": ("hygiene.py", "link_check.py"),
    "reuse": ("hygiene.py", "install_tools.py", "pins.py"),
}
# The checks that leave out what a list setting of the configuration file names. ``plan.py setting`` reads that list and
# gives none when the file does not match the schema, so its programs and the schema decide what the check reads.
CONFIGURED_HYGIENE_CHECKS = ("packages", "markdown")
SETTING_PROGRAMS = (*(SHARED_FOLDER / "pipeline" / name for name in ("plan.py", "local_submission.py")),
                    SUITE_SELECTION / "causes.py", HYGIENE_FOLDER / "dependabot_coverage.py")
SETTING_SCHEMAS = SHARED_FOLDER / "pipeline" / "schema"
HYGIENE_DIGEST_PINS: dict[str, tuple[tuple[str, str], ...]] = {
    "actionlint": (("tools", "actionlint"), ("tools", "shellcheck")),
    "zizmor": (("tools", "zizmor"),),
    "reuse": (("python", "reuse"),),
}
HYGIENE_DIGEST_WORKFLOW: dict[str, tuple[tuple[str, str], ...]] = {
    "actionlint": HYGIENE_CHECKS_WORKFLOW,
    "zizmor": HYGIENE_CHECKS_WORKFLOW,
    "packages": (("plan-step", "coverage"),),
    "markdown": (("plan-step", "links"),),
    "reuse": HYGIENE_CHECKS_WORKFLOW,
}
# The line that ends a job's block in the pipeline workflow: the next job (``  <name>:``) or a top-level key.
JOB_BOUNDARY = re.compile(r"^(?:  )?[A-Za-z_][A-Za-z0-9_-]*:(?:\s|$)")

Entries = dict[str, bytes]  # what a digest covers: the content of each file and extra entry by its name


class DigestError(Exception):
    """A digest cannot be taken over all that it covers; the message names what is missing."""


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _folder_files(folder: Path) -> list[Path]:
    return [path for path in folder.rglob("*") if path.is_file() and "__pycache__" not in path.relative_to(folder).parts]


def shared_name(path: Path) -> str:
    """The name of a shared file in a digest: its path from the folder of the shared parts, with ``/`` separators."""
    return Path(os.path.relpath(path, SHARED_FOLDER)).as_posix()


def file_entries(files: Collection[Path]) -> Entries:
    return {shared_name(path): path.read_bytes() for path in files}


def entries_digest(entries: Entries) -> str:
    """The SHA-256 over the name and the SHA-256 of the content of every entry, in code-point order of their names: a
    Windows path sorts case-insensitively, so ``Path`` order differs between the platforms."""
    lines = "".join(f"{hashlib.sha256(entries[name]).hexdigest()}  {name}\n" for name in sorted(entries))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def _load_pins_document() -> dict:
    if not PINS_FILE.is_file():
        return {}
    try:
        document = json.loads(PINS_FILE.read_text(encoding="utf-8"))
    except ValueError as error:
        raise DigestError(f"{shared_name(PINS_FILE)} cannot be read: {error}") from error
    if not isinstance(document, dict):
        raise DigestError(f"{shared_name(PINS_FILE)} must hold a JSON object")
    return document


# --- the platforms and the tools of the suite jobs ----------------------------------------------------------------


def suite_job_entries() -> dict[str, Entries]:
    """The workflow of the suite jobs by digest. A step whose condition requires a tool or a language step to run belongs
    to that digest; every other step, and the rest of its job, to the platform that the job is named after. What belongs
    to no platform's job, such as the workflow's inputs or a job of another name, counts for every platform."""
    if not SUITE_JOBS.is_file():
        return {}
    name = shared_name(SUITE_JOBS)
    workflow = ci_definition.read_yaml(SUITE_JOBS.read_text(encoding="utf-8"), name)
    if not isinstance(workflow, dict):
        raise DigestError(f"{name} holds no workflow")
    jobs = workflow.get("jobs") if isinstance(workflow.get("jobs"), dict) else {}
    owned: dict[str, dict[str, list]] = {}  # per tool or language step, its steps by job
    shared_jobs = {}
    for job_name, job in jobs.items():
        shared_steps = []
        for step in job.get("steps", ()):
            owners = _step_owners(step)
            for owner in owners:
                owned.setdefault(owner, {}).setdefault(job_name, []).append(step)
            if not owners:
                shared_steps.append(step)
        shared_jobs[job_name] = {**job, "steps": shared_steps}
    common = {key: value for key, value in workflow.items() if key != "jobs"}
    entries = {f"platform:{platform}": {f"{name}#{platform}": _canonical_json(
        {**common, "jobs": {job_name: job for job_name, job in shared_jobs.items() if job_name == platform or job_name not in OPERATING_SYSTEMS}})}
        for platform in OPERATING_SYSTEMS}
    entries.update({owner: {f"{name}#{owner}": _canonical_json(steps)} for owner, steps in owned.items()})
    return entries


def _step_owners(step: dict) -> list[str]:
    """The tool and language-step digests that cover a step of a suite job, none for a step of every entry file."""
    condition = ci_definition.condition_text(step)
    tools = ci_definition.required_names(condition, ci_definition.TOOL_TERM) | ci_definition.required_names(condition, ci_definition.PINNED_TERM)
    languages = ci_definition.required_names(condition, ci_definition.LANGUAGE_RUN_TERM)
    return [*(f"tool:{tool}" for tool in sorted(tools)), *(f"language:{language}" for language in sorted(languages))]


def platform_entries() -> dict[str, Entries]:
    files = [path.as_posix() for folder in (RECORDING, SUITE_SELECTION) for path in _folder_files(folder)]

    def read(path: str) -> str | None:
        return Path(path).read_text(encoding="utf-8") if Path(path).is_file() else None

    return {f"platform:{platform}": file_entries([Path(path) for path in recording_modules.platform_files(
        RECORDING.as_posix(), files, read, [SUITE_SELECTION.as_posix(), RECORDING.as_posix()], platform)])
        for platform in OPERATING_SYSTEMS}


def tool_entries(pins: dict) -> dict[str, Entries]:
    """What identifies each pinned tool of ``pins.json``."""
    entries: dict[str, Entries] = {}
    if "node" in pins:
        entries["pin:node"] = {"pins:node": _canonical_json(pins["node"])}
    for name, tool in pins.get("tools", {}).items():
        platforms = {platform: {key: asset[key] for key in RELEASE_CONTENT if key in asset} for platform, asset in tool["platforms"].items()}
        entries[f"tool:{name}"] = {f"pins:tools/{name}": _canonical_json({"version": tool["version"], "platforms": platforms})}
    for name, tool in pins.get("python", {}).items():
        entries[f"tool:{name}"] = {f"pins:python/{name}": _canonical_json({key: tool[key] for key in PYTHON_CONTENT})}
    return entries


def language_step_entries(pins: dict) -> dict[str, Entries]:
    """Per shared language step, the files of its folder outside the consumer kit, which no job runs, the tool installer
    and the pins of its Python tools."""
    installer = [path for path in TOOL_INSTALLER_FILES if path.is_file()]
    python_pins = pins.get("python", {})
    return {f"language:{name}": {**file_entries(part_files((folder,)) + installer),
                                 **{f"pins:python/{tool}": _canonical_json(python_pins[tool])
                                    for tool in LANGUAGE_STEP_PYTHON_TOOLS.get(name, ()) if tool in python_pins}}
            for name, folder in LANGUAGE_STEP_FOLDERS.items() if folder.is_dir()}


# --- the pipeline parts and the hygiene checks ---------------------------------------------------------------------


def part_job_text(workflow: str, job: str) -> str | None:
    """The lines of the pipeline workflow that a part's job runs under: the workflow's lines before ``jobs:`` and the
    job's own block, from its ``  <job>:`` line to the next job line or top-level key (``JOB_BOUNDARY``) or the end of
    the file, without trailing blank lines and trailing comments at the job's indentation or less, so that a comment
    inside the job keeps the rest of the job in it; None when the workflow has no such job."""
    lines = workflow.splitlines()
    try:
        jobs = lines.index("jobs:")
        start = lines.index(f"  {job}:", jobs + 1)
    except ValueError:
        return None
    end = start + 1
    while end < len(lines) and not JOB_BOUNDARY.match(lines[end]):
        end += 1
    block = lines[start:end]
    while block and (not block[-1].strip() or (block[-1].lstrip().startswith("#") and not block[-1].startswith("   "))):
        block.pop()
    return "\n".join(lines[:jobs] + block) + "\n"


def plan_step_text(workflow: str, step_id: str) -> str | None:
    """The lines of the pipeline workflow that one light-check step of ``plan`` runs under: the workflow's lines before
    ``jobs:`` and that step's block in ``jobs.plan.steps``, identified by ``id: <step_id>``, without trailing blank
    lines and trailing comments at the step's indentation or less; None when absent."""
    lines = workflow.splitlines()
    try:
        jobs = lines.index("jobs:")
        plan_start = lines.index("  plan:", jobs + 1)
    except ValueError:
        return None
    plan_end = plan_start + 1
    while plan_end < len(lines) and not JOB_BOUNDARY.match(lines[plan_end]):
        plan_end += 1
    try:
        steps_start = lines.index("    steps:", plan_start + 1, plan_end)
    except ValueError:
        return None
    step_starts = [i for i in range(steps_start + 1, plan_end) if lines[i].startswith("      - ")]
    for pos, start in enumerate(step_starts):
        end = step_starts[pos + 1] if pos + 1 < len(step_starts) else plan_end
        block = lines[start:end]
        if any(line in (f"        id: {step_id}", f"      - id: {step_id}") for line in block):
            while block and (not block[-1].strip() or (block[-1].lstrip().startswith("#") and not block[-1].startswith("       "))):
                block.pop()
            return "\n".join(lines[:jobs] + block) + "\n"
    return None


def _load_timeouts_document() -> dict[str, int]:
    """Read and validate ``actions/pipeline/timeouts.json``; fails loudly when missing, unreadable or malformed."""
    if not TIMEOUTS_FILE.is_file():
        raise DigestError(f"{shared_name(TIMEOUTS_FILE)} is missing; part digests cannot be taken")
    try:
        document = json.loads(TIMEOUTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise DigestError(f"{shared_name(TIMEOUTS_FILE)} cannot be read: {error}") from error
    if (not isinstance(document, dict)
            or not all(isinstance(k, str) and k and isinstance(v, int) and not isinstance(v, bool) and v > 0
                       for k, v in document.items())):
        raise DigestError(f"{shared_name(TIMEOUTS_FILE)} must map job names to positive integer minute limits")
    return document


def part_files(folders: Collection[Path]) -> list[Path]:
    """The files of a part's shared folders that its job runs: every file outside the consumer kit."""
    files: list[Path] = []
    for folder in folders:
        if folder.is_dir():
            files.extend(path for path in _folder_files(folder) if path.relative_to(folder).parts[0] not in PART_EXCLUDED_FOLDERS)
    return files


def part_entries() -> dict[str, Entries]:
    """Per pipeline part, the files its job runs, its time limit and its job in the pipeline workflow, so that a README, a
    schema document or another job leaves its digest unmoved. Fails loudly when the pipeline workflow or a part folder is
    present while the pipeline workflow, a part's job or a part's folder is missing."""
    workflow_exists = PIPELINE_WORKFLOW.is_file()
    any_part_folder = any(folder.is_dir() for folders in PART_DIGEST_FOLDERS.values() for folder in folders)
    if not workflow_exists and not any_part_folder:
        return {}
    if not workflow_exists:
        raise DigestError(f"{shared_name(PIPELINE_WORKFLOW)} is missing; part digests cannot be taken")
    workflow_text = PIPELINE_WORKFLOW.read_text(encoding="utf-8")
    timeouts = _load_timeouts_document()
    entries: dict[str, Entries] = {}
    for name, folders in sorted(PART_DIGEST_FOLDERS.items()):
        files: list[Path] = []
        for folder in folders:
            folder_files = part_files((folder,)) if folder.is_dir() else []
            if not folder_files:
                raise DigestError(f"the part folder {shared_name(folder)} for part {name} is missing or empty; its part digest cannot be taken")
            files.extend(folder_files)
        files.extend(path for path in PART_DIGEST_FILES.get(name, ()) if path.is_file())
        text = part_job_text(workflow_text, name)
        if text is None:
            raise DigestError(f"the job of the part {name} cannot be found in {shared_name(PIPELINE_WORKFLOW)} "
                              f"as a line `  {name}:` under `jobs:`; its part digest cannot be taken")
        extra: Entries = {f"{shared_name(PIPELINE_WORKFLOW)}#jobs.{name}": text.encode("utf-8")}
        if name in timeouts:
            extra[f"{shared_name(TIMEOUTS_FILE)}#{name}"] = _canonical_json(timeouts[name])
        entries[f"part:{name}"] = {**file_entries(files), **extra}
    return entries


def hygiene_entries(pins: dict) -> dict[str, Entries]:
    """Per hygiene check, its scripts, tool pin entries, shared steps and place in the pipeline workflow, with
    ``hygiene:zizmor-policy`` separate so consumers with their own zizmor config ignore it."""
    workflow_text = PIPELINE_WORKFLOW.read_text(encoding="utf-8") if PIPELINE_WORKFLOW.is_file() else None
    entries: dict[str, Entries] = {}
    for name, scripts in sorted(HYGIENE_DIGEST_SCRIPTS.items()):
        files = [HYGIENE_FOLDER / script for script in scripts if (HYGIENE_FOLDER / script).is_file()]
        if name in CONFIGURED_HYGIENE_CHECKS:
            files += [path for path in (*SETTING_PROGRAMS, *SETTING_SCHEMAS.rglob("*.json")) if path.is_file()]
        extra: Entries = {}
        for section, tool in HYGIENE_DIGEST_PINS.get(name, ()):
            if tool in pins.get(section, {}):
                extra[f"pins:{section}/{tool}"] = _canonical_json(pins[section][tool])
        places = HYGIENE_DIGEST_WORKFLOW.get(name, ()) if workflow_text is not None else ()
        if places == HYGIENE_CHECKS_WORKFLOW:
            if not HYGIENE_CHECKS_ACTION.is_file():
                raise DigestError(f"{shared_name(HYGIENE_CHECKS_ACTION)} for hygiene check {name} is missing; its digest cannot be taken")
            files.append(HYGIENE_CHECKS_ACTION)
        for kind, target in places:
            if kind == "job":
                text = part_job_text(workflow_text, target)
                if text is None:
                    raise DigestError(f"the job {target} for hygiene check {name} cannot be found in {shared_name(PIPELINE_WORKFLOW)} "
                                      f"as a line `  {target}:` under `jobs:`; its digest cannot be taken")
                extra[f"{shared_name(PIPELINE_WORKFLOW)}#jobs.{target}"] = text.encode("utf-8")
            else:
                text = plan_step_text(workflow_text, target)
                if text is None:
                    raise DigestError(f"the step {target} of plan for hygiene check {name} cannot be found in {shared_name(PIPELINE_WORKFLOW)}; "
                                      f"its digest cannot be taken")
                extra[f"{shared_name(PIPELINE_WORKFLOW)}#jobs.plan.steps.{target}"] = text.encode("utf-8")
        if files or extra:
            entries[f"hygiene:{name}"] = {**file_entries(files), **extra}
    return entries


# --- the digests ------------------------------------------------------------------------------------------------------


def shared_digest_entries() -> dict[str, Entries]:
    """What every shared CI digest covers, by the digest's name."""
    pins = _load_pins_document()
    found: dict[str, Entries] = {}
    for source in (platform_entries(), tool_entries(pins), language_step_entries(pins), suite_job_entries(), part_entries(), hygiene_entries(pins)):
        for name, entries in source.items():
            found.setdefault(name, {}).update(entries)
    return dict(sorted(found.items()))


def shared_digests() -> dict[str, str]:
    """All shared CI digests, sorted by name."""
    return {name: entries_digest(entries) for name, entries in shared_digest_entries().items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--expect", help="the shared CI digests JSON that the plan took; any difference fails")
    parser.add_argument("--github-output", type=Path, help="append a shared-digests= line to this file")
    options = parser.parse_args(argv)
    try:
        digests = shared_digests()
    except (DigestError, ci_definition.WorkflowReadError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 2
    rendered = json.dumps(digests, sort_keys=True, separators=(",", ":"))
    print(f"shared CI digests {rendered}")
    if options.github_output is not None:
        with options.github_output.open("a", encoding="utf-8") as handle:
            handle.write(f"shared-digests={rendered}\n")
    if options.expect is not None:
        try:
            expected = json.loads(options.expect)
        except json.JSONDecodeError as error:
            print(f"The expected shared CI digests could not be read as JSON: {error}", file=sys.stderr)
            return 1
        if not isinstance(expected, dict) or not expected or not all(isinstance(k, str) and isinstance(v, str) for k, v in expected.items()):
            print("The expected shared CI digests must be a non-empty JSON object from digest name to hex digest.", file=sys.stderr)
            return 1
        mismatched = [name for name, value in sorted(expected.items()) if digests.get(name) != value]
        if mismatched:
            details = ", ".join(f"{name} (got {digests.get(name)}, select took {expected[name]})" for name in mismatched)
            print(f"The shared CI in {SHARED_FOLDER} differs for {details}: v1 moved during the run. Start the whole run again.", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
