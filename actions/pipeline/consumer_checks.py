#!/usr/bin/env python3
"""Check what a consumer holds beside its configuration file; the pipeline runs ``all`` as one step.

    python3 consumer_checks.py all        [--kit DIR] [--today DATE] [--base SHA] [common options]
    python3 consumer_checks.py callers    [--kit DIR] [--today DATE] [common options]
    python3 consumer_checks.py register   [--base SHA] [--workarounds-only] [common options]
    python3 consumer_checks.py dependabot [--kit DIR] [common options]

    common options: [--root DIR] [--schemas DIR] [--event NAME] [--author LOGIN] [--repository OWNER/NAME]
                    [--api-url URL] [--summary FILE]

``callers`` compares the fixed callers ``ci.yml``, ``automation.yml`` and ``release.yml`` under ``.github/workflows/``
with their templates in the consumer kit, byte for byte. A caller that equals the previous version of its template,
``previous/<caller>`` in the kit, passes for one month after the promotion that changed the template, whose date the
kit's record ``fixed-callers.json`` holds. The CI guide ``docs/agents/ci.md`` equals its template in the kit,
at that path there, byte for byte up to and including the heading ``## Repository choices`` that closes the template;
below it a consumer records its own choices. Its previous version, ``previous/docs/agents/ci.md``, passes for the
same month. A kit without that template compares none. Every other workflow file under
``.github/workflows/`` must be registered under ``local-workflows`` in the configuration file, must not call a shared
workflow of this repository, must have a trigger other than an unreferenced ``workflow_call`` (a self-call does not
count), and must be readable YAML. A caller or a CI guide
that differs is reported with the consumer's open pull request on the sync's branch, which the record names.
A caller that calls its shared workflow at any tag other than ``v1`` differs from its template, in every repository.

``register`` asks GitHub for the issue that each entry of ``local-workflows`` names: a temporary entry names an issue
of the repository, a permanent entry a closed one. A pull request is no issue. A temporary entry whose request was
closed as not planned is a finding: the request was declined, so the entry becomes permanent, with
``declined-request`` in place of ``request`` and ``waits-for``. A temporary entry whose ``waits-for``
names a part of the current schema version is a finding too, the switch-over check: the part exists, so the consumer
switches it on, removes the workflow with its entry and closes the request. An entry that waits for a setting of an
existing part, ``<part>.<setting>``, is that finding once the part's configuration knows the setting. The free job,
``parts.custom``, is checked the same way when it names a ``request`` and what it ``waits-for``: its request is an
issue of the repository, a request that was closed as not planned leaves the free job without the two settings, and
the switch-over check tells the consumer to move the work to the part that exists now. One of the two settings
without the other is a finding.

An entry of ``workarounds`` names a temporary project or script, an open issue labelled ``shared-ci`` in the consumer
and the setting it waits for. When the setting exists in the running pipeline's schema, the check tells the consumer
to switch to it and remove the file and its entry. With ``--base`` on a pull request, the check also reports an entry
removed from the configuration while its file remains in the checkout. On pushes and Dependabot pull requests, the
pipeline runs ``register --workarounds-only`` for these notices.

``dependabot`` compares ``.github/dependabot.yml`` with the file generated from ``dependabot`` in the configuration
file: one ``updates`` entry per ecosystem, in the file's order. Each entry holds its directories, with named groups
ahead of the default group. Without ecosystems the repository holds no Dependabot configuration. The summary holds
the expected content.

A finding fails a run of a pull request whose author is not Dependabot. On any other run, a Dependabot pull request or
a push, a finding is a notice and the command passes. In the repository that the templates call, the repository of the
shared parts, every command passes without a check: it holds the templates, not the callers. The token for GitHub is
``GITHUB_TOKEN``. The exit code is 0 when the command passed, 1 when a finding failed it and 2 when the kit or its
record cannot be read.
"""

from __future__ import annotations

import argparse
import calendar
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict

PART_FOLDER = Path(__file__).resolve().parent
sys.path.insert(0, str(PART_FOLDER))
sys.path.insert(0, str(PART_FOLDER.parent / "suite-selection"))
import ci_definition  # noqa: E402
import plan  # noqa: E402

KIT = PART_FOLDER / "consumer-kit"
KIT_PATH = "actions/pipeline/consumer-kit"  # the kit's path in the repository of the shared parts
RECORD = "fixed-callers.json"
CALLERS = ("ci.yml", "automation.yml", "release.yml")
WORKFLOWS = ".github/workflows"
FIXED_CALLER_PATHS = frozenset(f"{WORKFLOWS}/{name}" for name in CALLERS)
CI_GUIDE = "docs/agents/ci.md"  # the CI guide: its template is this path in the kit, when the kit holds it
CHOICES = b"## Repository choices\n"  # the heading that closes the template of the CI guide
DEPENDABOT_FILE = ".github/dependabot.yml"
DEPENDABOT_OTHER_NAME = ".github/dependabot.yaml"
DEPENDABOT_AUTHOR = "dependabot[bot]"
API_TIMEOUT = 20
API_ATTEMPTS = 3
API_BACKOFF = 0.5
API_MAX_RETRY_AFTER = 5.0
TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})
PIPELINE_CALL = re.compile(r"(?m)^\s*uses:\s*([^/\s]+/[^/\s]+)/\.github/workflows/pipeline\.yml@")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class KitError(Exception):
    """The consumer kit or its record cannot be read; the message says why."""


class ApiError(Exception):
    """GitHub did not answer a request; the message says how."""


# --- the consumer kit -----------------------------------------------------------------------------------------------


def read_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def shared_repository(kit: Path) -> str:
    """The repository of the shared parts: the one whose pipeline the template of ``ci.yml`` calls."""
    try:
        match = PIPELINE_CALL.search((kit / "ci.yml").read_text(encoding="utf-8"))
    except OSError as error:
        raise KitError(f"{kit / 'ci.yml'}: {error}") from error
    if match is None:
        raise KitError(f"{kit / 'ci.yml'} does not call the pipeline")
    return match.group(1)


def read_record(kit: Path) -> tuple[dict[str, datetime.date], str]:
    """The record of the kit: per fixed file with a previous version, a caller by its name and the CI guide by
    its path, the date of the promotion that changed its template, and the branch of the sync's pull request."""
    path = kit / RECORD
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise KitError(f"{path}: {error}") from error
    previous = record.get("previous") if isinstance(record, dict) else None
    branch = record.get("sync-branch") if isinstance(record, dict) else None
    if not isinstance(previous, dict) or not isinstance(branch, str) or not branch:
        raise KitError(f"{path}: expected the keys previous and sync-branch")
    promoted = {}
    for name, date in previous.items():
        if name not in (*CALLERS, CI_GUIDE) or not isinstance(date, str) or not DATE.match(date):
            raise KitError(f"{path}: previous names {name} with {date!r}; expected a fixed caller or {CI_GUIDE} with the date of its promotion as YYYY-MM-DD")
        if not (kit / "previous" / name).is_file():
            raise KitError(f"{path}: previous names {name}, but the kit holds no previous/{name}")
        try:
            promoted[name] = datetime.date.fromisoformat(date)
        except ValueError as error:
            raise KitError(f"{path}: previous names {name} with {date!r}: {error}") from error
    return promoted, branch


def fixed_part(document: bytes) -> bytes:
    """A CI guide up to and including the first heading ``## Repository choices``, below which a consumer
    records its own choices; the whole document when it has no such heading."""
    if document.startswith(CHOICES):
        return CHOICES
    index = document.find(b"\n" + CHOICES)
    return document if index < 0 else document[:index + 1 + len(CHOICES)]


def ci_guide_for(template: bytes, held: bytes | None) -> bytes:
    """The CI guide that a consumer holds after it follows the template: the template, and below its closing
    heading ``## Repository choices`` what the consumer recorded below that heading."""
    if held is None or not template.endswith(CHOICES) or fixed_part(held) == held:
        return template
    return template + held[len(fixed_part(held)):]


def a_month_after(date: datetime.date) -> datetime.date:
    """The same day of the next month, or that month's last day when it is shorter."""
    year, month = (date.year + 1, 1) if date.month == 12 else (date.year, date.month + 1)
    return datetime.date(year, month, min(date.day, calendar.monthrange(year, month)[1]))


# --- GitHub ---------------------------------------------------------------------------------------------------------


class Api:
    """The GitHub API of one repository, read with the token of the run, with bounded retries on transient errors."""

    def __init__(self, base: str, repository: str, token: str | None, *, sleep=time.sleep, attempts: int = API_ATTEMPTS) -> None:
        self.base, self.repository, self.token = base.rstrip("/"), repository, token
        self.sleep, self.attempts = sleep, attempts

    def _retry_delay(self, attempt: int, retry_after: str | None = None) -> float:
        if retry_after is not None:
            try:
                seconds = float(retry_after)
            except ValueError:
                seconds = API_BACKOFF * attempt
            else:
                return min(max(0.0, seconds), API_MAX_RETRY_AFTER)
        return API_BACKOFF * attempt

    def get(self, path: str) -> tuple[int, object]:
        """The status and the document of ``repos/<repository>/<path>``; a 404 is an answer, any other failure an ApiError."""
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(f"{self.base}/repos/{self.repository}/{path}", headers=headers)
        for attempt in range(1, self.attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=API_TIMEOUT) as response:  # noqa: S310 - the API host of the run
                    return response.status, json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as error:
                code = error.code
                retry_after = error.headers.get("Retry-After") if error.headers else None
                error.close()
                if code == 404:
                    return 404, None
                if code in TRANSIENT_STATUSES and attempt < self.attempts:
                    self.sleep(self._retry_delay(attempt, retry_after))
                    continue
                raise ApiError(f"HTTP {code}") from error
            except (urllib.error.URLError, OSError) as error:
                if attempt < self.attempts:
                    self.sleep(self._retry_delay(attempt))
                    continue
                raise ApiError(str(getattr(error, "reason", error))) from error
            except ValueError as error:
                raise ApiError(str(error)) from error
        raise ApiError("exhausted retries")


def sync_pull_request_note(api: Api, branch: str, shared: str) -> str:
    """Where a consumer finds the current fixed callers: its open pull request on the sync's branch, or the templates."""
    owner = api.repository.split("/", 1)[0]
    query = urllib.parse.urlencode({"state": "open", "head": f"{owner}:{branch}", "per_page": 1})
    try:
        _, pulls = api.get(f"pulls?{query}")
    except ApiError as error:
        return f"The sync pull request could not be looked up: {error}. The templates are at {templates_url(shared)}."
    if isinstance(pulls, list) and pulls and isinstance(pulls[0], dict) and pulls[0].get("html_url"):
        return f"The open sync pull request brings the fixed callers up to date: {pulls[0]['html_url']}"
    return f"No sync pull request is open on the branch `{branch}`. The templates are at {templates_url(shared)}."


def templates_url(shared: str) -> str:
    return f"https://github.com/{shared}/tree/v1/{KIT_PATH}"


def catalogue_url(shared: str) -> str:
    return f"https://github.com/{shared}/blob/v1/catalogue.json"


# --- the configuration file -----------------------------------------------------------------------------------------


def read_configuration(root: Path, schemas: Path, versions: dict | None = None) -> tuple[dict | None, list[str]]:
    """The configuration file when it matches its schema; otherwise None and each reason."""
    path = root / plan.CONFIGURATION
    if not path.is_file():
        return None, ["the file does not exist"]
    try:
        configuration, _ = plan.checked_configuration(path.read_text(encoding="utf-8"), plan.schema_versions(schemas) if versions is None else versions)
    except (plan.PlanError, plan.SchemaError) as error:
        return None, str(error).splitlines()
    return configuration, []


def settings_of(schema: object) -> set[str]:
    """Every setting that a part's configuration knows: its own properties and those of the items of its lists."""
    if not isinstance(schema, dict):
        return set()
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    return set(properties).union(*(settings_of(inner) for inner in properties.values()), settings_of(schema.get("items")))


def existing_parts(schemas: Path, versions: dict | None = None) -> dict[str, set[str]]:
    """The shared parts that exist, each with the settings it knows: the parts of the current schema version of the
    pipeline's own revision. A part that always runs knows the settings of its configuration, and none without one."""
    versions = plan.schema_versions(schemas) if versions is None else versions
    current = versions[max(versions)]
    configurations = current.schema["properties"]["parts"]["properties"]
    return {part: settings_of(configurations.get(part)) for part in current.parts}


# --- the report -----------------------------------------------------------------------------------------------------


class Finding:
    """One finding of a check: its text, and the file that an annotation points to."""

    def __init__(self, text: str, file: str | None = None) -> None:
        self.text, self.file = text, file


def annotation(kind: str, finding: Finding) -> str:
    text = finding.text.replace("`", "").replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::{kind} file={finding.file}::{text}" if finding.file else f"::{kind}::{text}"


def report(options: argparse.Namespace, title: str, findings: list[Finding], passed: list[str], notes: list[Finding] = (), details: list[str] = ()) -> int:
    """Print the findings and write the summary; fail only a pull request whose author is not Dependabot. ``notes`` are
    notices on every run, ``details`` further summary lines below the findings."""
    enforced = options.event == "pull_request" and options.author != DEPENDABOT_AUTHOR
    lines = [f"## {title}", ""]
    for note in notes:
        print(annotation("notice", note))
    if not findings:
        lines += passed
    elif enforced:
        lines += ["**Failed.**", ""]
    else:
        reason = "This pull request is Dependabot's" if options.event == "pull_request" else "This run is no pull request"
        lines += [f"**Notice.** {reason}, so these findings do not fail it:", ""]
    for finding in findings:
        print(annotation("error" if enforced else "notice", finding))
    lines += [f"- {finding.text}" for finding in findings]
    if notes:
        lines += ["", *[f"- {note.text}" for note in notes]]
    if findings and details:
        lines += ["", *details]
    for line in passed if not findings else []:
        print(line)
    plan.append(options.summary, "\n".join(lines) + "\n")
    return 1 if findings and enforced else 0


def holds_the_shared_parts(options: argparse.Namespace, kit: Path, title: str) -> bool:
    """Whether the run is in the repository that the templates call; when it is, say that the check does not apply."""
    if options.repository != shared_repository(kit):
        return False
    line = "This repository holds the shared parts and the templates of the fixed callers, so it is no consumer: nothing to check."
    print(line)
    plan.append(options.summary, f"## {title}\n\n{line}\n")
    return True


# --- workflow inspection --------------------------------------------------------------------------------------------


def _flow_items(text: str, source: str) -> list[str]:
    """Top-level items of the inner text of a YAML flow list or flow mapping; raises on unbalanced delimiters."""
    items: list[str] = []
    depth = 0
    quote = ""
    start = 0
    for index, character in enumerate(text):
        if quote:
            if character == quote:
                quote = ""
        elif character in "'\"":
            quote = character
        elif character in "[{":
            depth += 1
        elif character in "]}":
            depth -= 1
            if depth < 0:
                raise ci_definition.WorkflowReadError(f"{source}: unbalanced flow collection in on")
        elif character == "," and depth == 0:
            items.append(text[start:index])
            start = index + 1
    if depth != 0 or quote:
        raise ci_definition.WorkflowReadError(f"{source}: unbalanced flow collection in on")
    return [item.strip() for item in [*items, text[start:]] if item.strip()]


def _workflow_triggers(document: dict, source: str) -> set[str]:
    """The trigger event names in a workflow's ``on`` section; empty when absent or empty."""
    on = document.get("on")
    if on is None:
        return set()
    if isinstance(on, dict):
        return {str(key) for key in on}
    if isinstance(on, str):
        stripped = on.strip()
        if not stripped or stripped in ("null", "Null", "NULL", "~"):
            return set()
        if stripped[0] in "[{":
            closing = "]" if stripped[0] == "[" else "}"
            if not stripped.endswith(closing):
                raise ci_definition.WorkflowReadError(f"{source}: unbalanced flow collection in on")
            items = _flow_items(stripped[1:-1], source)
            if stripped[0] == "{":
                return {item.split(":", 1)[0].strip().strip("'\"") for item in items if item.split(":", 1)[0].strip().strip("'\"")}
            return {item.strip().strip("'\"") for item in items if item.strip().strip("'\"")}
        return {stripped.strip("'\"")}
    if isinstance(on, list):
        return {str(item).strip().strip("'\"") for item in on if item is not None and str(item).strip().strip("'\"")}
    return set()


def _job_uses(document: dict) -> list[str]:
    """The ``uses`` value of every job in a workflow document, in document order."""
    jobs = document.get("jobs")
    if not isinstance(jobs, dict):
        return []
    return [str(job["uses"]).strip() for job in jobs.values() if isinstance(job, dict) and isinstance(job.get("uses"), str) and job["uses"].strip()]


def inspect_workflows(
    workflows: dict[str, bytes | str],
    *,
    shared: str,
    adopted: bool,
    registered: set[str] | None = None,
    shared_workflows: frozenset[str] | set[str] | None = None,
) -> list[Finding]:
    """Inspect all direct workflow files under ``.github/workflows/`` for unregistered workflows, calls to shared
    workflows outside the fixed callers, uncallable workflows, and unreadable YAML."""
    parsed: dict[str, tuple[set[str], list[str]]] = {}
    unreadable: dict[str, str] = {}
    for path in sorted(workflows):
        raw = workflows[path]
        if isinstance(raw, bytes):
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as error:
                unreadable[path] = str(error)
                continue
        else:
            text = raw
        try:
            document = ci_definition.read_yaml(text, path)
            if document is None:
                document = {}
            if not isinstance(document, dict):
                raise ci_definition.WorkflowReadError(f"{path}: expected a mapping")
            parsed[path] = (_workflow_triggers(document, path), _job_uses(document))
        except ci_definition.WorkflowReadError as error:
            unreadable[path] = str(error)

    called_locally: dict[str, set[str]] = {}
    local_prefixes = tuple(f"{prefix}{WORKFLOWS}/" for prefix in ci_definition.LOCAL_PREFIXES)
    for caller_path, (_, uses_list) in parsed.items():
        for uses in uses_list:
            for prefix in local_prefixes:
                if uses.startswith(prefix):
                    target = f"{WORKFLOWS}/{uses[len(prefix):]}"
                    if target != caller_path:
                        called_locally.setdefault(target, set()).add(caller_path)
                    break

    shared_call = re.compile(rf"^{re.escape(shared)}/({re.escape(WORKFLOWS)}/[^/@\s]+)@")
    findings: list[Finding] = []
    for path in sorted(workflows):
        if adopted and path in FIXED_CALLER_PATHS:
            continue
        if adopted and registered is not None and path not in registered:
            findings.append(Finding(f"`{path}` is neither a fixed caller nor registered under `local-workflows` in `{plan.CONFIGURATION}`.", path))
        if path in unreadable:
            findings.append(Finding(f"`{path}` could not be read as YAML: {unreadable[path]}.", path))
            continue
        triggers, uses_list = parsed[path]
        seen_shared: set[str] = set()
        for uses in uses_list:
            match = shared_call.match(uses)
            if match is None or uses in seen_shared:
                continue
            workflow_path = match.group(1)
            if adopted:
                seen_shared.add(uses)
                findings.append(Finding(f"`{path}` calls the shared workflow `{uses}` outside the fixed callers.", path))
            elif shared_workflows is None or workflow_path not in shared_workflows:
                seen_shared.add(uses)
                findings.append(Finding(f"`{path}` calls the retired shared workflow `{uses}`.", path))
        if not triggers:
            findings.append(Finding(f"`{path}` has no triggers and cannot be called.", path))
        elif triggers == {"workflow_call"} and path not in called_locally:
            findings.append(Finding(f"`{path}` has only `workflow_call` as its trigger and no other workflow in `{WORKFLOWS}/` calls `./{path}`.", path))
    return findings


# --- callers --------------------------------------------------------------------------------------------------------

CALLERS_TITLE = "Fixed callers and local workflows"


def run_callers(options: argparse.Namespace, *, configuration_result: tuple[dict | None, list[str]] | None = None, shared: str | None = None) -> int:
    kit, root = Path(options.kit), Path(options.root)
    if shared is None and holds_the_shared_parts(options, kit, CALLERS_TITLE):
        return 0
    promoted, branch = read_record(kit)
    shared = shared_repository(kit) if shared is None else shared
    today = options.today or datetime.datetime.now(datetime.timezone.utc).date()
    findings, notes, differs = [], [], False
    guide = read_bytes(kit / CI_GUIDE)
    for name in (*CALLERS, *([CI_GUIDE] if guide is not None else [])):
        path = CI_GUIDE if name == CI_GUIDE else f"{WORKFLOWS}/{name}"
        template, held = read_bytes(kit / name), read_bytes(root / path)
        if template is None:
            raise KitError(f"{kit} holds no template {name}")
        # Of the CI guide, only the part up to and including the heading of the repository's choices is fixed.
        compared = fixed_part(held) if name == CI_GUIDE and held is not None else held
        if compared == template:
            continue
        previous_bytes = read_bytes(kit / "previous" / name) if name in promoted else None
        previous_compared = fixed_part(previous_bytes) if name == CI_GUIDE and previous_bytes is not None else previous_bytes
        if name in promoted and compared == previous_compared:
            until = a_month_after(promoted[name])
            if today <= until:
                notes.append(Finding(f"`{path}` equals the previous version of its template, which passes until {until.isoformat()} (checked on {today.isoformat()}); "
                                     "the sync pull request brings the current one.", path))
                continue
            findings.append(Finding(f"`{path}` equals the previous version of its template, which passed until {until.isoformat()} (checked on {today.isoformat()}).", path))
        elif held is None:
            findings.append(Finding(f"`{path}` does not exist; every consumer holds this {'CI guide' if name == CI_GUIDE else 'fixed caller'}.", path))
        elif name != CI_GUIDE:
            findings.append(Finding(f"`{path}` differs from its template; a fixed caller equals its template byte for byte.", path))
        elif template.endswith(CHOICES):
            findings.append(Finding(f"`{path}` differs from its template up to and including the heading `{CHOICES.decode().strip()}`; "
                                    "the CI guide equals its template byte for byte there, and the repository's own choices go below that heading.", path))
        else:
            findings.append(Finding(f"`{path}` differs from its template; the CI guide equals its template byte for byte.", path))
        differs = True
    if differs:
        findings.append(Finding(sync_pull_request_note(Api(options.api_url, options.repository, os.environ.get("GITHUB_TOKEN")), branch, shared)))
    configuration, reasons = read_configuration(root, Path(options.schemas)) if configuration_result is None else configuration_result
    folder = root / WORKFLOWS
    workflow_files = {f"{WORKFLOWS}/{item.name}": item.read_bytes()
                      for item in (sorted(folder.iterdir()) if folder.is_dir() else [])
                      if item.is_file() and item.suffix in (".yml", ".yaml")}
    local = sorted(path for path in workflow_files if path not in FIXED_CALLER_PATHS)
    registered: list[str] = []
    register: set[str] | None = None
    missing_registered: list[str] = []
    if configuration is None:
        findings.append(Finding(f"`{plan.CONFIGURATION}` cannot be used, so the local workflow register is unknown: {'; '.join(reasons)}.", plan.CONFIGURATION))
    else:
        register = plan.registered_workflows(configuration)
        registered = [path for path in local if path in register]
        missing_registered = sorted(path for path in register if path not in local)
    findings += inspect_workflows(workflow_files, shared=shared, adopted=True, registered=register)
    if register is not None:
        findings += [Finding(f"`{path}` is registered under `local-workflows` in `{plan.CONFIGURATION}`, but the workflow file does not exist.", plan.CONFIGURATION) for path in missing_registered]
        if any(path not in register for path in local):
            findings.append(Finding(f"The decision rule in the catalogue says where its work belongs: {catalogue_url(shared)}"))
    fixed = "Every fixed caller equals its template" if guide is None else "Every fixed caller and the CI guide equal their templates"
    passed = [f"{fixed}, and every other workflow file is registered.", *[f"- `{path}` is registered." for path in registered]]
    return report(options, CALLERS_TITLE, findings, passed, notes)


# --- register -------------------------------------------------------------------------------------------------------

REGISTER_TITLE = "Local workflow register"
FREE_JOB = "custom"  # the part whose script may carry work that waits for a shared part
WORKAROUNDS = "workarounds"


def unusable_configuration(reasons: list[str]) -> Finding:
    return Finding(f"`{plan.CONFIGURATION}` cannot be used: {'; '.join(reasons)}.", plan.CONFIGURATION)


@dataclass(frozen=True)
class Waiting:
    """A local workflow, a free job or a workaround that names a request of the consumer.

    ``waits_for`` is empty for a permanent entry, which waits for nothing. ``removal`` says what the consumer removes
    once the part exists, and ``declined`` what it does about a request that was closed as not planned; a permanent
    entry needs neither.
    """

    subject: str
    request: int
    permanent: bool = False
    waits_for: str = ""
    removal: str = ""
    declined: str = ""
    requires_open_shared_ci: bool = False


def issue_problem(api: Api, waiting: Waiting) -> str | None:
    """Why the issue cannot serve as the request, or None when it can."""
    try:
        status, issue = api.get(f"issues/{waiting.request}")
    except ApiError as error:
        return f"could not be read: {error}"
    if status == 404 or not isinstance(issue, dict):
        return "is no issue of this repository"
    if "pull_request" in issue:
        return "is a pull request and no issue"
    if waiting.requires_open_shared_ci:
        if issue.get("state") != "open":
            return "is closed. A workaround needs an open request" if issue.get("state") == "closed" else "has no open state"
        labels = issue.get("labels")
        if not isinstance(labels, list) or not any(isinstance(label, dict) and label.get("name") == "shared-ci" for label in labels):
            return "has no `shared-ci` label"
    if waiting.permanent and issue.get("state") != "closed":
        return "is still open; a permanent entry names a closed request that was declined"
    if not waiting.permanent and issue.get("state") == "closed" and issue.get("state_reason") == "not_planned":
        return f"was closed as not planned: the request was declined, so {waiting.declined}"
    return None


def register_entry(entry: dict) -> Waiting:
    """An entry of the local workflow register, temporary or permanent."""
    subject = f"The entry of `{entry['workflow']}`"
    if "declined-request" in entry:
        return Waiting(subject, entry["declined-request"], permanent=True)
    return Waiting(subject, entry["request"], waits_for=entry["waits-for"], removal="remove the workflow and its entry",
                   declined=f"make the entry permanent, with `declined-request: {entry['request']}` in place of `request` and `waits-for`")


def free_job_request(request: int, waits_for: str) -> Waiting:
    """The free job that names its request and what it waits for."""
    return Waiting(f"The free job, `parts.{FREE_JOB}`,", request, waits_for=waits_for,
                   removal=f"remove the work from the free job with `request` and `waits-for` of `parts.{FREE_JOB}`",
                   declined=f"remove `request` and `waits-for` from `parts.{FREE_JOB}`; the work stays in the free job")


def workaround_request(entry: dict) -> Waiting:
    return Waiting(f"The workaround `{entry['path']}`", entry["request"], waits_for=entry["waits-for"],
                   removal="remove the workaround file and its entry", requires_open_shared_ci=True)


def removed_workaround_findings(options: argparse.Namespace, workarounds: list[dict]) -> list[Finding]:
    if options.event != "pull_request" or options.base is None:
        return []
    root = Path(options.root)
    base = options.base
    changed = (plan.git(root, "diff", "--quiet", base, "--", plan.CONFIGURATION).returncode
               if re.fullmatch(r"[0-9a-f]{40}", base) else 2)
    if changed == 0:
        return []
    if changed != 1:
        return [Finding(f"Could not compare `{plan.CONFIGURATION}` with the pull request's base commit to check for removed workaround entries.",
                        plan.CONFIGURATION)]
    previous = (plan.base_configuration(root, base) or {}).get(WORKAROUNDS)
    if not isinstance(previous, list):
        return []
    registered = {entry["path"] for entry in workarounds}
    findings = []
    for entry in previous:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str) or path in registered:
            continue
        file = root / path
        if file.is_file() or file.is_symlink():
            findings.append(Finding(f"`{WORKAROUNDS}` no longer lists `{path}`, but `{path}` is still present. Keep its entry until you switch to "
                                    f"`{entry.get('waits-for')}` and remove the workaround file.", plan.CONFIGURATION))
    return findings


def run_register(options: argparse.Namespace, *, configuration_result: tuple[dict | None, list[str]] | None = None, versions: dict | None = None, shared: str | None = None) -> int:
    title = "Registered workarounds" if options.workarounds_only else REGISTER_TITLE
    if shared is None and holds_the_shared_parts(options, Path(options.kit), title):
        return 0
    configuration, reasons = read_configuration(Path(options.root), Path(options.schemas), versions) if configuration_result is None else configuration_result
    if configuration is None:
        return report(options, title, [unusable_configuration(reasons)], [])
    entries = [] if options.workarounds_only else configuration.get("local-workflows") or []
    workarounds = configuration.get(WORKAROUNDS) or []
    free_job = {} if options.workarounds_only else (configuration.get("parts") or {}).get(FREE_JOB) or {}
    stated = [key for key in ("request", "waits-for") if key in free_job]
    findings = removed_workaround_findings(options, workarounds)
    if not entries and not stated and not workarounds:
        return report(options, title, findings, ["The local workflow register is empty."]) if not options.workarounds_only or findings else 0
    switches = False
    if len(stated) == 1:
        missing = "waits-for" if stated == ["request"] else "request"
        findings.append(Finding(f"The free job, `parts.{FREE_JOB}`, states `{stated[0]}` without `{missing}`: a request for shared CI names both, or neither.", plan.CONFIGURATION))
    waiting = [register_entry(entry) for entry in entries]
    if len(stated) == 2:
        waiting.append(free_job_request(free_job["request"], free_job["waits-for"]))
    waiting += [workaround_request(entry) for entry in workarounds]
    api = Api(options.api_url, options.repository, os.environ.get("GITHUB_TOKEN"))
    existing = existing_parts(Path(options.schemas), versions)
    for item in waiting:
        part, _, setting = item.waits_for.partition(".")
        if part in existing and (not setting or setting in existing[part]):
            switches = True
            what = (f"the setting `{setting}` of the part `{part}`, which exists now: state it under `parts.{part}` in" if setting else
                    f"the part `{part}`, which exists now: switch the part on under `parts` in")
            findings.append(Finding(f"{item.subject} waits for {what} `{plan.CONFIGURATION}`, {item.removal}, and close the request #{item.request}.", plan.CONFIGURATION))
        problem = issue_problem(api, item)
        if problem:
            findings.append(Finding(f"{item.subject} names the {'declined ' if item.permanent else ''}request #{item.request}, which {problem}.", plan.CONFIGURATION))
    if switches:
        findings.append(Finding(f"The catalogue describes the part: {catalogue_url(shared_repository(Path(options.kit)) if shared is None else shared)}"))
    passed = ("Every entry of the local workflow register names its issue, and no part that an entry waits for exists yet."
              if entries else "The local workflow register is empty.")
    if stated:
        passed += " The free job names its request, and what it waits for does not exist yet."
    if workarounds:
        message = "Every workaround names an open `shared-ci` request for a setting that does not exist yet."
        passed = message if options.workarounds_only else f"{passed} {message}"
    return report(options, title, findings, [passed])


# --- dependabot -----------------------------------------------------------------------------------------------------

DEPENDABOT_TITLE = "Generated Dependabot configuration"
UPDATE_SCHEDULE = """    schedule:
      interval: weekly
    cooldown:
      default-days: 7
"""
MINOR_AND_PATCH_GROUP = """      minor-and-patch:
        patterns: ["*"]
        update-types: [minor, patch]
"""
PER_DEPENDENCY_GROUP = """      per-dependency:
        group-by: dependency-name
        patterns: ["*"]
"""


class DependabotGroup(TypedDict):
    patterns: list[str]


class DependabotEcosystem(TypedDict):
    directories: list[str]
    groups: NotRequired[dict[str, DependabotGroup]]


def dependabot_text(ecosystems: Mapping[str, list[str] | DependabotEcosystem], shared: str) -> str:
    """Generate one entry per ecosystem in configuration order, with any named groups before the default."""
    text = "version: 2\nupdates:\n"
    for ecosystem, settings in ecosystems.items():
        directories = settings if isinstance(settings, list) else settings["directories"]
        if len(directories) == 1:
            place, default_group = f"    directory: {directories[0]}\n", MINOR_AND_PATCH_GROUP
        else:
            place = "    directories:\n" + "".join(f"      - {directory}\n" for directory in directories)
            default_group = PER_DEPENDENCY_GROUP
        text += f"  - package-ecosystem: {ecosystem}\n" + place + UPDATE_SCHEDULE + "    groups:\n"
        if isinstance(settings, dict):
            for name, rule in settings.get("groups", {}).items():
                patterns = json.dumps(rule["patterns"], ensure_ascii=False)
                text += f"      {json.dumps(name)}:\n        patterns: {patterns}\n"
        text += default_group
        if ecosystem == "github-actions":
            text += f"    ignore:\n      - dependency-name: {shared}\n"
    return text


def run_dependabot(options: argparse.Namespace, *, configuration_result: tuple[dict | None, list[str]] | None = None, shared: str | None = None) -> int:
    kit, root = Path(options.kit), Path(options.root)
    if shared is None and holds_the_shared_parts(options, kit, DEPENDABOT_TITLE):
        return 0
    configuration, reasons = read_configuration(root, Path(options.schemas)) if configuration_result is None else configuration_result
    if configuration is None:
        return report(options, DEPENDABOT_TITLE, [unusable_configuration(reasons)], [])
    ecosystems = configuration.get("dependabot") or {}
    held, other = read_bytes(root / DEPENDABOT_FILE), read_bytes(root / DEPENDABOT_OTHER_NAME)
    if not ecosystems:
        findings = [Finding(f"`{name}` exists, but `{plan.CONFIGURATION}` states no Dependabot ecosystems under `dependabot`: state them there or remove the file.", name)
                    for name, content in ((DEPENDABOT_FILE, held), (DEPENDABOT_OTHER_NAME, other)) if content is not None]
        return report(options, DEPENDABOT_TITLE, findings, [f"`{plan.CONFIGURATION}` states no Dependabot ecosystems, and the repository holds no Dependabot configuration."])
    expected = dependabot_text(ecosystems, shared_repository(kit) if shared is None else shared)
    findings = []
    if held is None:
        findings.append(Finding(f"`{DEPENDABOT_FILE}` does not exist; it is generated from `dependabot` in `{plan.CONFIGURATION}`.", DEPENDABOT_FILE))
    elif held != expected.encode("utf-8"):
        findings.append(Finding(f"`{DEPENDABOT_FILE}` differs from the file generated from `dependabot` in `{plan.CONFIGURATION}`.", DEPENDABOT_FILE))
    if other is not None:
        findings.append(Finding(f"`{DEPENDABOT_OTHER_NAME}` exists; the generated file is `{DEPENDABOT_FILE}`.", DEPENDABOT_OTHER_NAME))
    details = [f"The expected content of `{DEPENDABOT_FILE}`:", "", "```yaml", *expected.splitlines(), "```"]
    return report(options, DEPENDABOT_TITLE, findings, [f"`{DEPENDABOT_FILE}` equals the file generated from `dependabot` in `{plan.CONFIGURATION}`."], details=details)


ALL_TITLE = "Consumer checks"


def run_all(options: argparse.Namespace) -> int:
    """Run callers, register and dependabot once, sharing one parsed configuration and schema."""
    kit, root, schemas = Path(options.kit), Path(options.root), Path(options.schemas)
    if holds_the_shared_parts(options, kit, ALL_TITLE):
        return 0
    shared = shared_repository(kit)
    try:
        versions = plan.schema_versions(schemas)
    except plan.SchemaError as error:
        configuration_result: tuple[dict | None, list[str]] = (None, str(error).splitlines())
        versions = None
    else:
        configuration_result = read_configuration(root, schemas, versions)
    statuses = [
        run_callers(options, configuration_result=configuration_result, shared=shared),
        run_register(options, configuration_result=configuration_result, versions=versions, shared=shared),
        run_dependabot(options, configuration_result=configuration_result, shared=shared),
    ]
    return 1 if any(statuses) else 0


# --- the command line -----------------------------------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(description="Check a consumer's fixed callers, local workflow register and generated Dependabot configuration.")
    commands = main_parser.add_subparsers(dest="command", required=True)
    for name, text in (("all", "run callers, register and dependabot as one check"),
                       ("callers", "compare the fixed callers with their templates and the other workflow files with the register"),
                       ("register", "ask GitHub for the issue that each entry of the register names"),
                       ("dependabot", "compare the Dependabot configuration with the one generated from the configuration file")):
        command = commands.add_parser(name, help=text)
        command.add_argument("--root", default=".", help="the repository's checkout")
        command.add_argument("--schemas", default=str(plan.SCHEMAS), help="the schema folder of the configuration file")
        command.add_argument("--event", default="", help="the name of the event of the run")
        command.add_argument("--author", default="", help="the login of the pull request's author, empty on another event")
        command.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""), help="the repository of the run, as OWNER/NAME")
        command.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"), help="the address of the GitHub API")
        command.add_argument("--summary", help="the file that receives the Markdown summary")
        command.add_argument("--kit", default=str(KIT), help="the consumer kit with the templates and their record")
    for name in ("all", "callers"):
        commands.choices[name].add_argument("--today", type=datetime.date.fromisoformat, help="the date of the run as YYYY-MM-DD; the current date in UTC without it")
    for name in ("all", "register"):
        commands.choices[name].add_argument("--base", help="the base commit SHA of the pull request, for checking removed workaround entries")
    commands.choices["all"].set_defaults(workarounds_only=False)
    commands.choices["register"].add_argument("--workarounds-only", action="store_true", help="check temporary workarounds only")
    return main_parser


def main(argv: list[str] | None = None) -> int:
    options = parser().parse_args(argv)
    try:
        return {"all": run_all, "callers": run_callers, "register": run_register, "dependabot": run_dependabot}[options.command](options)
    except KitError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
