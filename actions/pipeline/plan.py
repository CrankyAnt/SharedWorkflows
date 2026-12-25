#!/usr/bin/env python3
"""Plan the pipeline from a repository's configuration file, and give its verdict.

    python3 plan.py plan    [--root DIR] [--schemas DIR] [--shared-workflow FILE] [--base SHA --head SHA [--compare merge-base|direct]]
                            [--lookup FILE] [--shared-lookup FILE] [--results FILE --default-record FILE --run-attempt N]
                            [--workflow NAME] [--event NAME] [--pull-request NUMBER] [--run-id ID] [--github-output FILE] [--summary FILE]
                            [--default-branch NAME --workflow-ref REF]
    python3 plan.py verdict --needs FILE [--summary FILE]
    python3 plan.py schema  [--schemas DIR] [--check]
    python3 plan.py setting --part NAME --setting NAME [--root DIR] [--schemas DIR]

``plan`` reads ``.github/ci-config.yml``, checks it against the schema of its version and decides per part whether it
runs. The schema folder holds one folder per schema version, ``v<N>``, with the ``base.json`` of the file and one
fragment per part, ``parts/<part>.json``: its ``description``, the schema of its ``configuration``, or both, and
``"always": true`` for a part that runs in every pipeline run. The configuration file can state a part that always runs
only when its fragment has a configuration, and then only to give its settings; it cannot switch it off. A fragment
with ``"workflow": "<file>.yml"`` is a part whose job is in that shared workflow and not in the pipeline: the
configuration file states it under ``parts`` like any other part, and the plan and the verdict leave it out; with ``--shared-workflow`` set to that file,
``plan`` decides on the parts of that workflow alone. Beside them,
``setups.json`` holds the known setups by name, each with the ``tool`` and the ``version`` that a job installs; the
definition ``setup`` of the base accepts those names only. The highest version is the current one; the plan reads it and
the one before.

A part that always runs, runs. Any other part runs when the configuration file states it under ``parts`` and, where its
configuration names ``paths``, a changed path matches them, its own configuration differs from the base, or the changed
files are unknown. A landing is compared with its last passed commit. A selected part or PowerShell script takes over a
pass with the same reuse key (``part_key``) from the records ``--results`` and ``--default-record``, by the rule that the
suites follow (``reuse.reused_passes``). The plan is one JSON document, the output ``plan``: per part ``run``, ``reason``
and ``config``, for a pass that was taken over ``reused`` and in ``reused-run`` the run that earned it, and
for a stated part with the setting ``setups`` the tool and the version of each setup it names, in the listed order, the
parts switched off and the local workflows registered compared with the base, and whether that comparison was made.
On a pull request with ``--default-branch`` and ``--workflow-ref`` it also reports a base whose own run on the default
branch is red, in a notice and in the summary and not in the plan document.

``verdict`` reads the ``needs`` context of the job that needs ``plan`` and every part, as ``toJSON(needs)`` renders it.
It fails when ``plan`` did not succeed, its plan output is missing or invalid, or a planned check failed, ended skipped,
timed out or never started; a check the plan did not select counts as not run. ``schema`` writes, or with ``--check``
compares, the assembled schema ``ci-config.schema.json`` of each version.

``setting`` prints the items of one list setting of one part, one per line, as the checked configuration file states
them; it prints nothing when the file does not state the setting. When the configuration file cannot be used, it prints
nothing and says so on standard error, and passes: the job that reads the setting then runs without it, and the plan
reports the file.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from time import monotonic, sleep
from typing import TYPE_CHECKING, NamedTuple

PART_FOLDER = Path(__file__).resolve().parent
sys.path[:0] = [str(PART_FOLDER.parent / "repository-hygiene"), str(PART_FOLDER.parent / "suite-selection")]
from causes import (  # noqa: E402
    ALWAYS,
    CHANGED_FILE,
    CHANGED_FILES_UNKNOWN,
    CUSTOM_FORMATTER,
    DIGESTS_UNKNOWN,
    MOVED_DIGEST,
    NO_LAST_PASSED_COMMIT,
    SWITCHED_ON,
    UNKNOWN_INPUTS,
    UNREADABLE_CONFIGURATION,
    Cause,
    documents,
    merged,
    read_causes,
    row_text,
)
from dependabot_coverage import YamlError, parse_yaml  # noqa: E402

if TYPE_CHECKING:
    from landing_lookup import Lookup, SharedLookup

CONFIGURATION = ".github/ci-config.yml"
SCHEMAS = PART_FOLDER / "schema"
PLAN_FORMAT = 2  # of the stored plan document; 1, which names no format, held one reason per part and unit
ASSEMBLED = "ci-config.schema.json"
SETUPS = "setups.json"
PIPELINE = "pipeline.yml"
AUTOMATION = "automation.yml"
FULL_RECORDING_JOB = "full-recording"
PLAN_JOB = "plan"
HYGIENE_JOB = "repository-hygiene"
VERDICT_JOB = "verdict"
WAIT_FOR_CODE_JOB = "wait-for-code"
EDIT_PLAN_JOB = "plan (edited pull request)"
SUITE_SELECTION_JOB = "suite-selection"
SUITE_SELECTION_JOBS = "suite-selection-jobs"
SUITE_SELECTION_LINUX = "suite-selection-linux"
SUITE_SELECTION_WINDOWS = "suite-selection-windows"
POWERSHELL_TEST = "powershell-test"
FS25_VERIFY = "fs25-verify"
DOTNET_VERIFY = "dotnet-verify"
DOTNET_BUILD = "dotnet-build"
DOTNET_TEST = "dotnet-test"
NODE_TEST = "node-test"
PYTHON_TEST = "python-test"
PYTHON_VERIFY = "python-verify"
DEFAULT_JOB_TIMEOUT_MINUTES = 10
DEFAULT_RUNNER_LABEL = "ubuntu-26.04"  # of a project job, whose ``runs-on`` in the pipeline states it
TIMEOUTS_FILE = PART_FOLDER / "timeouts.json"


def load_timeouts(path: Path = TIMEOUTS_FILE) -> dict[str, int]:
    """Read and validate the job timeout-minutes map; fails loudly when missing, unreadable or malformed."""
    document = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(document, dict)
            or not all(isinstance(k, str) and k and isinstance(v, int) and not isinstance(v, bool) and v > 0
                       for k, v in document.items())):
        raise ValueError(f"{path} must map job names to positive integer minute limits")
    return document


JOB_TIMEOUT_MINUTES: dict[str, int] = load_timeouts()
PLAN_CHANGES_STEP = "Decide which checks the changed files can affect"
RECORD_TREE_STEP = "Record the checked-out commit and tree"
HYGIENE_STEP = "Run the hygiene checks"
REFERENCES_STEP = "Check the references in the pull request title and description"
TEXT_ONLY_FAILURE_STEP = "Record that only the pull request text checks failed"
API_TIMEOUT = 15
POLL_SECONDS = 10
DISCOVERY_SECONDS = 30
FAILING_RESULTS = ("failure", "cancelled", "timed_out")
INPUTS_UNKNOWN_REASON = "inputs unknown"
LANGUAGE_STEP_SHARED_INPUTS = (
    "actions/python-language-step/",
    "actions/repository-hygiene/pins.json",
    "actions/repository-hygiene/install_tools.py",
)
# Each pipeline part's own shared code and pin files in SharedWorkflows, which select the part where this repository
# calls the pipeline by local path. The pipeline's own folder and workflow are not among them: each part's job in the
# workflow and the files it runs make up its part digest (``PART_DIGESTS``). A folder's consumer kit
# (``PART_SHARED_EXCLUDED``), which no job runs, selects no part, as it moves no part digest.
PART_SHARED_INPUTS: dict[str, tuple[str, ...]] = {
    PYTHON_VERIFY: ("actions/python-tests/", *LANGUAGE_STEP_SHARED_INPUTS),
    PYTHON_TEST: ("actions/python-tests/", *LANGUAGE_STEP_SHARED_INPUTS),
    DOTNET_BUILD: ("actions/dotnet-build/", "actions/dotnet-test/msbuild.py"),
    DOTNET_TEST: ("actions/dotnet-test/",),
    DOTNET_VERIFY: ("actions/dotnet-verify/",),
    FS25_VERIFY: ("actions/fs25-verify/",),
    NODE_TEST: ("actions/node-test/",),
    POWERSHELL_TEST: ("actions/powershell-test/",),
}
PART_SHARED_EXCLUDED = ("consumer-kit",)


def changed_shared_inputs(patterns: tuple[str, ...], changed: list[str]) -> list[str]:
    """The changed files of a part's own shared code that its job runs: under one of ``patterns``, as ``shared_code``
    gives them, and, under a folder, outside the folder's consumer kit."""
    return [path for path in changed
            if any(path.startswith(pattern) and path.removeprefix(pattern).split("/")[0] not in PART_SHARED_EXCLUDED if pattern.endswith("/") else path == pattern
                   for pattern in patterns)]


LANGUAGE_STEP_DIGEST = "language:python"
# Shared CI digests (from shared-lookup.json) that select a pipeline part when moved. ``shared_code`` leaves the
# language step out for a python-test part that does not run it.
PART_DIGESTS: dict[str, tuple[str, ...]] = {
    "custom": ("part:custom",),
    DOTNET_BUILD: ("part:dotnet-build",),
    DOTNET_TEST: ("part:dotnet-test",),
    DOTNET_VERIFY: ("part:dotnet-verify",),
    FS25_VERIFY: ("part:fs25-verify", "tool:luau-compile"),
    NODE_TEST: ("part:node-test",),
    POWERSHELL_TEST: ("part:powershell-test",),
    PYTHON_VERIFY: ("part:python-verify", LANGUAGE_STEP_DIGEST),
    PYTHON_TEST: ("part:python-test", LANGUAGE_STEP_DIGEST),
}
ALL_ZERO = re.compile(r"^0+$")
VERSION_FOLDER = re.compile(r"^v([1-9][0-9]*)$")
WORKFLOW_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.yml$")
# The schema keywords that say nothing about a value, and those the check reads; any other keyword fails the check.
ANNOTATIONS = {"$schema", "$id", "$defs", "title", "description", "examples", "default"}
KEYWORDS = {"type", "const", "enum", "pattern", "minLength", "maxLength", "minimum", "minItems", "maxItems", "uniqueItems", "items", "minProperties", "properties", "required",
            "additionalProperties", "propertyNames", "oneOf", "allOf", "if", "then", "else", "$ref"}
TYPES = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool, "null": type(None)}
TYPE_NAMES = {"object": "a mapping", "array": "a list", "string": "a string", "integer": "a whole number", "boolean": "true or false", "null": "nothing"}


class PlanError(Exception):
    """The plan could not be made; the message says why."""


class SchemaError(Exception):
    """A schema folder holds something this program does not read."""


# --- the schema folder ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SchemaVersion:
    version: int
    schema: dict
    always: frozenset[str]
    setups: dict = field(default_factory=dict)
    workflows: dict = field(default_factory=dict)

    def parts_of(self, workflow: str) -> list[str]:
        """The parts whose job runs in a shared workflow, by name; a part without a stated workflow runs in the pipeline."""
        return [name for name in self.parts if self.workflows.get(name, PIPELINE) == workflow]

    @property
    def parts(self) -> list[str]:
        """Every part by name: those the configuration file switches on and those that always run."""
        return sorted({*self.schema["properties"]["parts"]["properties"], *self.always})

    @property
    def pipeline_parts(self) -> list[str]:
        """The parts whose job is in the pipeline: every part but those whose fragment names another shared workflow."""
        return [name for name in self.parts if name not in self.workflows]


def read_json(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SchemaError(f"{path}: {error}") from error
    if not isinstance(document, dict):
        raise SchemaError(f"{path}: expected a JSON object")
    return document


def check_keywords(schema: object, source: str) -> None:
    """Fail on a keyword that the check of a configuration file does not read, so that no rule of a schema is skipped."""
    if isinstance(schema, bool):
        return
    if not isinstance(schema, dict):
        raise SchemaError(f"{source}: a schema is a JSON object or boolean")
    unknown = sorted(set(schema) - ANNOTATIONS - KEYWORDS)
    if unknown:
        raise SchemaError(f"{source}: the keyword {unknown[0]} is not supported")
    for key in ("properties", "$defs"):
        for name, inner in schema.get(key, {}).items():
            check_keywords(inner, f"{source}, {name}")
    for key in ("oneOf", "allOf"):
        for inner in schema.get(key, []):
            check_keywords(inner, source)
    for key in ("if", "then", "else"):
        if key in schema:
            check_keywords(schema[key], source)
    for key in ("items", "additionalProperties", "propertyNames"):
        if key in schema:
            check_keywords(schema[key], source)


def known_setups(folder: Path) -> dict:
    """The setups of one version by name, each with the tool and the version that a job installs."""
    path = folder / SETUPS
    setups = read_json(path) if path.is_file() else {}
    for name, setup in setups.items():
        if not isinstance(setup, dict) or set(setup) != {"tool", "version"} or not all(isinstance(value, str) and value for value in setup.values()):
            raise SchemaError(f"{path}: the setup {name} holds a tool and a version")
    return setups


def assemble(folder: Path, version: int) -> SchemaVersion:
    """The schema of one version: its base with the configuration of each part's fragment under ``parts``."""
    schema = read_json(folder / "base.json")
    check_keywords(schema, str(folder / "base.json"))
    try:
        parts = schema["properties"]["parts"]["properties"]
    except (KeyError, TypeError) as error:
        raise SchemaError(f"{folder / 'base.json'}: properties.parts.properties is missing") from error
    setups = known_setups(folder)
    if "setup" in schema.get("$defs", {}):
        if not setups:
            raise SchemaError(f"{folder / SETUPS}: the base has the definition setup, so this file names at least one setup")
        schema["$defs"]["setup"]["enum"] = list(setups)
    always = set()
    workflows = {}
    for path in sorted((folder / "parts").glob("*.json")):
        fragment = read_json(path)
        unknown = sorted(set(fragment) - {"description", "always", "configuration", "workflow"})
        stated = fragment.get("always") or "configuration" in fragment
        if unknown or not isinstance(fragment.get("description"), str) or not isinstance(fragment.get("always", False), bool) or not stated:
            raise SchemaError(f"{path}: a fragment holds a description and a configuration, always, or both")
        if "workflow" in fragment:
            if fragment.get("always"):
                raise SchemaError(f"{path}: a part that always runs is a part of the pipeline and names no workflow")
            if not isinstance(fragment["workflow"], str) or not WORKFLOW_FILE.match(fragment["workflow"]):
                raise SchemaError(f"{path}: workflow names a workflow file, such as release.yml")
            workflows[path.stem] = fragment["workflow"]
        if fragment.get("always"):
            always.add(path.stem)
            if "configuration" not in fragment:
                continue
        configuration = fragment.get("configuration")
        check_keywords(configuration, str(path))
        if not isinstance(configuration, dict) or configuration.get("type") != "object" or configuration.get("additionalProperties") is not False:
            raise SchemaError(f"{path}: the configuration of a part is an object without additional properties")
        parts[path.stem] = {"description": fragment["description"], **configuration}
    without_settings = sorted(always - set(parts))
    if without_settings:
        schema["properties"]["parts"]["description"] += f" Not stated here, because it always runs and has no settings: {and_list(without_settings)}."
    return SchemaVersion(version, schema, frozenset(always), setups, workflows)


def schema_versions(folder: Path) -> dict[int, SchemaVersion]:
    """The current schema version and the one before it, from the ``v<N>`` folders of the schema folder."""
    numbers = sorted(int(match.group(1)) for item in (folder.iterdir() if folder.is_dir() else []) if item.is_dir() and (match := VERSION_FOLDER.match(item.name)))
    if not numbers:
        raise SchemaError(f"{folder} holds no schema version")
    current = numbers[-1]
    return {number: assemble(folder / f"v{number}", number) for number in (current, current - 1) if number in numbers}


# --- the check of a value against a schema ------------------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    path: tuple
    message: str
    kind: str = "value"


def type_name(value: object) -> str:
    for name, kind in TYPES.items():
        if isinstance(value, kind) and not (kind is int and isinstance(value, bool)):
            return TYPE_NAMES[name]
    return "a value this file cannot hold"


def has_type(value: object, name: str) -> bool:
    return isinstance(value, TYPES[name]) and not (name == "integer" and isinstance(value, bool))


def choice(values: list) -> str:
    quoted = [repr(value) if isinstance(value, str) else json.dumps(value) for value in values]
    return quoted[0] if len(quoted) == 1 else ", ".join(quoted[:-1]) + " or " + quoted[-1]


def problems(value: object, schema: dict | bool, root: dict, path: tuple = ()) -> list[Problem]:
    """Each way the value does not match the schema, with the place of the value in the file."""
    if isinstance(schema, bool):
        return [] if schema else [Problem(path, "cannot be used here", "structure")]
    if "$ref" in schema:
        target: object = root
        for step in schema["$ref"].removeprefix("#/").split("/"):
            target = target[step]  # type: ignore[index]
        return problems(value, target, root, path)  # type: ignore[arg-type]
    if "oneOf" in schema:
        attempts = [problems(value, alternative, root, path) for alternative in schema["oneOf"]]
        if any(not attempt for attempt in attempts):
            return []
        fitting = [attempt for attempt in attempts if all(problem.kind == "value" for problem in attempt)]
        if len(fitting) == 1:
            return fitting[0]
        titles = [alternative.get("title", "an alternative") for alternative in schema["oneOf"]]
        return [Problem(path, "is neither " + " nor ".join(titles))]
    found: list[Problem] = []
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(has_type(value, name) for name in names):
            return [Problem(path, f"expected {' or '.join(TYPE_NAMES[name] for name in names)}, found {type_name(value)}", "type")]
    if "const" in schema and (value != schema["const"] or type(value) is not type(schema["const"])):
        found.append(Problem(path, f"must be {choice([schema['const']])}, found {choice([value])}"))
    if "enum" in schema and value not in schema["enum"]:
        found.append(Problem(path, f"must be {choice(schema['enum'])}, found {choice([value])}"))
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            found.append(Problem(path, f"does not match the pattern {schema['pattern']}"))
        if len(value) < schema.get("minLength", 0):
            found.append(Problem(path, "is empty" if not value else f"needs at least {schema['minLength']} characters"))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            found.append(Problem(path, f"holds at most {schema['maxLength']} characters"))
    if has_type(value, "integer") and "minimum" in schema and value < schema["minimum"]:  # type: ignore[operator]
        found.append(Problem(path, f"must be {schema['minimum']} or more"))
    if isinstance(value, list):
        minimum = schema.get("minItems", 0)
        if len(value) < minimum:
            found.append(Problem(path, f"needs at least {minimum} item{'' if minimum == 1 else 's'}"))
        maximum = schema.get("maxItems")
        if maximum is not None and len(value) > maximum:
            found.append(Problem(path, f"holds at most {maximum} item{'' if maximum == 1 else 's'}"))
        if schema.get("uniqueItems"):
            seen: list = []
            for item in value:
                if item in seen:
                    found.append(Problem(path, f"holds {choice([item])} twice"))
                seen.append(item)
        if "items" in schema:
            for index, item in enumerate(value):
                found += problems(item, schema["items"], root, (*path, index))
    if isinstance(value, dict):
        minimum = schema.get("minProperties", 0)
        if len(value) < minimum:
            found.append(Problem(path, f"needs at least {minimum} {'entry' if minimum == 1 else 'entries'}"))
        properties = schema.get("properties", {})
        found += [Problem((*path, key), "is required", "structure") for key in schema.get("required", []) if key not in value]
        for key, item in value.items():
            if "propertyNames" in schema:
                found += problems(key, schema["propertyNames"], root, (*path, key))
            if key in properties:
                found += problems(item, properties[key], root, (*path, key))
            elif schema.get("additionalProperties") is False:
                found.append(Problem((*path, key), "", "structure"))
            elif isinstance(schema.get("additionalProperties"), dict):
                found += problems(item, schema["additionalProperties"], root, (*path, key))
    for alternative in schema.get("allOf", []):
        found += problems(value, alternative, root, path)
    if "if" in schema:
        branch = "else" if problems(value, schema["if"], root, path) else "then"
        if branch in schema:
            found += problems(value, schema[branch], root, path)
    return found


def place(path: tuple) -> str:
    text = ""
    for step in path:
        text += f"[{step}]" if isinstance(step, int) else ("." if text else "") + str(step)
    return text


def and_list(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def problem_text(problem: Problem, version: SchemaVersion) -> str:
    message = problem.message
    if not message:  # a key that the schema does not state
        parents = problem.path[:-1]
        if not parents:
            message = "is not a setting of the configuration file"
        elif parents == ("parts",) and problem.path[-1] in version.always:
            message = "always runs and has no settings; the configuration file cannot state it"
        elif parents == ("parts",):
            message = f"is not a part of this pipeline; its parts are {and_list(sorted(version.parts))}"
        elif len(parents) == 2 and parents[0] == "parts":
            message = f"is not a setting of the part {parents[1]}"
        else:
            message = "is not a setting here"
    where = place(problem.path)
    return f"{where}: {message}" if where else f"the configuration file: {message}"


# --- the configuration file -----------------------------------------------------------------------------------------


def read_configuration(text: str) -> dict:
    """The document of a configuration file, with a part that is stated without a value as a part without values."""
    try:
        document = parse_yaml(text)
    except YamlError as error:
        raise PlanError(f"the file is not YAML that the pipeline reads: {error}") from error
    if not isinstance(document, dict):
        raise PlanError(f"the configuration file: expected a mapping, found {type_name(document)}")
    parts = document.get("parts")
    if isinstance(parts, dict):
        document["parts"] = {name: {} if value is None else value for name, value in parts.items()}
    return document


def local_release_value_problems(values: dict, path: tuple) -> list[Problem]:
    """Check that the player files and archive declarations can describe one draft."""
    from local_submission import ARCHIVE_SUFFIXES, RESERVED_ASSETS

    found = []
    files = values["files"]
    archives = values.get("archives", {})
    seen: set[str] = set()
    for index, name in enumerate(files):
        file_path = (*path, "files", index)
        folded = name.lower()
        if folded in RESERVED_ASSETS:
            found.append(Problem(file_path, f"{name!r} is reserved for a release record or evidence"))
        if folded in seen:
            found.append(Problem(file_path, f"{name!r} duplicates a player file name without case"))
        seen.add(folded)
        if folded.endswith(ARCHIVE_SUFFIXES) and name not in archives:
            found.append(Problem(file_path, f"{name!r} requires an archive declaration"))
    player_files = set(files)
    for name in archives:
        if name not in player_files:
            found.append(Problem((*path, "archives", name), "must name an exact player file in `files`"))
    return found


def release_value_problems(values: dict, path: tuple, *, scope: str = "part") -> list[Problem]:
    """Check the package-job settings and the file names used for assets."""
    if "local-build" in values:
        return local_release_value_problems(values["local-build"], (*path, "local-build"))
    found = []
    if "script" not in values:
        found += [Problem((*path, key), f"names {what} `script`, which the {scope} does not state")
                  for key, what in (("setups", "setups for"), ("runner-label", "the runner of")) if key in values]
    names: dict[str, str] = {}
    for file in values["files"]:
        name = PurePosixPath(file).name
        if any(ord(character) < 32 for character in file):
            found.append(Problem((*path, "files"), "a path holds a control character"))
        elif name in names:
            found.append(Problem((*path, "files"), f"`{names[name]}` and `{file}` share the file name `{name}`"))
        names.setdefault(name, file)
    return found


def release_kind_problems(kinds: list[dict]) -> list[Problem]:
    """Check relationships between release settings after checking their schema."""
    found = []
    names = {kind["name"] for kind in kinds}
    seen: set[str] = set()
    for index, kind in enumerate(kinds):
        path = ("parts", "github-release", "release-kinds", index)
        name = kind["name"]
        if name in seen:
            found.append(Problem((*path, "name"), f"release kind {name!r} is already configured"))
        seen.add(name)
        if "notes-base" in kind and kind["notes-base"] not in names:
            found.append(Problem((*path, "notes-base"), f"unknown release kind {kind['notes-base']!r}"))
        found += release_value_problems(kind, path, scope="kind")
    return found


def dotnet_project_problems(part: str, projects: list[dict]) -> list[Problem]:
    """Reject ambiguous MSBuild assignments in the schema-checked project items of a .NET part."""
    found: list[Problem] = []
    for index, item in enumerate(projects):
        seen: set[str] = set()
        for name in item.get("msbuild-properties", {}):
            path = ("parts", part, "projects", index, "msbuild-properties", name)
            key = name.lower()
            if key == "configuration" and "configuration" in item:
                found.append(Problem(path, "cannot be set with configuration"))
            if key in seen:
                found.append(Problem(path, "names a property already set on this item (names are case-insensitive)"))
            seen.add(key)
    return found


NEXUS_DISPLAY_NAME = re.compile(r"^[a-zA-Z0-9 _'().-]{1,50}\Z")


def release_declared_assets(values: dict) -> set[str]:
    """The published asset file names declared by one ``github-release`` configuration or release kind."""
    if "local-build" in values:
        return set(values["local-build"]["files"])
    return {PurePosixPath(file).name for file in values["files"]}


def _nexus_target_asset_problems(target: dict, path: tuple, declared: set[str], owner: str) -> list[Problem]:
    """Check one ``nexus-release`` target's asset membership and effective display name."""
    found: list[Problem] = []
    if target["asset"] not in declared:
        found.append(Problem((*path, "asset"), f"{target['asset']!r} is not a declared asset of {owner}"))
    effective = target.get("display-name", target["asset"])
    if not NEXUS_DISPLAY_NAME.fullmatch(effective):
        field = "display-name" if "display-name" in target else "asset"
        found.append(Problem((*path, field), "effective display name must be 1 to 50 characters matching ^[a-zA-Z0-9 _'().-]+$"))
    return found


def nexus_release_problems(parts: dict) -> list[Problem]:
    """Check ``parts.nexus-release`` against ``parts.github-release`` after schema validation."""
    if "nexus-release" not in parts:
        return []
    if "github-release" not in parts:
        return [Problem(("parts", "nexus-release"), "requires the part `github-release`")]
    github = parts["github-release"]
    targets = parts["nexus-release"]["targets"]
    found: list[Problem] = []
    if "release-kinds" in github:
        kinds = {kind["name"]: kind for kind in github["release-kinds"]}
        seen: set[str] = set()
        for index, target in enumerate(targets):
            path = ("parts", "nexus-release", "targets", index)
            if "release-kind" not in target:
                found.append(Problem((*path, "release-kind"), "is required when `parts.github-release` uses `release-kinds`", "structure"))
                continue
            kind_name = target["release-kind"]
            if kind_name in seen:
                found.append(Problem((*path, "release-kind"), f"release kind {kind_name!r} is already configured"))
            seen.add(kind_name)
            kind = kinds.get(kind_name)
            if kind is None:
                found.append(Problem((*path, "release-kind"), f"unknown release kind {kind_name!r}"))
                continue
            if kind.get("draft", False) is True:
                found.append(Problem((*path, "release-kind"), f"cannot upload draft release kind {kind_name!r}"))
            found += _nexus_target_asset_problems(target, path, release_declared_assets(kind), f"release kind {kind_name!r}")
    else:
        if len(targets) > 1:
            found.append(Problem(("parts", "nexus-release", "targets"), "holds at most 1 item when `parts.github-release` does not use `release-kinds`"))
        declared = release_declared_assets(github)
        for index, target in enumerate(targets):
            path = ("parts", "nexus-release", "targets", index)
            if "release-kind" in target:
                found.append(Problem((*path, "release-kind"), "cannot be set when `parts.github-release` does not use `release-kinds`", "structure"))
            found += _nexus_target_asset_problems(target, path, declared, "`parts.github-release`")
    return found


def checked_configuration(text: str, versions: dict[int, SchemaVersion]) -> tuple[dict, SchemaVersion]:
    """The configuration and the schema version it matches; a PlanError names every mismatch."""
    document = read_configuration(text)
    current = versions[max(versions)]
    stated = document.get("version")
    if "version" in document and not (has_type(stated, "integer") and stated in versions):
        reads = f"the version{'s' if len(versions) > 1 else ''} {and_list([str(number) for number in sorted(versions, reverse=True)])}"
        raise PlanError(f"version: {stated} is not a version this pipeline reads; it reads {reads}")
    version = versions[document["version"]] if "version" in document else current
    found = problems(document, version.schema, version.schema)
    if not found:
        parts = document.get("parts", {})
        found = release_kind_problems(parts.get("github-release", {}).get("release-kinds", []))
        found += nexus_release_problems(parts)
        for name in (DOTNET_BUILD, DOTNET_TEST):
            found += dotnet_project_problems(name, parts.get(name, {}).get("projects", []))
    if found:
        raise PlanError("\n".join(problem_text(problem, version) for problem in found))
    scripts = document.get("parts", {}).get(POWERSHELL_TEST, {}).get("scripts", [])
    seen = set()
    for index, entry in enumerate(scripts):
        script = entry["script"]
        if script in seen:
            raise PlanError(f"parts.{POWERSHELL_TEST}.scripts[{index}].script: names {script} more than once")
        seen.add(script)
    return document, version


# --- the changed files and the base ---------------------------------------------------------------------------------


def git(root: Path, *arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True, encoding="utf-8")


def comparison_start(root: Path, base: str | None, head: str | None, compare: str) -> str | None:
    """The commit that the head is compared with: the base, or for a pull request its merge base with the head; None
    when it cannot be determined."""
    if not base or not head or ALL_ZERO.match(base):
        return None
    for commit in (base, head):
        if git(root, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").returncode != 0:
            return None
    if compare == "merge-base":
        merge_base = git(root, "merge-base", base, head)
        return merge_base.stdout.strip() if merge_base.returncode == 0 else None
    return base


def changed_files(root: Path, start: str, head: str) -> list[str] | None:
    """The paths that differ between the commits, a renamed file under its old and its new path; None when Git fails."""
    listing = git(root, "diff", "--name-only", "--no-renames", "-z", start, head)
    if listing.returncode != 0:
        return None
    return sorted(path for path in listing.stdout.split("\0") if path)


def pattern_expression(pattern: str) -> re.Pattern:
    """The paths that a pattern of ``paths`` matches, as the schema describes them."""
    if pattern.endswith("/"):
        return re.compile(re.escape(pattern) + r".*")
    expression, index = "", 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            expression, index = expression + r"(?:.*/)?", index + 3
        elif pattern.startswith("**", index):
            expression, index = expression + r".*", index + 2
        elif pattern[index] == "*":
            expression, index = expression + r"[^/]*", index + 1
        elif pattern[index] == "?":
            expression, index = expression + r"[^/]", index + 1
        else:
            expression, index = expression + re.escape(pattern[index]), index + 1
    return re.compile(expression)


def first_match(patterns: list[str], changed: list[str]) -> str | None:
    expressions = [pattern_expression(pattern) for pattern in patterns]
    return next((path for path in changed if any(expression.fullmatch(path) for expression in expressions)), None)


def base_configuration(root: Path, start: str | None) -> dict | None:
    """The configuration file at the start of the comparison, read without the schema; None when it has none to read."""
    if start is None:
        return None
    shown = git(root, "show", f"{start}:{CONFIGURATION}")
    if shown.returncode != 0:
        return None
    try:
        return read_configuration(shown.stdout)
    except PlanError:
        return None


def stated_parts(configuration: dict | None) -> dict:
    parts = configuration.get("parts") if configuration else None
    return parts if isinstance(parts, dict) else {}


def registered_workflows(configuration: dict | None) -> list[str]:
    entries = configuration.get("local-workflows") if configuration else None
    return [entry["workflow"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("workflow"), str)] if isinstance(entries, list) else []


@dataclass(frozen=True)
class ResolvedChange:
    """The commits and paths over which a run decides."""
    base: str | None  # the commit whose configuration file the plan compares with: on a landing the landing base
    start: str | None  # the commit from which the parts are selected: on a landing the last passed commit
    changed: list[str] | None  # the paths that differ between ``start`` and the head
    landing: Lookup | None = None


def read_landing(path: str) -> Lookup | None:
    """The push lookup document written by ``suite_selection.py lookup``, or None when absent or unreadable."""
    import landing_lookup

    try:
        return landing_lookup.read_lookup(Path(path))
    except landing_lookup.RecordError:
        return None


def read_shared(path: str | None) -> SharedLookup | None:
    """The shared lookup document written by ``suite_selection.py shared-lookup``, or None when absent or unreadable."""
    if not path:
        return None
    import landing_lookup

    try:
        return landing_lookup.read_shared_lookup(Path(path))
    except landing_lookup.RecordError:
        return None


def resolve_change(root: Path, base: str | None, head: str | None, compare: str, lookup: str | None) -> ResolvedChange:
    if lookup is not None:
        landing = read_landing(lookup)
        if landing is None:
            return ResolvedChange(None, None, None)
        start = comparison_start(root, landing.last_passed.commit if landing.last_passed else None, landing.head, "direct")
        return ResolvedChange(comparison_start(root, landing.landing_base, landing.head, "direct"), start,
                              changed_files(root, start, landing.head) if start else None, landing)
    start = comparison_start(root, base, head, compare)
    changed = changed_files(root, start, head) if start and head else None
    return ResolvedChange(start if changed is not None else None, start, changed)


# --- the plan -------------------------------------------------------------------------------------------------------


def supports_paths(name: str, version: SchemaVersion) -> bool:
    """Whether the schema of part ``name`` declares a ``paths`` property."""
    part_schema = version.schema["properties"]["parts"]["properties"].get(name)
    return isinstance(part_schema, dict) and "paths" in part_schema.get("properties", {})


def declared_input_patterns(name: str, config: dict) -> list[str]:
    """Input path patterns implied by a part's declared project, working directory, install file, or script."""
    patterns: list[str] = []
    script = config.get("script")
    if isinstance(script, str) and script:
        patterns.append(normalize_path(script))
    projects = config.get("projects")
    if isinstance(projects, list):
        for project in projects:
            if not isinstance(project, dict):
                continue
            if file := normalize_path(project.get("project")):
                patterns.extend((file, file + "/"))
            folder = normalize_path(project.get("working-directory"))
            prefix = folder + "/" if folder else ""
            if folder:
                patterns.append(prefix)
            elif name == NODE_TEST:
                patterns.extend(("package.json", "package-lock.json", ".nvmrc"))
            install = project.get("install")
            if isinstance(install, str) and install:
                if install.endswith(".txt"):
                    patterns.append(prefix + normalize_path(install))
                else:
                    patterns.extend(prefix + manifest for manifest in ("pyproject.toml", "setup.py", "setup.cfg"))
    return list(dict.fromkeys(patterns))


# The configuration files that a part's tools find by themselves in a project's folder or a parent of it, in lower
# case: Windows runners ignore the case of a name, and NuGet accepts several spellings on Linux.
POSTCSS_SCRIPT_EXTENSIONS = ("ts", "cts", "mts", "js", "cjs", "mjs")
DOTNET_INPUT_NAMES = frozenset({
    "global.json", "nuget.config", ".editorconfig", ".globalconfig",
    "directory.build.props", "directory.build.targets", "directory.build.rsp", "directory.packages.props",
    "directory.solution.props", "directory.solution.targets",
})
IMPLIED_INPUT_NAMES: dict[str, frozenset[str]] = {
    DOTNET_BUILD: DOTNET_INPUT_NAMES,
    DOTNET_TEST: DOTNET_INPUT_NAMES,
    PYTHON_TEST: frozenset({
        "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg", "conftest.py",
    }),
    PYTHON_VERIFY: frozenset({"pyproject.toml", "ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini", "setup.cfg"}),
    NODE_TEST: frozenset({
        "package.json", ".browserslistrc", "browserslist",
        ".postcssrc", ".postcssrc.json", ".postcssrc.yaml", ".postcssrc.yml", "postcss.config.json",
        *(f"{stem}.{extension}" for stem in (".postcssrc", "postcss.config") for extension in POSTCSS_SCRIPT_EXTENSIONS),
    }),
}


def implied_inputs(name: str, project: dict) -> set[tuple[str, str]]:
    """The files that the tools of part ``name`` look for by themselves for ``project``, whether they exist or not:
    each as its folder and its name in lower case."""
    file = project.get("project")
    folder = normalize_path(file.rpartition("/")[0] if isinstance(file, str) else project.get("working-directory"))
    found = {(ancestor, implied) for ancestor in directory_ancestors(folder) for implied in IMPLIED_INPUT_NAMES.get(name, ())}
    if isinstance(file, str) and file.lower().endswith((".sln", ".slnx")):
        solution = file.rpartition("/")[2].lower().rpartition(".")[0]
        found |= {(folder, f"{hook}.{solution}.{extension}.targets") for hook in ("before", "after") for extension in ("sln", "slnx")}
    return found


def part_inputs(name: str, config: dict, paths: Iterable[str]) -> list[str]:
    """Those of ``paths`` that are inputs of the part: they match its ``paths``, or its configuration declares or implies them."""
    if name == DOTNET_VERIFY:
        return dotnet_verify_inputs(paths, normalize_path(config.get("working-directory", ".")))
    if name == FS25_VERIFY:
        directory = config.get("working-directory", ".")
        prefix = "" if directory == "." else f"{directory}/"
        package = {prefix + file for file in config["files"]}
        return [path for path in paths if path in package]
    expressions = [pattern_expression(pattern) for pattern in (*config.get("paths", ()), *declared_input_patterns(name, config))]
    implied = set().union(*(implied_inputs(name, project) for project in config.get("projects", ())))
    found = []
    for path in paths:
        folder, _, file = path.rpartition("/")
        if (folder, file.lower()) in implied or any(expression.fullmatch(path) for expression in expressions):
            found.append(path)
    return found


def tracked_files(root: Path) -> set[str] | None:
    """The tracked files of the checkout at ``root``, or None when Git cannot list them."""
    listing = git(root, "ls-files", "-z")
    if listing.returncode != 0:
        return None
    return {path for path in listing.stdout.split("\0") if path}


def unmatched_paths(parts: dict, workflow_parts: list[str], tracked: set[str] | None) -> dict[str, list[str]]:
    """Per switched-on part, each pattern in its ``paths`` that matches no tracked file."""
    if tracked is None:
        return {}
    unmatched: dict[str, list[str]] = {}
    for name in workflow_parts:
        patterns = parts.get(name, {}).get("paths")
        if not isinstance(patterns, list):
            continue
        missing = [pattern for pattern in patterns if not any(pattern_expression(pattern).fullmatch(path) for path in tracked)]
        if missing:
            unmatched[name] = missing
    return unmatched


# The plan's own fallbacks to running more, by the kind of the first cause of a part's decision: the counted reason that
# the plan adds to the fallbacks of the suite selection, as the suite selection counts its own (``reuse.fallback_notice``).
PLAN_FALLBACKS = {
    DIGESTS_UNKNOWN: "unreadable-shared-digests",
    CHANGED_FILES_UNKNOWN: "changed-files-unknown",
    CUSTOM_FORMATTER: "dotnet-verify-custom-formatter",
    UNREADABLE_CONFIGURATION: "dotnet-verify-unreadable-config",
}
# A script of ``powershell-test`` without ``paths`` counts too; a part without them is a departure.
SCRIPT_FALLBACKS = PLAN_FALLBACKS | {UNKNOWN_INPUTS: "inputs-unknown"}
DOTNET_VERIFY_EXTENSIONS = (".cs", ".csx", ".config", ".csproj", ".props", ".slnx", ".targets", ".axaml", ".xaml", ".xml")
DOTNET_VERIFY_CONFIG_NAMES = frozenset({".csharpierrc", ".csharpierrc.json", ".csharpierrc.yaml", ".csharpierrc.yml", ".editorconfig"})
DOTNET_VERIFY_SCOPE_NAMES = DOTNET_VERIFY_CONFIG_NAMES | frozenset({".csharpierignore", ".gitignore"})


def normalize_path(value: object) -> str:
    """Repository-relative path without ``.`` segments and without leading or trailing slashes, or '' for the root."""
    if not isinstance(value, str):
        return ""
    segments = [segment for segment in value.split("/") if segment and segment != "."]
    return "/".join(segments)


def directory_ancestors(directory: str) -> tuple[str, ...]:
    """The directory itself and every ancestor up to repository root ('')."""
    if not directory:
        return ("",)
    parts = directory.split("/")
    return ("", *("/".join(parts[:index]) for index in range(1, len(parts) + 1)))


def path_in_directory(path: str, directory: str) -> bool:
    """Whether repository-relative ``path`` lies inside ``directory`` (or anywhere when ``directory`` is '')."""
    return bool(path) if not directory else path.startswith(directory + "/")


def dotnet_verify_inputs(paths: Iterable[str], directory: str) -> list[str]:
    """Those of ``paths`` that can affect ``dotnet-verify`` under ``directory``."""
    ancestors = set(directory_ancestors(directory))
    found = []
    tool_manifests = {".config/dotnet-tools.json" if not anc else f"{anc}/.config/dotnet-tools.json" for anc in ancestors}
    for path in paths:
        parent, _, name = path.rpartition("/")
        lower = name.lower()
        if (path_in_directory(path, directory) and lower.endswith(DOTNET_VERIFY_EXTENSIONS)
                or path in tool_manifests or (parent in ancestors and lower in ("nuget.config", "global.json"))
                or name in DOTNET_VERIFY_SCOPE_NAMES and (path_in_directory(path, directory) or parent in ancestors)):
            found.append(path)
    return found


def csharpierrc_has_custom_formatter(path: Path) -> bool:
    """Whether a CSharpier configuration file sets ``formatter`` in ``overrides``; raises on unreadable or malformed input."""
    text = path.read_text(encoding="utf-8-sig")
    stripped = text.lstrip()
    if path.name == ".csharpierrc.json":
        document: object = json.loads(text)
    elif not stripped:
        document = None
    elif stripped.startswith("{"):
        document = json.loads(text)
    else:
        document = parse_yaml(text)
    if document is None:
        return False
    if not isinstance(document, dict):
        raise ValueError(f"{path.name} must be a mapping")
    overrides = next((value for key, value in document.items() if isinstance(key, str) and key.lower() == "overrides"), None)
    if overrides is None:
        return False
    if not isinstance(overrides, list):
        raise ValueError(f"{path.name}: overrides must be a list")
    for entry in overrides:
        if not isinstance(entry, dict):
            raise ValueError(f"{path.name}: each override must be a mapping")
        for key, value in entry.items():
            if isinstance(key, str) and key.lower() == "formatter" and value is not None:
                if not isinstance(value, str) or value.strip():
                    return True
    return False


def editorconfig_has_custom_formatter(path: Path) -> bool:
    """Whether an ``.editorconfig`` sets ``csharpier_formatter``; raises on unreadable input."""
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";", "[")):
            continue
        key, separator, value = stripped.partition("=")
        if separator and key.strip().lower() == "csharpier_formatter" and value.strip():
            return True
    return False


def dotnet_verify_config_fallbacks(root: Path | None, directory: str, tracked: set[str] | None) -> list[Cause]:
    """The causes of a conservative fallback: each active CSharpier or EditorConfig file that configures a custom formatter
    or cannot be read. Empty when default extension selection is sound."""
    if root is None or tracked is None:
        return [Cause(UNREADABLE_CONFIGURATION)]
    resolved_root = root.resolve()
    ancestors = set(directory_ancestors(directory))
    active = sorted(
        path for path in tracked
        if path.rpartition("/")[2] in DOTNET_VERIFY_CONFIG_NAMES
        and (path_in_directory(path, directory) or path.rpartition("/")[0] in ancestors)
    )
    found = []
    for relative in active:
        candidate = root / relative
        try:
            resolved = candidate.resolve()
            if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
                found.append(Cause(UNREADABLE_CONFIGURATION, relative))
                continue
            has_custom = (editorconfig_has_custom_formatter(resolved)
                          if candidate.name == ".editorconfig"
                          else csharpierrc_has_custom_formatter(resolved))
        except (OSError, RuntimeError, UnicodeDecodeError, ValueError, YamlError):
            found.append(Cause(UNREADABLE_CONFIGURATION, relative))
            continue
        if has_custom:
            found.append(Cause(CUSTOM_FORMATTER, relative))
    return found


def shared_code(name: str, parts: dict) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The digests and the shared files of what the job of part ``name`` runs under the configuration ``parts``."""
    digests, inputs = PART_DIGESTS.get(name, ()), PART_SHARED_INPUTS.get(name, ())
    if name == PYTHON_TEST:
        test_projects, _ = fold_python_projects(parts.get(PYTHON_VERIFY, {}).get("projects", []), parts[name]["projects"])
        if not any(project.get("verify") for project in test_projects):
            digests = tuple(digest for digest in digests if digest != LANGUAGE_STEP_DIGEST)
            inputs = tuple(path for path in inputs if path not in LANGUAGE_STEP_SHARED_INPUTS)
    return digests, inputs


UNAFFECTED_REASONS = {DOTNET_VERIFY: "no CSharpier input changed", FS25_VERIFY: "no declared package file changed",
                      POWERSHELL_TEST: "no changed path matches its inputs"}


@dataclass(frozen=True)
class PartCheck:
    """What the plan selects and takes over as one, under a reuse key of its own: a part, or one script of ``powershell-test``."""
    part: str
    script: str | None
    config: dict  # of the part, or of the script alone
    digests: tuple[str, ...]
    shared_inputs: tuple[str, ...]

    def stated_in(self, parts: dict) -> object:
        """The configuration of this check among the parts that some commit states."""
        config = parts.get(self.part)
        return config if self.script is None else script_entries(config).get(self.script)


class PartChange(NamedTuple):
    """What changed between two commits: the paths, None when they are unknown, and the parts that each commit states."""
    paths: list[str] | None
    before: dict
    after: dict


def part_checks(name: str, parts: dict) -> list[PartCheck]:
    """The checks of a stated part, in configuration order."""
    configs = script_entries(parts[name]) if name == POWERSHELL_TEST else {None: parts[name]}
    return [PartCheck(name, script, config, *shared_code(name, parts)) for script, config in configs.items()]


def check_inputs(check: PartCheck, root: Path, paths: Iterable[str]) -> list[str]:
    """Those of ``paths`` that are inputs of the check. The selection asks this of the changed paths and the reuse key of
    the tracked ones."""
    if check.script is None:
        return part_inputs(check.part, check.config, paths)
    try:
        target = (root / check.script).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        target = check.script
    expressions = [pattern_expression(pattern) for pattern in check.config.get("paths", ())]
    return [path for path in paths if path in (check.script, target) or check.script.startswith(path + "/")
            or any(expression.fullmatch(path) for expression in expressions)]


def unknown_inputs(check: PartCheck, root: Path, tracked: set[str] | None) -> list[Cause]:
    """Why the configuration does not declare all inputs of the check, so that its input is the whole tree; empty when it does."""
    if check.part == DOTNET_VERIFY:
        return dotnet_verify_config_fallbacks(root, normalize_path(check.config.get("working-directory", ".")), tracked)
    return [] if check.part == FS25_VERIFY or "paths" in check.config else [Cause(UNKNOWN_INPUTS)]


def affecting_change(check: PartCheck, change: PartChange, root: Path, tracked: set[str] | None) -> list[Cause]:
    """Why the change can affect the check, empty when it cannot. A fallback of ``dotnet-verify`` comes last, since the plan
    counts it only when nothing else runs the check."""
    unknown = unknown_inputs(check, root, tracked)
    if change.paths is None:
        found = [Cause(CHANGED_FILES_UNKNOWN)]
    else:
        found = [Cause(CHANGED_FILE, CONFIGURATION, f"changed the configuration of the {'part' if check.script is None else 'script'}")] \
            if check.stated_in(change.before) != check.stated_in(change.after) else []
        found += [Cause(CHANGED_FILE, path) for path in (*check_inputs(check, root, change.paths), *changed_shared_inputs(check.shared_inputs, change.paths))]
    return [*found, *unknown] if check.part == DOTNET_VERIFY else [*unknown, *found]


def run_causes(check: PartCheck, change: PartChange, landing: Lookup | None, moved: frozenset[str] | None, root: Path,
               tracked: set[str] | None) -> tuple[Cause, ...]:
    """Why the check is selected, empty when it is not. ``moved`` holds the shared CI digests that differ from those of
    the default branch's last passed run, None when they cannot be compared."""
    if landing is not None and landing.last_passed is None:
        return (Cause(NO_LAST_PASSED_COMMIT),)
    digests = ([Cause(DIGESTS_UNKNOWN, digest) for digest in check.digests] if moved is None
               else [Cause(MOVED_DIGEST, digest) for digest in check.digests if digest in moved])
    return merged(digests, affecting_change(check, change, root, tracked))


def part_key(check: PartCheck, digests: dict[str, str], unknown: bool, files: dict[str, str], tree: str) -> str | None:
    """The reuse key of a check: its configuration without ``paths``, the content of its inputs in the tested tree and the
    shared CI digests of what its job runs, which hold the runner label unless the configuration states one. The input of
    a check with ``unknown`` inputs is the whole tree. None when a digest is missing, since the key would not cover it."""
    import reuse

    if not check.digests or not set(check.digests) <= set(digests):
        return None
    return reuse.content_digest({
        "part": check.part,
        "configuration": {name: value for name, value in check.config.items() if name != "paths"},
        "inputs": {"tree": tree} if unknown else {"files": [[path, files[path]] for path in sorted(files)]},
        "digests": {name: digests[name] for name in check.digests},
    })


@dataclass
class PartPasses:
    """The passes of the parts for the record that the run stores, by reuse key."""
    keys: dict[str, list[str]] = field(default_factory=dict)  # per running check the jobs that must all pass for its pass
    reused: dict[str, int] = field(default_factory=dict)  # each pass taken over or carried on, with the run that earned it
    # Each reason why a record could not be read, with the detail of its notice, or None when the shared lookup gave that notice.
    fallbacks: dict[str, str | None] = field(default_factory=dict)


class RecordOptions(NamedTuple):
    """The records from which the parts take over passes."""
    results: str | None  # the pull request's
    default: str


def take_over_passes(root: Path, decided: list[tuple[PartCheck, dict]], records: RecordOptions, change: ResolvedChange,
                     re_run: bool, digests: dict[str, str], tracked: set[str] | None) -> tuple[PartPasses, dict[str, tuple[PartCheck, dict]]]:
    """Switch off each selected check whose pass a record holds, and return those passes with every check by its key. With
    ``re_run`` no check takes over a pass."""
    import reuse

    entries, tree = reuse.tree_entries(root), reuse.tree_id(root, "HEAD")

    def key_under(check: PartCheck, digests: dict[str, str]) -> str | None:
        inputs = {path: entries[path] for path in check_inputs(check, root, entries)}
        return part_key(check, digests, bool(unknown_inputs(check, root, tracked)), inputs, tree)

    keyed: dict[str, tuple[PartCheck, dict]] = {}
    for check, decision in decided:
        key = key_under(check, digests)
        if key is not None:
            keyed[key] = check, decision
            if decision["run"]:
                decision["key"] = key

    def earlier_keys(earlier: dict[str, str]) -> dict[str, reuse.EarlierKey]:
        """The keys under other digests of the checks whose own shared code did not change: that code is an input of
        their own in this repository, and only their digest holds it. Empty when the changed files are unknown."""
        if change.changed is None:
            return {}
        return {key: reuse.EarlierKey(then, [name for name in check.digests if digests[name] != earlier.get(name)])
                for key, (check, decision) in keyed.items()
                if (then := key_under(check, earlier)) is not None and not changed_shared_inputs(check.shared_inputs, change.changed)}

    def affected(base: str, head: str) -> set[str]:
        newer = PartChange(changed_files(root, base, head), stated_parts(base_configuration(root, base)), stated_parts(base_configuration(root, head)))
        return {key for key, (check, _) in keyed.items() if affecting_change(check, newer, root, tracked)}

    passes = PartPasses()
    default, reason, detail = reuse.read_default_record(Path(records.default))
    if reason is not None:
        passes.fallbacks[reason] = detail
    pull_request = None
    if records.results is not None:
        pull_request, reason, detail = reuse.read_pr_record_safe(Path(records.results), change.landing)
        if reason is not None:
            passes.fallbacks[reason] = detail
    selected = [key for key, (_, decision) in keyed.items() if decision["run"]]
    reused = reuse.reused_passes(root, change.landing, selected, keyed, default, pull_request, affected, digests,
                                 re_run=re_run, earlier_keys=earlier_keys)
    for key, run in reused.taken_over.items():
        keyed[key][1].update({"run": False, "reused": True, "reused-run": run})
    for key, passed in reused.other_digests.items():
        keyed[key][1]["passed-under-other-digests"] = passed.document()
    passes.reused = reused.taken_over | reused.carried
    return passes, keyed


def own_fallbacks(decisions: dict) -> list[tuple[str, str]]:
    """The plan's own fallbacks, one per running part or script whose first cause is a fallback to running it: the counted
    reason and the detail of its notice, in the order of the parts."""
    found = []
    for name, entry in decisions.items():
        rows = [(f"`{name}` runs `{script}`", row, SCRIPT_FALLBACKS) for script, row in entry["scripts"].items()] if "scripts" in entry \
            else [(f"`{name}` runs", entry, PLAN_FALLBACKS)]
        for label, row, counted in rows:
            causes = read_causes(row)
            if row["run"] and causes and causes[0].kind in counted:
                found.append((counted[causes[0].kind], f"{label}: {causes[0].text}"))
    return found


def script_entries(config: object) -> dict[str, dict]:
    """Index entries from a current or historical configuration by script path, in configuration order."""
    scripts = config.get("scripts") if isinstance(config, dict) else None
    if not isinstance(scripts, list):
        return {}
    return {entry["script"]: entry for entry in scripts if isinstance(entry, dict) and isinstance(entry.get("script"), str)}


def summarize_scripts(part: dict) -> None:
    """Give ``powershell-test`` the decision that follows from those of its scripts, and its job only the selected paths."""
    scripts = part["scripts"]
    selected = [script for script, decision in scripts.items() if decision["run"]]
    reused = sum(decision.get("reused", False) for decision in scripts.values())
    part.update({"run": bool(selected), "reason": f"selected {len(selected)} of {len(scripts)} scripts" + (f"; passes taken over: {reused}" if reused else ""),
                 "selected-scripts": selected})
    if reused and not selected:
        part["reused"] = True


def read_hygiene_fallbacks(path: str | None) -> dict[str, int]:
    """The hygiene fallbacks that ``hygiene.py changes --fallbacks`` counted by reason; none when the file is absent
    or unreadable."""
    if not path:
        return {}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {name: count for name, count in raw.items()
            if isinstance(name, str) and isinstance(count, int) and not isinstance(count, bool) and count > 0}


def fallback_notice(reason: str, detail: str) -> str:
    """The notice of one fallback, in the form of the suite selection's ``reuse.fallback_notice``."""
    return f"::notice title=ci-fallback::{reason}: {detail}"


def read_unit_decisions(path: str | None) -> dict | None:
    """The per-unit selection decisions written by ``suite_selection.py select --unit-decisions``, or None."""
    if not path:
        return None
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("run"), bool) or not isinstance(raw.get("units"), dict):
        return None
    return raw


def fold_python_projects(verify_projects: list[dict], test_projects: list[dict]) -> tuple[list[dict], list[dict]]:
    """The python-test projects, each with ``verify`` where its job also runs the language step for a matching
    python-verify project, and the python-verify projects that match none."""
    folded = [dict(project) for project in test_projects]
    remaining = []
    for verify_project in verify_projects:
        for test_project in folded:
            if (
                not test_project.get("verify")
                and test_project.get("runner-label", DEFAULT_RUNNER_LABEL) == DEFAULT_RUNNER_LABEL
                and test_project.get("python-version") == verify_project.get("python-version")
                and test_project.get("working-directory", ".") == verify_project.get("working-directory", ".")
                and verify_project.get("install", "") in ("", test_project.get("install", ""))
            ):
                test_project["verify"] = True
                test_project["format-check"] = bool(verify_project.get("format-check", False))
                break
        else:
            remaining.append(verify_project)
    return folded, remaining


def combine_python_projects(decisions: dict) -> list[str]:
    """Fold matching python-verify projects into python-test so each Python project installs once per run. Returns the jobs
    that together run the projects of python-verify."""
    verify, test = decisions.get(PYTHON_VERIFY), decisions.get(PYTHON_TEST)
    if not (verify and verify.get("run") and test and test.get("run")):
        return [PYTHON_VERIFY]
    verify_projects = verify.get("config", {}).get("projects")
    test_projects = test.get("config", {}).get("projects")
    if not isinstance(verify_projects, list) or not isinstance(test_projects, list):
        return [PYTHON_VERIFY]
    folded, remaining = fold_python_projects(verify_projects, test_projects)
    if len(remaining) == len(verify_projects):
        return [PYTHON_VERIFY]
    test["config"] = {**test["config"], "projects": folded}
    verify["config"] = {**verify["config"], "projects": remaining}
    if remaining:
        return [PYTHON_VERIFY, PYTHON_TEST]
    verify["run"] = False
    verify["combined-into"] = PYTHON_TEST
    return [PYTHON_TEST]


def dotnet_build_jobs(projects: list[dict]) -> list[dict]:
    """The jobs of dotnet-build in the order of their first projects: one per SDK version and runner, since the start of a
    job can cost more than a small build. A job names its runner only when it is not the default one."""
    jobs: dict[tuple[str, str], dict] = {}
    for project in projects:
        sdk_version, runner = project["sdk-version"], project.get("runner-label", DEFAULT_RUNNER_LABEL)
        job = jobs.setdefault((sdk_version, runner), {"sdk-version": sdk_version, "projects": []})
        if runner != DEFAULT_RUNNER_LABEL:
            job["runner-label"] = runner
        job["projects"].append({name: value for name, value in project.items() if name not in ("sdk-version", "runner-label")})
    return list(jobs.values())


def github_get(api_url: str, repository: str, token: str | None, path: str, timeout: float = API_TIMEOUT) -> object:
    """Read one JSON endpoint under ``repos/<repository>/<path>``."""
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{api_url.rstrip('/')}/repos/{repository}/{path}", headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - the API host of the run
        return json.loads(response.read().decode("utf-8"))


def short_job_name(job: dict) -> str:
    return str(job.get("name", "")).rsplit(" / ", 1)[-1]


def code_plan_name(pull_request: int) -> str:
    return f"plan (PR #{pull_request})"


def code_run_identity(jobs: list[dict], pull_request: int) -> bool | None:
    """True for a code plan, false for an edit or a different PR, None before identification."""
    for job in jobs:
        name = short_job_name(job)
        if name == EDIT_PLAN_JOB:
            return False
        if name.startswith("plan (PR #"):
            return name == code_plan_name(pull_request)
        if name == PLAN_JOB:
            steps = {step.get("name"): step.get("conclusion") for step in (job.get("steps") or [])
                     if isinstance(step, dict)}
            if steps.get(RECORD_TREE_STEP) == "success" or steps.get(PLAN_CHANGES_STEP) == "success":
                return True
            if job.get("conclusion") == "success" and steps.get(PLAN_CHANGES_STEP) == "skipped":
                return False
            if steps.get(RECORD_TREE_STEP) == "skipped" and steps.get("Check the configuration file and decide which parts run") == "success":
                return False
    return None


def code_failures_of_run(run: dict, jobs: list[dict], verdict: dict, head: str, pull_request: int) -> list[str]:
    """Every non-title, non-reference failure in a completed code run of ``head``."""
    run_id = run.get("id")
    failures: list[str] = []
    title_or_ref_failed = False
    for job in jobs:
        job_name = str(job.get("name", ""))
        short_name = short_job_name(job)
        if short_name == code_plan_name(pull_request):
            short_name = PLAN_JOB
        if short_name == VERDICT_JOB:
            continue
        conclusion = job.get("conclusion")
        if short_name in (PLAN_JOB, HYGIENE_JOB):
            if conclusion in ("success", "skipped"):
                continue
            # The hygiene checks are one step to the API. The verdict of the run read their own outcomes, and it alone says
            # below whether only the title failed.
            allowed = (REFERENCES_STEP, HYGIENE_STEP) if short_name == PLAN_JOB else (HYGIENE_STEP,)
            bad_steps = [step.get("name") for step in (job.get("steps") or [])
                         if isinstance(step, dict) and step.get("conclusion") in (*FAILING_RESULTS, "action_required")]
            if conclusion == "failure" and bad_steps and all(step in allowed for step in bad_steps):
                title_or_ref_failed = True
            else:
                failed_checks = [step for step in bad_steps if isinstance(step, str) and step not in allowed]
                if failed_checks:
                    failures.extend(f"`{step}` in `{job_name}` failed in run {run_id}" for step in failed_checks)
                else:
                    failures.append(f"`{job_name}` ended {conclusion} in run {run_id}")
        elif conclusion not in ("success", "skipped"):
            failures.append(f"`{job_name}` ended {conclusion} in run {run_id}")
    if not failures and (verdict.get("conclusion") != "success" or run.get("conclusion") != "success"):
        only_text_failed = title_or_ref_failed and any(
            isinstance(step, dict) and step.get("name") == TEXT_ONLY_FAILURE_STEP and step.get("conclusion") == "success"
            for step in (verdict.get("steps") or [])
        )
        if not only_text_failed:
            failures.append(f"code run {run_id} for `{head}` did not pass its verdict or establish that only pull request text checks failed")
    return failures


def wait_for_code_results(head: str, pull_request: int, workflow_ref: str, run_id: str) -> dict:
    """Wait for the latest eligible run and its verdict, without mistaking an unclassified run for code."""
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    token = os.environ.get("GITHUB_TOKEN") or None
    if not head or not repository or pull_request < 1:
        return {"run_id": None, "passed": False, "failures": ["the code results of the head could not be looked up: missing repository, head or pull request"]}
    workflow_file = workflow_ref.split("@", 1)[0].rsplit("/", 1)[-1] if workflow_ref else "ci.yml"
    path = f"actions/workflows/{urllib.parse.quote(workflow_file)}/runs?head_sha={urllib.parse.quote(head)}&event=pull_request&per_page=100"
    start = monotonic()
    deadline = start + 60 * code_wait_minutes()
    no_code = f"no eligible code run found for pull request #{pull_request} at `{head}`"
    detail = no_code
    candidate = None
    try:
        while monotonic() < deadline:
            try:
                result, detail, candidate = read_code_result(api_url, repository, token, path, deadline, head, pull_request, run_id)
            except urllib.error.HTTPError as error:
                if error.code not in (408, 429) and error.code < 500:
                    raise
                detail = f"the Actions API answered HTTP {error.code}"
            except (urllib.error.URLError, OSError) as error:
                detail = f"the Actions API could not be read: {error}"
            else:
                if result is not None and monotonic() < deadline:
                    return result
                if not detail and monotonic() >= start + DISCOVERY_SECONDS:
                    return {"run_id": None, "passed": False, "failures": [no_code]}
            remaining = deadline - monotonic()
            if remaining > 0:
                sleep(min(POLL_SECONDS, remaining))
    except (urllib.error.HTTPError, ValueError) as error:
        return {"run_id": candidate, "passed": False, "failures": [f"the code results of `{head}` could not be looked up: {error}"]}
    return {"run_id": candidate, "passed": False, "failures": [f"the wait for code results of `{head}` expired after {code_wait_minutes()} minutes: {detail or no_code}"]}


def read_code_result(api_url: str, repository: str, token: str | None, path: str, deadline: float, head: str,
                     pull_request: int, own_run_id: str) -> tuple[dict | None, str, int | None]:
    def get(endpoint: str) -> object:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return github_get(api_url, repository, token, endpoint, min(API_TIMEOUT, remaining))

    def items(endpoint: str, key: str) -> Iterator[dict]:
        seen = 0
        for page in range(1, 11):
            doc = get(endpoint if page == 1 else f"{endpoint}&page={page}")
            if not isinstance(doc, dict):
                raise ValueError(f"the Actions API returned no object for {endpoint}")
            rows = doc.get(key)
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError(f"the Actions API returned invalid {key} for {endpoint}")
            yield from rows
            seen += len(rows)
            total = doc.get("total_count")
            if len(rows) < 100 or (isinstance(total, int) and seen >= total):
                return
        raise ValueError(f"the Actions API returned too many {key} for {endpoint}")

    for run in items(path, "workflow_runs"):
        run_id = run.get("id")
        if (not isinstance(run_id, int) or isinstance(run_id, bool) or str(run_id) == own_run_id
                or run.get("head_sha") != head or run.get("conclusion") == "cancelled"):
            continue
        associated = {pr.get("number") for pr in (run.get("pull_requests") or []) if isinstance(pr, dict)}
        if associated and pull_request not in associated:
            continue
        jobs = list(items(f"actions/runs/{run_id}/jobs?per_page=100", "jobs"))
        identity = code_run_identity(jobs, pull_request)
        if identity is False:
            continue
        if identity is None:
            detail = f"run {run_id} cannot be identified as a code run"
            if run.get("status") != "completed":
                return None, detail, None
            return {"run_id": None, "passed": False, "failures": [detail]}, detail, None
        if run.get("status") != "completed":
            return None, f"code run {run_id} is still {run.get('status')}", run_id
        verdict = next((job for job in jobs if short_job_name(job) == VERDICT_JOB), None)
        if verdict is None or verdict.get("status") != "completed":
            return None, f"code run {run_id} has no completed `ci / verdict`", run_id
        if not associated and not any(short_job_name(job) == code_plan_name(pull_request) for job in jobs):
            failure = verify_legacy_code_run(api_url, repository, token, run_id, pull_request, head)
            if failure:
                return {"run_id": run_id, "passed": False, "failures": [failure]}, failure, run_id
            if monotonic() >= deadline:
                return None, f"could not verify the pull request of code run {run_id} within the wait", run_id
        failures = code_failures_of_run(run, jobs, verdict, head, pull_request)
        if verdict.get("conclusion") not in ("success", "failure"):
            failures.append(f"`ci / verdict` ended {verdict.get('conclusion')} in code run {run_id}")
        return {"run_id": run_id, "passed": not failures, "failures": failures}, "", run_id
    return None, "", None


def red_base_text(workflow_ref: str, branch: str, base: str) -> str | None:
    """What a pull request says about its red base, or None when the base is not known to be red."""
    import landing_lookup

    found = landing_lookup.base_verdict(landing_lookup.environment_api(), Path(workflow_ref.split("@", 1)[0]).name, branch, base)
    if found is None or found.passed:
        return None
    return (f"The base {found.commit} of this pull request is red on `{branch}`. Its run {found.run_url} failed in {found.failed_text}. "
            "The verdict of this pull request does not cover these failures.")


def verify_legacy_code_run(api_url: str, repository: str, token: str | None,
                           run_id: int, pull_request: int, head: str) -> str:
    """Runs from before the plan name carried the PR number can prove it with their tested state."""
    import landing_lookup

    try:
        state, _, detail = landing_lookup.read_tested_state_artifact(landing_lookup.Api(api_url, repository, token), run_id, pull_request, head)
        if state is not None and state.get("run_id") != run_id:
            detail = f"the tested state of code run {run_id} names a different run"
    except landing_lookup.ApiError as error:
        detail = f"the tested state of code run {run_id} could not be read: {error}"
    return detail


def code_wait_minutes() -> int:
    """Bound the longest dependency chain of a code run, with time for runner handoffs."""
    timeouts = JOB_TIMEOUT_MINUTES
    parts = max(DEFAULT_JOB_TIMEOUT_MINUTES, *(minutes for name, minutes in timeouts.items()
                                               if name not in (PLAN_JOB, VERDICT_JOB, WAIT_FOR_CODE_JOB)))
    return timeouts[PLAN_JOB] + parts + timeouts[VERDICT_JOB] + 5


def job_timeouts(version: SchemaVersion, workflow: str) -> dict[str, int]:
    """The timeout-minutes limit for every job of ``workflow``."""
    timeouts: dict[str, int] = {PLAN_JOB: JOB_TIMEOUT_MINUTES[PLAN_JOB]}
    for name in version.parts_of(workflow):
        if workflow == PIPELINE and name == SUITE_SELECTION_JOB:
            timeouts[SUITE_SELECTION_LINUX] = JOB_TIMEOUT_MINUTES[SUITE_SELECTION_LINUX]
            timeouts[SUITE_SELECTION_WINDOWS] = JOB_TIMEOUT_MINUTES[SUITE_SELECTION_WINDOWS]
        else:
            timeouts[name] = JOB_TIMEOUT_MINUTES.get(name, DEFAULT_JOB_TIMEOUT_MINUTES)
    if workflow == PIPELINE:
        timeouts[VERDICT_JOB] = JOB_TIMEOUT_MINUTES[VERDICT_JOB]
    return timeouts


def commits_document(change: ResolvedChange, head: str | None) -> dict:
    """The commits that the run compared, and on a landing what the push lookup found."""
    found = change.landing
    lookup = None if found is None else {
        "case": found.case, "landing-base": found.landing_base, "pull-request": found.pull_request, "tested-base": found.tested_base,
        "tested-run": found.tested_run, "last-passed": {"commit": found.last_passed.commit, "run": found.last_passed.run} if found.last_passed is not None else None,
    }
    return {"commits": {"from": change.start, "to": found.head if found is not None else head}, "lookup": lookup}


def digests_document(shared: SharedLookup) -> dict:
    """The shared CI digests of the run, and those that differ from the digests of the default branch's last passed run
    with both values; ``digests`` in ``moved-digests`` is null when that run's digests are not known."""
    moved = shared.moved_digests()
    previous = shared.previous or {}
    return {"digests": shared.digests, "moved-digests": {
        "commit": shared.commit, "run": shared.run,
        "digests": None if moved is None else {name: {"old": previous.get(name), "new": shared.digests.get(name)} for name in sorted(moved)}}}


# The fields that only the stored document holds. The job output leaves them out, since jobs read it into an environment
# variable, which Linux limits to 128 KiB.
DOCUMENT_FIELDS = frozenset({"format", "event", "run-attempt", "commits", "lookup", "digests", "moved-digests", "units", "language-steps", "shards", "windows"})
DOCUMENT_ROW_FIELDS = frozenset({"causes", "key", "passed-under-other-digests", "combined-into", "taken-over"})


def job_output(plan: dict) -> dict:
    """The plan as the jobs and the verdict read it: the decisions on the parts, each with its reason in one line."""
    def brief(row: dict) -> dict:
        short = {name: value for name, value in row.items() if name not in DOCUMENT_ROW_FIELDS} | {"reason": row_text(row)}
        if "scripts" in row:
            short["scripts"] = {script: brief(decision) for script, decision in row["scripts"].items()}
        return short

    return {name: value for name, value in plan.items() if name not in DOCUMENT_FIELDS} | {"parts": {name: brief(part) for name, part in plan["parts"].items()}}


def make_plan(root: Path, versions: dict[int, SchemaVersion], base: str | None, head: str | None, compare: str,
              workflow: str = PIPELINE, lookup: str | None = None, unit_decisions: str | None = None,
              event: str = "", event_action: str = "",
              iso_week: int | None = None, shared_lookup: str | None = None, hygiene_fallbacks: str | None = None,
              records: RecordOptions | None = None, run_attempt: int = 1, hygiene_taken_over: dict[str, int] | None = None) -> tuple[dict, PartPasses | None]:
    """The plan document, and with ``records`` the passes of the parts for the record that the run stores."""
    path = root / CONFIGURATION
    if not path.is_file():
        raise PlanError(f"{CONFIGURATION} does not exist. The smallest valid file is the line `version: {max(versions)}`.")
    configuration, version = checked_configuration(path.read_text(encoding="utf-8"), versions)
    change = resolve_change(root, base, head, compare, lookup)
    before = base_configuration(root, change.base)
    parts, base_parts = stated_parts(configuration), stated_parts(before)
    since = PartChange(change.changed, base_parts if change.start == change.base else stated_parts(base_configuration(root, change.start)), parts)
    workflow_parts = version.parts_of(workflow)
    shared = read_shared(shared_lookup)
    moved = frozenset() if not shared_lookup else shared.moved_digests() if shared is not None else None
    departures: list[dict] = [
        {"part": name, "reason": INPUTS_UNKNOWN_REASON}
        for name in workflow_parts
        if name in parts and supports_paths(name, version) and parts[name].get("paths") is None
    ]
    if POWERSHELL_TEST in workflow_parts:
        departures += [{"part": POWERSHELL_TEST, "script": script, "reason": INPUTS_UNKNOWN_REASON}
                       for script, entry in script_entries(parts.get(POWERSHELL_TEST)).items() if "paths" not in entry]
    edited = event == "pull_request" and event_action == "edited" and workflow == PIPELINE
    needs_tracked = (
        any(isinstance(parts.get(name, {}).get("paths"), list) for name in workflow_parts)
        or (not edited and DOTNET_VERIFY in workflow_parts and DOTNET_VERIFY in parts)
    )
    tracked = tracked_files(root) if needs_tracked else None
    unmatched = unmatched_paths(parts, workflow_parts, tracked)
    decisions = {}
    passes = PartPasses() if records is not None and not edited else None
    if edited:
        for name in workflow_parts:
            if name == HYGIENE_JOB:
                entry: dict = {"run": True, "causes": documents([Cause(ALWAYS, why="title and description checks")]), "config": parts.get(name, {})}
            elif name not in parts:
                entry = {"run": False, "reason": "switched off", "config": {}}
            else:
                entry = {"run": False, "reason": "edited pull request", "config": parts.get(name, {})}
            if name in parts and "setups" in version.schema["properties"]["parts"]["properties"][name].get("properties", {}):
                entry["setups"] = [version.setups[setup] for setup in parts[name].get("setups", [])]
            if name == POWERSHELL_TEST and name in parts:
                entry["scripts"] = {script: {"run": False, "reason": entry["reason"]} for script in script_entries(parts[name])}
                entry["selected-scripts"] = []
            decisions[name] = entry
    else:
        decided: list[tuple[PartCheck, dict]] = []
        for name in workflow_parts:
            entry = {"run": True, "causes": documents([Cause(ALWAYS)])} if name in version.always else {"run": False, "reason": "switched off"}
            entry["config"] = parts.get(name, {})
            if name in parts and name not in version.always:
                if supports_paths(name, version) or name in UNAFFECTED_REASONS:
                    for check in part_checks(name, parts):
                        causes = run_causes(check, since, change.landing, moved, root, tracked)
                        decision = entry if check.script is None else entry.setdefault("scripts", {}).setdefault(check.script, {})
                        decision.pop("reason", None)
                        decision.update({"run": True, "causes": documents(causes)} if causes
                                        else {"run": False, "reason": UNAFFECTED_REASONS.get(name, "no changed path matches its paths")})
                        decided.append((check, decision))
                else:
                    del entry["reason"]
                    entry.update(run=True, causes=documents([Cause(SWITCHED_ON)]))
            if name in parts and "setups" in version.schema["properties"]["parts"]["properties"][name].get("properties", {}):
                entry["setups"] = [version.setups[setup] for setup in parts[name].get("setups", [])]
            decisions[name] = entry
        keyed: dict[str, tuple[PartCheck, dict]] = {}
        if records is not None and shared is not None:
            lookup_unreadable = lookup is not None and change.landing is None
            passes, keyed = take_over_passes(root, decided, records, change, run_attempt > 1 or lookup_unreadable, shared.digests, tracked)
            if shared.fallback in passes.fallbacks:
                passes.fallbacks[shared.fallback] = None
        running = {key: check.part for key, (check, decision) in keyed.items() if decision["run"]}
        verify_jobs = combine_python_projects(decisions)
        if passes is not None:
            passes.keys = {key: verify_jobs if part == PYTHON_VERIFY else [part] for key, part in running.items()}
        if decisions.get(DOTNET_BUILD, {}).get("run"):
            decisions[DOTNET_BUILD]["jobs"] = dotnet_build_jobs(parts[DOTNET_BUILD]["projects"])
        if "scripts" in decisions.get(POWERSHELL_TEST, {}):
            summarize_scripts(decisions[POWERSHELL_TEST])
        if workflow == AUTOMATION and event == "schedule" and FULL_RECORDING_JOB in decisions and decisions[FULL_RECORDING_JOB]["run"]:
            week = datetime.now(timezone.utc).isocalendar().week if iso_week is None else iso_week
            if week % 2 != 0:
                del decisions[FULL_RECORDING_JOB]["causes"]
                decisions[FULL_RECORDING_JOB].update(run=False, reason="odd ISO week")
        selected_units = read_unit_decisions(unit_decisions)
        if selected_units is not None and SUITE_SELECTION_JOB in decisions and SUITE_SELECTION_JOB in parts:
            suite_entry = decisions[SUITE_SELECTION_JOB]
            suite_entry["run"] = selected_units["run"]
            if selected_units.get("reason"):
                suite_entry.pop("causes", None)
                suite_entry["reason"] = selected_units["reason"]
            if not suite_entry["run"] and selected_units.get("reused") is True:
                suite_entry["reused"] = True
    if HYGIENE_JOB in decisions:
        # Hygiene needs no job of its own when no other job follows the plan; an edited pull request has the wait beside it.
        others = edited or any(entry["run"] for name, entry in decisions.items() if name != HYGIENE_JOB)
        decisions[HYGIENE_JOB]["job"] = HYGIENE_JOB if others else PLAN_JOB
        if hygiene_taken_over:
            decisions[HYGIENE_JOB]["taken-over"] = hygiene_taken_over
    known = registered_workflows(before)
    result: dict = {
        "format": PLAN_FORMAT,
        "version": version.version,
        "event": event,
        "run-attempt": run_attempt,
        **commits_document(change, head),
        "parts": decisions,
        "timeouts": job_timeouts(version, workflow),
        "departures": departures,
        "unmatched-paths": unmatched,
        "compared": change.base is not None,
        "switched-off": sorted(name for name in base_parts if name not in parts and name not in version.always),
        "local-workflows-added": [workflow for workflow in registered_workflows(configuration) if workflow not in known],
    }
    fallbacks: dict[str, int] = {}
    if not edited and (selected_units := read_unit_decisions(unit_decisions)) is not None:
        result["units"] = selected_units["units"]
        result.update({name: selected_units[name] for name in ("language-steps", "shards", "windows") if selected_units.get(name)})
        if isinstance(selected_units.get("fallbacks"), dict):
            fallbacks.update({name: count for name, count in selected_units["fallbacks"].items()
                              if isinstance(name, str) and isinstance(count, int) and count > 0})
    else:
        # Without a suite selection, which counts the fallbacks of the lookup and the records with its own, the plan counts them.
        fallbacks.update(dict.fromkeys(change.landing.fallbacks if change.landing is not None else (), 1))
        if passes is not None and passes.keys:
            fallbacks.update(dict.fromkeys(passes.fallbacks, 1))
    for reason, _ in own_fallbacks(decisions):
        fallbacks[reason] = fallbacks.get(reason, 0) + 1
    for reason, count in read_hygiene_fallbacks(hygiene_fallbacks).items():
        fallbacks[reason] = fallbacks.get(reason, 0) + count
    if fallbacks:
        result["fallbacks"] = dict(sorted(fallbacks.items()))
    if shared is not None:
        result.update(digests_document(shared))
    if edited:
        result["wait-for-code"] = True
        result["timeouts"][WAIT_FOR_CODE_JOB] = JOB_TIMEOUT_MINUTES[WAIT_FOR_CODE_JOB]
    return result, passes


def comparison_lines(plan: dict) -> list[str]:
    """What the configuration file weakens compared with the base: the parts switched off and the local workflows added."""
    if not plan.get("compared"):
        return ["The configuration file could not be compared with the base: the parts switched off and the local workflows registered by this change are unknown."]
    lines = []
    for title, items, none in (("Parts switched off compared with the base", plan.get("switched-off", []), "No part is switched off compared with the base."),
                               ("Local workflows registered compared with the base", plan.get("local-workflows-added", []),
                                "No local workflow is registered compared with the base.")):
        lines += [f"{title}:", "", *[f"- `{item}`" for item in items], ""] if items else [none, ""]
    return lines[:-1]


def run_status(decision: dict) -> str:
    return "yes" if decision.get("run") else "no (taken over)" if decision.get("reused") is True else "no"


def plan_markdown(plan: dict) -> str:
    lines = ["## Pipeline plan", "", f"`{CONFIGURATION}` matches schema version {plan['version']}.", "", "| Part | Runs | Reason |", "| --- | --- | --- |"]
    for name, part in plan["parts"].items():
        lines.append(f"| `{name}` | {run_status(part)} | {row_text(part)} |")
    scripts = plan["parts"].get(POWERSHELL_TEST, {}).get("scripts", {})
    if scripts:
        lines += ["", "### PowerShell scripts", "", "| Script | Runs | Reason |", "| --- | --- | --- |"]
        for script, decision in scripts.items():
            lines.append(f"| `{script}` | {run_status(decision)} | {row_text(decision)} |")
    units = plan.get("units")
    if isinstance(units, dict) and units:
        lines += ["", "### Units", "", "| Unit | Runs | Reason |", "| --- | --- | --- |"]
        for unit_name, unit in units.items():
            lines.append(f"| `{unit_name}` | {run_status(unit)} | {row_text(unit)} |")
    departures = plan.get("departures")
    if isinstance(departures, list) and departures:
        lines += ["", "### Departures", ""]
        lines += [f"- `{item['part']}`" + (f" `{item['script']}`" if "script" in item else "") + f": {item['reason']}"
                  for item in departures if isinstance(item, dict)]
    unmatched = plan.get("unmatched-paths")
    if isinstance(unmatched, dict) and unmatched:
        lines += ["", "### Unmatched paths", ""]
        for part_name, patterns in unmatched.items():
            for pattern in patterns:
                lines.append(f"- `{part_name}`: `{pattern}` matches no tracked file")
    if plan.get("wait-for-code"):
        lines += ["", "The verdict waits for the code results of this head."]
    fallbacks = plan.get("fallbacks")
    if isinstance(fallbacks, dict) and fallbacks:
        counts = ", ".join(f"`{name}` ({count})" for name, count in sorted(fallbacks.items()))
        lines += ["", f"Fallbacks: {counts}."]
    return "\n".join([*lines, "", *comparison_lines(plan)]) + "\n"


def append(path: str | None, text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8", newline="\n") as stream:
            stream.write(text)


def run_plan(options: argparse.Namespace) -> int:
    try:
        versions = schema_versions(Path(options.schemas))
        records = RecordOptions(options.results, options.default_record) if options.default_record else None
        plan, passes = make_plan(Path(options.root), versions, options.base, options.head, options.compare,
                                 options.shared_workflow, options.lookup, options.unit_decisions,
                                 options.event, options.event_action, options.iso_week,
                                 options.shared_lookup, options.hygiene_fallbacks, records, options.run_attempt,
                                 json.loads(options.hygiene_taken_over or "{}"))
    except (PlanError, SchemaError) as error:
        lines = str(error).splitlines()
        print(f"The plan failed: {CONFIGURATION} cannot be used.")
        print("\n".join(lines))
        append(options.summary, "\n".join(["## Pipeline plan", "", f"**Failed.** `{CONFIGURATION}` cannot be used:", "", *[f"- {line}" for line in lines]]) + "\n")
        return 1
    for name, part in plan["parts"].items():
        print(f"{name}: {'runs' if part['run'] else 'does not run'} ({row_text(part)})")
        for script, decision in part.get("scripts", {}).items():
            print(f"{name}: {script} {'runs' if decision['run'] else 'does not run'} ({row_text(decision)})")
    for departure in plan.get("departures", []):
        script = " " + departure["script"] if "script" in departure else ""
        print(f"departure: {departure['part']}{script} ({departure['reason']})")
    for reason, detail in own_fallbacks(plan["parts"]):
        print(fallback_notice(reason, detail))
    if passes is not None and passes.keys and "units" not in plan:
        for reason, detail in passes.fallbacks.items():
            if detail is not None:
                print(fallback_notice(reason, detail))
    for part_name, patterns in plan.get("unmatched-paths", {}).items():
        for pattern in patterns:
            print(f"unmatched path pattern: {part_name}: {pattern}")
    append(options.github_output, f"plan={json.dumps(job_output(plan), separators=(',', ':'))}\n")
    reads_record = any(plan["parts"].get(name, {}).get("config") for name in (*PART_DIGESTS, SUITE_SELECTION_JOB))
    append(options.github_output, f"reads-record={json.dumps(reads_record)}\n")
    if passes is not None:
        append(options.github_output, f"part-keys={json.dumps(passes.keys, separators=(',', ':'))}\n"
                                      f"reused-parts={json.dumps(passes.reused, separators=(',', ':'))}\n")
    if options.output:
        destination = Path(options.output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(plan, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
    append(options.summary, plan_markdown(plan))
    if options.event == "pull_request" and options.base and options.default_branch and options.workflow_ref:
        red_base = red_base_text(options.workflow_ref, options.default_branch, options.base)
        if red_base is not None:
            print(f"::notice title=red-default-branch::{red_base}")
            append(options.summary, f"\n{red_base}\n")
    return 0


def run_wait_for_code(options: argparse.Namespace) -> int:
    result = wait_for_code_results(options.head, options.pull_request, options.workflow_ref, options.run_id)
    append(options.github_output, f"code-results={json.dumps(result, separators=(',', ':'))}\n")
    message = (f"Code results of the head: passed in run {result['run_id']}." if result["passed"]
               else "Code results of the head: " + "; ".join(result["failures"]) + ".")
    print(message)
    append(options.summary, message + "\n")
    return 0


# --- the verdict ----------------------------------------------------------------------------------------------------


def parse_job_plan(needs: dict) -> tuple[dict | None, str | None]:
    """The validated plan in the outputs of the ``plan`` job, or None with the reason when missing or invalid."""
    plan_job = needs.get(PLAN_JOB)
    outputs = plan_job.get("outputs") if isinstance(plan_job, dict) else None
    raw = outputs.get("plan") if isinstance(outputs, dict) else None
    if not isinstance(raw, str) or not raw:
        return None, f"the `{PLAN_JOB}` job gave no plan output"
    try:
        plan = json.loads(raw)
    except ValueError:
        return None, f"the `{PLAN_JOB}` job gave an invalid plan output"
    if not isinstance(plan, dict) or not isinstance(plan.get("parts"), dict):
        return None, f"the `{PLAN_JOB}` job gave an invalid plan output"
    for name, part in plan["parts"].items():
        if (not isinstance(name, str) or not isinstance(part, dict) or not isinstance(part.get("run"), bool)
                or ("reused" in part and not isinstance(part["reused"], bool))):
            return None, f"the `{PLAN_JOB}` job gave an invalid plan output"
    return plan, None


def job_plan(needs: dict) -> dict | None:
    """The validated plan in the outputs of the ``plan`` job, when that job gave one."""
    return parse_job_plan(needs)[0]


# The kinds of reason why a verdict fails that ``only_pr_text_failed`` tells apart.
JOB_FAILED = "job-failed"
LIGHT_CHECK_FAILED = "light-check-failed"
HYGIENE_STEP_FAILED = "hygiene-step-failed"
OTHER_FAILURE = "other"


class Failure(NamedTuple):
    """Why the verdict fails: the kind, the job, output or step that it is about, and the text for the reader."""
    kind: str
    subject: str
    text: str


def ended(job: str, result: object) -> Failure:
    return Failure(JOB_FAILED if result == "failure" else OTHER_FAILURE, job, f"`{job}` ended {result}")


def other_failure(text: str) -> Failure:
    return Failure(OTHER_FAILURE, "", text)


@dataclass(frozen=True)
class CheckOutcome:
    name: str
    outcome: str
    result: str
    reason: str


def planned_check_outcome(name: str, reason: str, needs: dict) -> tuple[CheckOutcome, Failure | None]:
    """The outcome row and optional failure reason of a check the plan selected to run."""
    job = needs.get(name)
    result = job.get("result") if isinstance(job, dict) else None
    if not isinstance(result, str) or not result:
        return CheckOutcome(name, "skipped", "never started", reason), other_failure(f"`{name}` never started")
    if result == "success":
        return CheckOutcome(name, "ran", "success", reason), None
    if result == "skipped":
        return CheckOutcome(name, "skipped", "skipped", reason), ended(name, result)
    return CheckOutcome(name, "ran", result, reason), ended(name, result)


def decode_json_output(outputs: dict, key: str, expected_type: type) -> tuple[object | None, bool]:
    """Decode one optional JSON string output of a job; returns (value, ok)."""
    if key not in outputs or outputs[key] == "":
        return None, True
    raw = outputs[key]
    if not isinstance(raw, str):
        return None, False
    try:
        value = json.loads(raw)
    except ValueError:
        return None, False
    return (value, True) if isinstance(value, expected_type) else (None, False)


def suite_selection_followups(needs: dict, selection_job: str = SUITE_SELECTION_JOB) -> tuple[list[CheckOutcome], list[Failure]]:
    """Evaluate the suite jobs of a planned ``suite-selection`` (either its own job or inside ``plan``)."""
    job_entry = needs.get(selection_job, {})
    outputs = job_entry.get("outputs") if isinstance(job_entry, dict) else None
    if not isinstance(outputs, dict):
        outputs = {}
    shards, shards_ok = decode_json_output(outputs, "shards", list)
    units, units_ok = decode_json_output(outputs, "units", dict)
    reused, reused_ok = decode_json_output(outputs, "reused-units", dict)
    windows, windows_ok = decode_json_output(outputs, "windows", list)
    if not (shards_ok and windows_ok and units_ok and reused_ok):
        return [], [other_failure(f"`{selection_job}` gave invalid selection output")]
    jobs_planned = bool(shards) or bool(windows) or bool(units)
    if not jobs_planned and "shards" not in outputs and "windows" not in outputs:
        if SUITE_SELECTION_JOBS in needs:
            return [], [other_failure(f"`{selection_job}` gave no selection output")]
        return [], []
    reasons: list[Failure] = []
    if jobs_planned:
        parts = [f"{len(planned)} {system} shard{'' if len(planned) == 1 else 's'}"  # type: ignore[arg-type]
                 for system, planned in (("Linux", shards), ("Windows", windows)) if planned]
        reason = " and ".join(parts) or "selected units"
        if reused:
            count = len(reused)  # type: ignore[arg-type]
            reason += f"; {count} passed unit{'' if count == 1 else 's'} taken over"
        row, failure = planned_check_outcome(SUITE_SELECTION_JOBS, reason, needs)
        rows = [row]
        if failure:
            reasons.append(failure)
    elif reused:
        count = len(reused)  # type: ignore[arg-type]
        rows = [CheckOutcome(SUITE_SELECTION_JOBS, "taken over", "not run", f"{count} passed unit{'' if count == 1 else 's'} taken over")]
    else:
        rows = [CheckOutcome(SUITE_SELECTION_JOBS, "skipped", "not run", "no suites selected")]
    return rows, reasons


# The outputs of the ``plan`` job that hold the outcome of each light hygiene check that runs inside it.
LIGHT_CHECKS = {"light-branch": "the pull request branch", "light-references": "the references to repositories of the owner",
                "light-pr-references": "the references in the pull request title and description",
                "light-consumer-checks": "the consumer checks", "light-coverage": "Dependabot coverage",
                "light-links": "relative links in tracked Markdown"}


# The name under which ``check_outcomes`` holds each hygiene check that a landing can take over, by the check's name. Both
# the ``plan`` job and the hygiene job may run a check: the one that did gives the outcome.
HYGIENE_CHECK_OUTPUTS = {"actionlint": "actionlint", "zizmor": "zizmor", "reuse": "reuse", "packages": "light-coverage", "markdown": "light-links"}


def job_outputs(needs: dict, job: str) -> dict:
    outputs = (needs.get(job) or {}).get("outputs")
    return outputs if isinstance(outputs, dict) else {}


def hygiene_step_outcomes(needs: dict, job: str) -> dict[str, str]:
    """The outcome of each step of the shared hygiene checks that ran in ``job``, by the step's id; none when it ran none."""
    steps, _ = decode_json_output(job_outputs(needs, job), "hygiene-steps", dict)
    return {name: step["outcome"] for name, step in (steps or {}).items()
            if isinstance(step, dict) and isinstance(step.get("outcome"), str)}


def check_outcomes(needs: dict, job: str) -> dict:
    """The outcomes that ``job`` gives: those of the light checks in its outputs and those of the shared hygiene checks."""
    return {**job_outputs(needs, job), **hygiene_step_outcomes(needs, job)}


def with_planned_hygiene(needs: dict, plan: dict) -> dict:
    """``needs`` with the hygiene checks under ``repository-hygiene`` wherever they ran: when the plan put them in the
    ``plan`` job, the result is that of their step there, and a step that was skipped or not reached never started."""
    if plan["parts"].get(HYGIENE_JOB, {}).get("job") != PLAN_JOB:
        return needs
    outputs = job_outputs(needs, PLAN_JOB)
    result = outputs.get("hygiene-result")
    return {**needs, HYGIENE_JOB: {"result": None if result == "skipped" else result,
                                   "outputs": {"hygiene-steps": outputs.get("hygiene-steps", "")}}}


def taken_over_checks(plan_outputs: dict) -> dict[str, int]:
    """The checks without a reuse key whose pass the run took over, by name, each with the run that earned it."""
    found: dict[str, int] = {}
    for prefix, output in (("hygiene", "hygiene-taken-over"), ("language", "language-steps-taken-over")):
        taken_over, _ = decode_json_output(plan_outputs, output, dict)
        found.update({f"{prefix}:{name}": earned for name, earned in (taken_over or {}).items()})
    return found


def passed_checks(needs: dict, run: int) -> dict[str, int]:
    """The parts, by reuse key, and the checks without a key, by name, that passed in ``run`` or whose pass the run took
    over or carries on, each with the run that earned it. A part passed when every job that ran for its key passed. A check
    without a key that ran nothing because no change could affect it proved nothing on this tree, so it is left out. The
    suite jobs do not report their language steps apart, so a step counts as passed only when all of them passed."""
    plan_outputs = job_outputs(needs, PLAN_JOB)
    keys, _ = decode_json_output(plan_outputs, "part-keys", dict)
    reused, _ = decode_json_output(plan_outputs, "reused-parts", dict)
    passed = (reused or {}) | {key: run for key, jobs in (keys or {}).items()
                               if all((needs.get(job) or {}).get("result") == "success" for job in jobs)}
    passed.update(taken_over_checks(plan_outputs))
    for name, output in HYGIENE_CHECK_OUTPUTS.items():
        if "success" in (check_outcomes(needs, job).get(output) for job in (PLAN_JOB, HYGIENE_JOB)):
            passed[f"hygiene:{name}"] = run
    steps, _ = decode_json_output(plan_outputs, "language-steps", dict)
    if (needs.get(SUITE_SELECTION_JOBS) or {}).get("result") == "success":
        passed.update({f"language:{name}": run for name, state in (steps or {}).items() if state == "run"})
    return passed


def run_passed_checks(options: argparse.Namespace) -> int:
    needs = json.loads(Path(options.needs).read_text(encoding="utf-8"))
    Path(options.output).write_text(json.dumps(passed_checks(needs, options.run_id), sort_keys=True) + "\n", encoding="utf-8")
    return 0


def light_check_failures(needs: dict) -> list[Failure]:
    """The light hygiene checks inside ``plan`` whose step failed, as the plan job's outputs name them."""
    plan_job = needs.get(PLAN_JOB)
    outputs = plan_job.get("outputs") if isinstance(plan_job, dict) else None
    if not isinstance(outputs, dict):
        return []
    return [Failure(LIGHT_CHECK_FAILED, output, f"the light check of {label} in `{PLAN_JOB}` failed") for output, label in LIGHT_CHECKS.items() if outputs.get(output) == "failure"]


def hygiene_step_failure(step: str) -> Failure:
    label = {"title": "the pull request title", "pr-references": "the references in the pull request title and description"}.get(step)
    return Failure(HYGIENE_STEP_FAILED, step, f"the check of {label} failed" if label else f"the hygiene step `{step}` failed")


def edit_code_result(needs: dict) -> tuple[int | None, list[str]]:
    job = needs.get(WAIT_FOR_CODE_JOB, {})
    if job.get("result") != "success":
        return None, [f"the wait for code results did not succeed: `{WAIT_FOR_CODE_JOB}` ended {job.get('result') or 'missing'}"]
    try:
        result = json.loads(job.get("outputs", {}).get("code-results", ""))
    except (TypeError, ValueError):
        result = None
    if isinstance(result, dict):
        if result.get("passed") is True and type(result.get("run_id")) is int and result.get("failures") == []:
            return result["run_id"], []
        failures = result.get("failures")
        if result.get("passed") is False and isinstance(failures, list) and failures and all(isinstance(item, str) for item in failures):
            return None, failures
    return None, ["the wait job gave no usable code result"]


def evaluate_verdict(needs: dict) -> tuple[list[Failure], dict | None, list[CheckOutcome]]:
    """Evaluate the needs context against the plan; returns (failure reasons, validated plan, check outcomes). A failed
    ``plan`` job that wrote its plan, such as one whose light hygiene check failed, fails the verdict with the failed
    check named, and its planned checks are judged as after a passed ``plan``."""
    reasons: list[Failure] = []
    if PLAN_JOB not in needs:
        reasons.append(other_failure(f"the needs context has no `{PLAN_JOB}` job"))
    else:
        result = needs[PLAN_JOB].get("result")
        if result != "success":
            reasons.append(other_failure(f"`{PLAN_JOB}` never started") if not isinstance(result, str) or not result else ended(PLAN_JOB, result))
            reasons += light_check_failures(needs)
        plan, error = parse_job_plan(needs) if result in ("success", "failure") else (None, None)
        if plan is None:
            if result == "success":
                reasons.append(other_failure(error or f"the `{PLAN_JOB}` job gave no plan output"))
        else:
            needs = with_planned_hygiene(needs, plan)
            checks: list[CheckOutcome] = []
            code_run = None
            if plan.get("wait-for-code") is True:
                code_run, code_failures = edit_code_result(needs)
                reasons.extend(map(other_failure, code_failures))
            reasons += [hygiene_step_failure(step) for step, outcome in hygiene_step_outcomes(needs, HYGIENE_JOB).items() if outcome == "failure"]
            for name, part in plan["parts"].items():
                reason = str(part.get("reason", ""))
                if part["run"]:
                    if name == SUITE_SELECTION_JOB and SUITE_SELECTION_JOB not in needs:
                        followup_rows, followup_reasons = suite_selection_followups(needs, selection_job=PLAN_JOB)
                        checks += followup_rows
                        reasons += followup_reasons
                    else:
                        row, failure = planned_check_outcome(name, reason, needs)
                        checks.append(row)
                        if failure:
                            reasons.append(failure)
                        elif name == SUITE_SELECTION_JOB:
                            followup_rows, followup_reasons = suite_selection_followups(needs)
                            checks += followup_rows
                            reasons += followup_reasons
                else:
                    outcome = "taken over" if part.get("reused") is True else "skipped"
                    if code_run is not None and reason == "edited pull request":
                        outcome, reason = "taken over", f"code result from run {code_run}"
                    checks.append(CheckOutcome(name, outcome, "not run", reason))
            checks += [CheckOutcome(name, "taken over", "not run", f"takes over the pass of run {run}")
                       for name, run in taken_over_checks(job_outputs(needs, PLAN_JOB)).items()]
            return reasons, plan, checks
    if WAIT_FOR_CODE_JOB in needs and needs[WAIT_FOR_CODE_JOB].get("result") != "skipped":
        reasons.extend(map(other_failure, edit_code_result(needs)[1]))
    reasons += [ended(name, job.get("result")) for name, job in needs.items()
                if name not in (PLAN_JOB, WAIT_FOR_CODE_JOB) and job.get("result") in FAILING_RESULTS]
    return reasons, None, []


def verdict_markdown(needs: dict, reasons: list[Failure], plan: dict | None, checks: list[CheckOutcome]) -> str:
    lines = ["## Verdict", ""]
    lines.append("**Failed.** " + "; ".join(reason.text for reason in reasons) + "." if reasons else "**Passed.** The plan succeeded and every planned check passed or took over a pass.")
    if plan is None:
        lines += ["", f"The `{PLAN_JOB}` job gave no plan: the parts switched off and the local workflows registered by this change are unknown."]
    else:
        lines += ["", *comparison_lines(plan)]
        lines += ["", "| Check | Outcome | Result | Reason |", "| --- | --- | --- | --- |"]
        lines += [f"| `{check.name}` | {check.outcome} | {check.result} | {check.reason} |" for check in checks]
    lines += ["", "| Job | Result |", "| --- | --- |"]
    lines += [f"| `{name}` | {job.get('result')} |" for name, job in needs.items()]
    return "\n".join(lines) + "\n"


def only_pr_text_failed(needs: dict, plan: dict | None, reasons: list[Failure]) -> bool:
    """A failed code verdict can be inherited only when every reason is accounted for by the PR text checks."""
    if plan is None or plan.get("wait-for-code") or not reasons:
        return False
    allowed = set()
    if job_outputs(needs, PLAN_JOB).get("light-pr-references") == "failure":
        allowed |= {(JOB_FAILED, PLAN_JOB), (LIGHT_CHECK_FAILED, "light-pr-references")}
    in_plan = plan["parts"].get(HYGIENE_JOB, {}).get("job") == PLAN_JOB
    if hygiene_step_outcomes(needs, PLAN_JOB if in_plan else HYGIENE_JOB).get("title") == "failure":
        allowed |= {(JOB_FAILED, HYGIENE_JOB), (HYGIENE_STEP_FAILED, "title")}
        if in_plan:
            allowed.add((JOB_FAILED, PLAN_JOB))
    return {(reason.kind, reason.subject) for reason in reasons} <= allowed


def run_verdict(options: argparse.Namespace) -> int:
    try:
        needs = json.loads(Path(options.needs).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"The needs context {options.needs} cannot be read: {error}", file=sys.stderr)
        return 2
    if not isinstance(needs, dict) or not all(isinstance(job, dict) for job in needs.values()):
        print(f"The needs context {options.needs} is no object of jobs", file=sys.stderr)
        return 2
    reasons, plan, checks = evaluate_verdict(needs)
    print("Verdict: " + ("failed: " + "; ".join(reason.text for reason in reasons) if reasons else "passed"))
    for name, job in needs.items():
        print(f"job {name}: {job.get('result')}")
    append(options.summary, verdict_markdown(needs, reasons, plan, checks))
    if options.github_output and only_pr_text_failed(needs, plan, reasons):
        append(options.github_output, "text-only-failure=true\n")
    return 1 if reasons else 0


# --- the assembled schema -------------------------------------------------------------------------------------------


def assembled_text(version: SchemaVersion) -> str:
    return json.dumps(version.schema, indent=2, ensure_ascii=False) + "\n"


def run_schema(options: argparse.Namespace) -> int:
    folder = Path(options.schemas)
    try:
        versions = schema_versions(folder)
    except SchemaError as error:
        print(error, file=sys.stderr)
        return 2
    stale = []
    for number, version in sorted(versions.items()):
        path = folder / f"v{number}" / ASSEMBLED
        text = assembled_text(version)
        if options.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != text:
                stale.append(path)
        else:
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {path}")
    for path in stale:
        print(f"{path} differs from the schema assembled from base.json and parts/; run `plan.py schema` to write it")
    return 1 if stale else 0


# --- one setting of the configuration file -------------------------------------------------------------------------


def run_setting(options: argparse.Namespace) -> int:
    try:
        versions = schema_versions(Path(options.schemas))
    except SchemaError as error:
        print(error, file=sys.stderr)
        return 2
    path = Path(options.root) / CONFIGURATION
    try:
        if not path.is_file():
            raise PlanError(f"{CONFIGURATION} does not exist")
        configuration, _ = checked_configuration(path.read_text(encoding="utf-8"), versions)
    except PlanError as error:
        print(f"{CONFIGURATION} cannot be used, so the setting {options.part}.{options.setting} is taken as not stated; the plan reports why: "
              + "; ".join(str(error).splitlines()), file=sys.stderr)
        return 0
    value = stated_parts(configuration).get(options.part, {}).get(options.setting, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        print(f"{options.part}.{options.setting} is no list of strings", file=sys.stderr)
        return 2
    for item in value:
        print(item)
    return 0


# --- the command line -----------------------------------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(description="Plan the pipeline from the configuration file and give its verdict.")
    commands = main_parser.add_subparsers(dest="command", required=True)
    planning = commands.add_parser("plan", help="check the configuration file and decide per part whether it runs")
    planning.add_argument("--root", default=".", help="the repository's checkout")
    planning.add_argument("--schemas", default=str(SCHEMAS), help="the schema folder")
    planning.add_argument("--shared-workflow", default=PIPELINE, help="the file name of the shared workflow whose parts the plan decides on")
    planning.add_argument("--base", help="the commit the head is compared with")
    planning.add_argument("--head", help="the commit under test")
    planning.add_argument("--compare", choices=("merge-base", "direct"), default="direct", help="compare the head with its merge base with the base, or with the base itself")
    planning.add_argument("--lookup", help="the push lookup JSON file written by suite_selection.py lookup")
    planning.add_argument("--shared-lookup", help="the shared lookup JSON file written by suite_selection.py shared-lookup")
    planning.add_argument("--results", help="the pull request's record of passed results; on a landing that of the run that tested it")
    planning.add_argument("--default-record", help="the default-branch record of passed results; without it no part takes over a pass")
    planning.add_argument("--run-attempt", type=int, default=1, help="the attempt of the run; a re-run takes over no pass")
    planning.add_argument("--unit-decisions", help="the per-unit decisions JSON file written by suite_selection.py select")
    planning.add_argument("--hygiene-fallbacks", help="the hygiene fallbacks JSON file written by hygiene.py changes --fallbacks")
    planning.add_argument("--hygiene-taken-over", default="", help="the hygiene checks whose pass this run took over, as JSON with the run that earned each: the output taken-over of hygiene.py changes")
    planning.add_argument("--workflow", default="pipeline", help="the name of the running workflow, for the concurrency groups")
    planning.add_argument("--event", default="", help="the name of the event of the run")
    planning.add_argument("--event-action", default="", help="the action of the event, such as edited on pull_request")
    planning.add_argument("--pull-request", default="", help="the number of the pull request of the run, empty on another event")
    planning.add_argument("--default-branch", help="the default branch, to report a red base of a pull request")
    planning.add_argument("--workflow-ref", help="the github.workflow_ref of the calling workflow, to report a red base of a pull request")
    planning.add_argument("--run-id", default="0", help="the id of the run")
    planning.add_argument("--iso-week", type=int, default=None, help="override the UTC ISO week number used for scheduled cadence checks")
    planning.add_argument("--github-output", help="the file that receives the output plan")
    planning.add_argument("--output", help="the file that receives the JSON plan document")
    planning.add_argument("--summary", help="the file that receives the Markdown summary")
    deciding = commands.add_parser("verdict", help="pass or fail on the results of the plan and the parts")
    deciding.add_argument("--needs", required=True, help="a file with toJSON(needs) of the verdict job")
    deciding.add_argument("--summary", help="the file that receives the Markdown summary")
    deciding.add_argument("--github-output", help="the file that receives the verdict's classification of text-check failures")
    passing = commands.add_parser("passed-checks", help="write the parts and the checks without a reuse key that passed, for the record of passed results")
    passing.add_argument("--needs", required=True, help="a file with toJSON(needs) of the verdict job")
    passing.add_argument("--run-id", type=int, required=True, help="the id of the run")
    passing.add_argument("--output", required=True, help="the file that receives a JSON object from each check to the run that earned its pass")
    waiting = commands.add_parser(WAIT_FOR_CODE_JOB, help="wait for the code verdict of an edited pull request's head")
    waiting.add_argument("--head", required=True)
    waiting.add_argument("--pull-request", type=int, required=True)
    waiting.add_argument("--workflow-ref", required=True)
    waiting.add_argument("--run-id", required=True)
    waiting.add_argument("--github-output", required=True)
    waiting.add_argument("--summary")
    assembling = commands.add_parser("schema", help="write or check the assembled schema of each version")
    assembling.add_argument("--schemas", default=str(SCHEMAS), help="the schema folder")
    assembling.add_argument("--check", action="store_true", help="fail when an assembled schema differs instead of writing it")
    reading = commands.add_parser("setting", help="print the items of one list setting of one part, one per line")
    reading.add_argument("--root", default=".", help="the repository's checkout")
    reading.add_argument("--schemas", default=str(SCHEMAS), help="the schema folder")
    reading.add_argument("--part", required=True, help="the name of the part")
    reading.add_argument("--setting", required=True, help="the name of the setting, a list of strings")
    return main_parser


def main(argv: list[str] | None = None) -> int:
    options = parser().parse_args(argv)
    return {"plan": run_plan, "verdict": run_verdict, "passed-checks": run_passed_checks, WAIT_FOR_CODE_JOB: run_wait_for_code,
            "schema": run_schema, "setting": run_setting}[options.command](options)


if __name__ == "__main__":
    sys.exit(main())
