"""The push lookup, the reuse key and the result store of the suite selection.

The push lookup finds the pull request of a pushed commit through ``commits/<sha>/pulls``, reads the structured
``tested-state`` artifact of that pull request's last successful code run of the calling workflow, and verifies the
tested merge commit from its parents through ``git/commits/<merge>``. It decides the case of the push: its tree equals
the passed tested tree, its pull request was behind, the selection runs over the pull request's files, or over the
push's own changed files. In every case it names the last passed commit from the default branch's own runs of the
calling workflow and their verdict jobs, never from the default-branch record. The shared lookup reads the shared CI digests directly from the restored default-branch record without log scraping or a
fixed walk limit. On a landing it takes them from the plan of the last passed commit's run when the record is gone or
belongs to another commit. A missing, evicted or unreadable record or digest counts as changed and emits a counted
fallback notice by reason. The reuse key of a unit holds the
content of its reads in the tested tree, its command, the versions its setups pin, the runner label of its job, the
content of every unrecorded input that selects it (``unrecorded.py``) and the shared CI digests of its platform, tools
and language steps.
``store`` writes the record of the passed results (``Record``) of a pull-request run or, with ``--default-branch``, of a
passed default-branch run. A landing takes over passes from these two records alone (``landing_passes``).
``suite_selection.py`` runs the commands; ``docs/maintaining.md`` documents them.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from revisions import ALL_ZERO, commit_id, git
from suite_selection import module_name

if TYPE_CHECKING:
    from suite_selection import IgnoreRules

DIGEST_STEP = "Take the shared CI digests"  # the step of plan / suite-selection.yml that prints them
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
RECORD_VERSION = 2
TESTED_STATE_VERSION = 1
TESTED_STATE_ARTIFACT = "tested-state"
TESTED_STATE_FILE = "tested-state.json"
PULL_REQUEST_RECORD_ARTIFACT = "pull-request-record"
PULL_REQUEST_RECORD_FILE = "record.json"
PLAN_ARTIFACT = "ci-plan"
PLAN_FILE = "ci-plan.json"
UNLISTED_PREFIX = "unlisted:"  # starts the name under which a unit without a stored list stands in place of its key
DISPATCH_TITLE = re.compile(r"dependabot-merged ([0-9a-f]{40})")  # the title that the fixed caller gives a dispatch run
VERDICT_JOB = "verdict"
VERDICT_RUN_CONCLUSIONS = ("success", "failure", "timed_out")  # a run with another conclusion reached no verdict
RUNS_PER_PAGE = 30  # a page of 100 runs takes GitHub almost a second longer
JOBS_PER_PAGE = 100
PULL_REQUEST_RUNS_PER_PAGE = 20
LAST_PASSED_REQUESTS = 40  # the most requests that the search for the last passed commit starts
ANSWER_ATTEMPTS = 3
ANSWER_DELAY_SECONDS = 2.0
CASES = ("identical", "behind", "pull-request", "own")
FAILING_JOB_RESULTS = ("failure", "cancelled", "timed_out")
API_TIMEOUT = 20  # seconds per request


def fallback_notice(reason: str, detail: str) -> str:
    """GitHub Actions notice emitted whenever selection or lookup falls back to running more."""
    return f"::notice title=ci-fallback::{reason}: {detail}"


class ApiError(Exception):
    """A request to the GitHub API failed; the message names the request."""


class RecordError(Exception):
    """A lookup, a record or a passed-entry file cannot be read."""


def parse_digests(value: object) -> dict[str, str] | None:
    """Validate a shared CI digests mapping (JSON string or dict of non-empty name to 64-hex SHA-256).
    An unreadable or malformed value returns None."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    if (not isinstance(value, dict) or not value
            or not all(isinstance(k, str) and k and isinstance(v, str) and HEX_DIGEST.fullmatch(v) for k, v in value.items())):
        return None
    return {k: value[k] for k in sorted(value)}


def moved_digest_names(current: dict[str, str], other: dict[str, str]) -> set[str]:
    """Digest names whose value differs between ``current`` and ``other``; a name absent on either side counts as moved."""
    return {name for name in set(current) | set(other) if current.get(name) != other.get(name)}


@dataclass(frozen=True)
class LastPassed:
    """The last passed commit and the default-branch run that passed it."""

    commit: str
    run: int


@dataclass(frozen=True)
class Lookup:
    case: str  # one of CASES
    head: str  # the pushed commit
    landing_base: str | None  # the commit the push landed on, or None when it is unknown
    reason: str
    pull_request: int | None = None
    tested_merge: str | None = None
    tested_base: str | None = None
    tested_run: int | None = None  # the passed pull-request run of an identical or behind merge
    tested_digests: dict[str, str] | None = None  # the shared CI digests that run took
    last_passed: LastPassed | None = None  # None when no commit at or before the landing base passed, or none was found
    fallbacks: dict[str, str] = field(default_factory=dict)  # each machine-readable reason to select more, with its detail

    @property
    def landing_base_passed(self) -> bool:
        return self.last_passed is not None and self.last_passed.commit == self.landing_base

    def document(self) -> dict:
        return {"case": self.case, "head": self.head, "landing_base": self.landing_base, "reason": self.reason,
                "pull_request": self.pull_request, "tested_merge": self.tested_merge, "tested_base": self.tested_base,
                "tested_run": self.tested_run, "tested_digests": self.tested_digests,
                "last_passed": None if self.last_passed is None else {"commit": self.last_passed.commit, "run": self.last_passed.run},
                "fallbacks": self.fallbacks}


def read_lookup(path: Path) -> Lookup:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RecordError(f"the push lookup {path} cannot be read: {error}") from error
    if not isinstance(raw, dict) or raw.get("case") not in CASES or not isinstance(raw.get("head"), str) or not raw["head"]:
        raise RecordError(f"the push lookup {path} must name a case and the pushed commit")
    if raw["case"] == "behind" and not (isinstance(raw.get("tested_base"), str) and isinstance(raw.get("landing_base"), str)):
        raise RecordError(f"the push lookup {path} of a behind pull request must name the tested base and the landing base")
    passed = raw.get("last_passed")
    return Lookup(raw["case"], raw["head"], raw.get("landing_base") or None, str(raw.get("reason", "")), raw.get("pull_request"),
                  raw.get("tested_merge"), raw.get("tested_base"),
                  raw.get("tested_run") if isinstance(raw.get("tested_run"), int) and not isinstance(raw.get("tested_run"), bool) else None,
                  parse_digests(raw.get("tested_digests")),
                  LastPassed(passed["commit"], passed["run"]) if isinstance(passed, dict) else None,
                  dict(raw.get("fallbacks") or {}))


# --- the GitHub API -------------------------------------------------------------------------------------------


class _KeepRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


class Api:
    """GET requests to the repository's REST API with the job's token."""

    def __init__(self, url: str, repository: str, token: str | None) -> None:
        self.base = url.rstrip("/") + f"/repos/{repository}/"
        self.token = token
        self.opener = urllib.request.build_opener(_KeepRedirect)
        self.calls = 0
        self.request_id: str | None = None  # the x-github-request-id of the last answer of the API

    def _get(self, path: str) -> tuple[bytes, str | None]:
        """The body of a response, or the location of a redirect."""
        request = urllib.request.Request(self.base + path, headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        self.calls += 1
        self.request_id = None
        try:
            with self.opener.open(request, timeout=API_TIMEOUT) as response:
                self.request_id = response.headers.get("X-GitHub-Request-Id")
                return response.read(), None
        except urllib.error.HTTPError as error:
            self.request_id = error.headers.get("X-GitHub-Request-Id") if error.headers is not None else None
            error.close()
            if error.code in (301, 302, 303, 307, 308) and error.headers.get("Location"):
                return b"", error.headers["Location"]
            raise ApiError(f"GET {path} answered {error.code}") from error
        except (urllib.error.URLError, OSError) as error:
            raise ApiError(f"GET {path} failed: {error}") from error

    def json(self, path: str):
        body, location = self._get(path)
        if location is not None:
            raise ApiError(f"GET {path} redirected")
        try:
            return json.loads(body)
        except json.JSONDecodeError as error:
            raise ApiError(f"GET {path} returned no JSON") from error

    def bytes(self, path: str) -> bytes:
        """A raw body; a redirect, such as that of an artifact archive, is followed once without the token."""
        body, location = self._get(path)
        if location is not None:
            try:
                with urllib.request.urlopen(urllib.parse.urljoin(self.base + path, location), timeout=API_TIMEOUT) as response:
                    body = response.read()
            except (urllib.error.URLError, OSError) as error:
                if isinstance(error, urllib.error.HTTPError):
                    error.close()
                raise ApiError(f"GET {path} failed after its redirect: {error}") from error
        return body

    def text(self, path: str) -> str:
        """A text body; a redirect is followed once without the token."""
        return self.bytes(path).decode("utf-8", errors="replace")


def ask(api: Api, path: str, complete: Callable[[object], bool]) -> tuple[object, bool]:
    """The answer to a GET request, asked again while it fails or ``complete`` rejects it, and whether it is complete.
    Raises ``ApiError`` when the last attempt fails."""
    for _ in range(ANSWER_ATTEMPTS - 1):
        try:
            answer = api.json(path)
            if complete(answer):
                return answer, True
        except ApiError:
            pass
        time.sleep(ANSWER_DELAY_SECONDS)
    answer = api.json(path)
    return answer, complete(answer)


def listed(answer: object, name: str) -> list[dict]:
    """The items with an id under ``name`` in an answer of GitHub that lists runs, jobs or artifacts."""
    items = answer.get(name) if isinstance(answer, dict) else None
    return [item for item in items if isinstance(item, dict) and isinstance(item.get("id"), int)] if isinstance(items, list) else []


def total_count(answer: object) -> int:
    total = answer.get("total_count") if isinstance(answer, dict) else None
    return total if isinstance(total, int) else 0


def full_page(answer: object, name: str, per_page: int, page: int = 1) -> bool:
    """Whether a page lists something, and as many items as its total count promises."""
    return len(listed(answer, name)) >= max(1, min(per_page, total_count(answer) - (page - 1) * per_page))


# --- the last passed commit -----------------------------------------------------------------------------------


def default_branch_commit(run: dict) -> str | None:
    """The commit that a workflow run on the default branch counts for, or None when it counts for none: a push run
    counts for its head commit and a dispatch run for the commit in its title. A cancelled run counts for no commit,
    and neither does a run of any other event, such as a full recording."""
    if run.get("conclusion") == "cancelled":
        return None
    if run.get("event") == "push":
        return run.get("head_sha")
    if run.get("event") == "repository_dispatch":
        named = DISPATCH_TITLE.fullmatch(str(run.get("display_title")))
        return named.group(1) if named else None
    return None


def run_verdict(api: Api, run_id: int) -> str | None:
    """The conclusion of the verdict job in the latest attempt of a completed run, or None when it gave no verdict."""
    page = 1
    while True:
        path = f"actions/runs/{run_id}/jobs?per_page={JOBS_PER_PAGE}&page={page}"
        answer, complete = ask(api, path, lambda answer: full_page(answer, "jobs", JOBS_PER_PAGE, page))
        for job in listed(answer, "jobs"):
            if str(job.get("name")).rsplit(" / ", 1)[-1] == VERDICT_JOB:
                return job.get("conclusion") if job.get("conclusion") in ("success", "failure") else None
        if not complete:
            raise ApiError(f"GET {path} stayed incomplete")
        if page * JOBS_PER_PAGE >= total_count(answer):
            return None
        page += 1


def last_passed_commit(root: Path, api: Api, workflow: str, branch: str, landing: str, own_run: int) -> tuple[LastPassed | None, dict[str, str]]:
    """The newest commit at or before ``landing`` whose newest verdict on ``branch`` is green, with the fallbacks of
    the search. ``own_run`` is the run that asks: a list that should hold it and does not is incomplete, unless it
    already shows a finished run of the landing base."""
    history = git(root, "rev-list", "--topo-order", landing)
    if history.returncode != 0:
        return None, {"unreadable-default-branch-runs": f"the commits before {landing} could not be listed: {history.stderr.strip()}"}
    age = {commit: index for index, commit in enumerate(history.stdout.split())}
    fallbacks: dict[str, str] = {}
    red: set[str] = set()
    first_call, page = api.calls, 1

    def complete(answer: object) -> bool:
        runs = listed(answer, "workflow_runs")
        if not full_page(answer, "workflow_runs", RUNS_PER_PAGE, page):
            return False
        return (page > 1 or own_run <= min(run["id"] for run in runs) or any(run["id"] == own_run for run in runs)
                or any(run.get("status") == "completed" and default_branch_commit(run) == landing for run in runs))

    def exhausted() -> bool:
        return api.calls - first_call >= LAST_PASSED_REQUESTS

    limit = {"last-passed-commit-limit": f"no passed commit at or before {landing} was found within {LAST_PASSED_REQUESTS} requests"}
    try:
        while not exhausted():
            answer, whole = ask(api, f"actions/workflows/{urllib.parse.quote(workflow)}/runs?branch={urllib.parse.quote(branch, safe='')}"
                                     f"&per_page={RUNS_PER_PAGE}&page={page}", complete)
            if not whole:
                fallbacks["incomplete-default-branch-runs"] = f"GitHub's list of the runs of `{workflow}` on `{branch}` stayed empty or incomplete"
            candidates = sorted((age[commit], -run["id"], commit) for run in listed(answer, "workflow_runs")
                                if run.get("conclusion") in VERDICT_RUN_CONCLUSIONS and (commit := default_branch_commit(run)) in age)
            for _, negative_id, commit in candidates:
                if commit in red:
                    continue
                if exhausted():
                    return None, fallbacks | limit
                verdict = run_verdict(api, -negative_id)
                if verdict == "success":
                    return LastPassed(commit, -negative_id), fallbacks
                if verdict == "failure":
                    red.add(commit)
            if page * RUNS_PER_PAGE >= total_count(answer):
                return None, fallbacks
            page += 1
    except ApiError as error:
        return None, fallbacks | {"unreadable-default-branch-runs": f"the last passed commit could not be looked up: {error}"}
    return None, fallbacks | limit


# --- the push lookup and structured tested state --------------------------------------------------------------


def write_tested_state(root: Path, pull_request: int, run_id: int, run_attempt: int,
                       digests: dict[str, str] | None, output: Path) -> dict:
    """Write the structured tested-state document of a pull-request merge checkout."""
    tested_merge = commit_id(root, "HEAD")
    tested_base = commit_id(root, "HEAD^1")
    head = commit_id(root, "HEAD^2")
    tree_result = git(root, "rev-parse", "HEAD^{tree}")
    tree = tree_result.stdout.strip() if tree_result.returncode == 0 else ""
    if not (tested_merge and tested_base and head and FULL_SHA.fullmatch(tree)):
        raise RecordError("HEAD must be a pull-request merge commit with two parents and a readable tree")
    state = {
        "version": TESTED_STATE_VERSION,
        "pull_request": pull_request,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "head": head,
        "tested_base": tested_base,
        "tested_merge": tested_merge,
        "tree": tree,
        "digests": digests,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return state


def run_artifact(api: Api, run_id: int, name: str, file: str, *, expected: bool = True) -> tuple[object, str]:
    """The JSON document ``file`` in the artifact ``name`` of a run, or None with why it has none: ``missing`` without
    an active artifact, or ``unreadable: <error>``. An empty list is asked again when the run is ``expected`` to have
    the artifact."""
    answer, _ = ask(api, f"actions/runs/{run_id}/artifacts?name={name}", lambda answer: not expected or bool(listed(answer, "artifacts")))
    artifacts = answer.get("artifacts") if isinstance(answer, dict) else None
    chosen = next(
        (item for item in (artifacts or []) if isinstance(item, dict)
         and item.get("name") == name
         and not item.get("expired")
         and isinstance(item.get("id"), int) and not isinstance(item.get("id"), bool)),
        None,
    )
    if chosen is None:
        return None, "missing"
    archive_bytes = api.bytes(f"actions/artifacts/{chosen['id']}/zip")
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            return json.loads(archive.read(file).decode("utf-8")), ""
    except (zipfile.BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError) as error:
        return None, f"unreadable: {error}"


def read_tested_state_artifact(api: Api, run_id: int, pull_request: int, head: str) -> tuple[dict | None, str | None, str]:
    """Download and validate the ``tested-state`` artifact of ``run_id``.
    Returns ``(state, fallback_reason, detail)``."""
    raw, problem = run_artifact(api, run_id, TESTED_STATE_ARTIFACT, TESTED_STATE_FILE, expected=False)
    if problem == "missing":
        return None, "missing-pr-record", f"run {run_id} of pull request #{pull_request} has no active `{TESTED_STATE_ARTIFACT}` artifact"
    if problem:
        return None, "unreadable-pr-record", f"the `{TESTED_STATE_ARTIFACT}` artifact of run {run_id} of pull request #{pull_request} is {problem}"
    if (not isinstance(raw, dict)
            or raw.get("version") != TESTED_STATE_VERSION or isinstance(raw.get("version"), bool)
            or raw.get("pull_request") != pull_request or isinstance(raw.get("pull_request"), bool)
            or raw.get("head") != head
            or not isinstance(raw.get("tested_merge"), str) or not FULL_SHA.fullmatch(raw["tested_merge"])
            or not isinstance(raw.get("tested_base"), str) or not FULL_SHA.fullmatch(raw["tested_base"])
            or not isinstance(raw.get("tree"), str) or not FULL_SHA.fullmatch(raw["tree"])):
        return None, "unreadable-pr-record", f"the `{TESTED_STATE_ARTIFACT}` artifact of run {run_id} of pull request #{pull_request} has an invalid structure"
    return raw, None, ""


def landing_base(root: Path, sha: str, before: str | None) -> str | None:
    """The commit the push landed on: the previous head of the push, or the first parent of the commit."""
    if before and not ALL_ZERO.match(before):
        commit = commit_id(root, before)
        if commit is not None:
            return commit
    return commit_id(root, f"{sha}^1")


def lookup(root: Path, api: Api, workflow: str, branch: str, sha: str, own_run: int, before: str | None = None,
           run_attempt: int = 1) -> Lookup:
    """The case of a pushed commit and the last passed commit on ``branch``, the default branch. ``workflow`` is the
    file name of the calling workflow and ``own_run`` its current run. Never reads job logs and never skips on a failed
    request."""
    landing = landing_base(root, sha, before)
    found = pull_request_case(root, api, workflow, sha, landing, run_attempt)
    if landing is None:
        return found
    passed, fallbacks = last_passed_commit(root, api, workflow, branch, landing, own_run)
    found = replace(found, last_passed=passed, fallbacks=found.fallbacks | fallbacks)
    if found.case == "behind" and not found.landing_base_passed and not fallbacks:
        found = replace(found, fallbacks={"unpassed-landing-base": f"the landing base {landing} has not passed; {last_passed_text(found)}"})
    return found


def download_pull_request_record(api: Api, found: Lookup, output: Path) -> str:
    """Write the record of the run that tested the landing's pull request to ``output``, and say what came of it. A
    record that cannot be downloaded leaves no file, which ``select`` counts as a fallback."""
    output.unlink(missing_ok=True)
    if found.tested_run is None:
        return "No run tested this landing's pull request, so no record is read."
    where = f"the `{PULL_REQUEST_RECORD_ARTIFACT}` artifact of run {found.tested_run}"
    try:
        raw, problem = run_artifact(api, found.tested_run, PULL_REQUEST_RECORD_ARTIFACT, PULL_REQUEST_RECORD_FILE)
    except ApiError as error:
        return f"Could not read {where}: {error}."
    if problem:
        return f"Could not read {where}: it is {problem}."
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(raw) + "\n", encoding="utf-8")
    return f"Read {where}."


def last_passed_text(found: Lookup) -> str:
    if found.last_passed is None:
        return "no last passed commit was found"
    return f"the last passed commit is {found.last_passed.commit}, which passed in run {found.last_passed.run}"


def pushed_pull_request(pulls: object, sha: str) -> dict | None:
    """The pull request that ``sha`` merged, from the answer of ``commits/<sha>/pulls``."""
    items = [item for item in pulls if isinstance(item, dict)] if isinstance(pulls, list) else []
    return next((item for item in items if item.get("merge_commit_sha") == sha), items[0] if items else None)


def names_head(pull: dict | None) -> bool:
    return (pull is not None and isinstance(pull.get("number"), int) and not isinstance(pull.get("number"), bool)
            and isinstance((pull.get("head") or {}).get("sha"), str))


def pull_request_case(root: Path, api: Api, workflow: str, sha: str, landing: str | None, run_attempt: int) -> Lookup:
    """The case of a pushed commit from its pull request, whose last successful non-edited run of ``workflow`` uploaded
    a structured ``tested-state`` artifact."""
    if run_attempt > 1:
        return Lookup("own", sha, landing, f"attempt {run_attempt} is a re-run, which selects over the push's own changed files")

    def own(reason: str, fallback: str) -> Lookup:
        return Lookup("own", sha, landing, reason, fallbacks={fallback: reason})

    try:
        pulls, _ = ask(api, f"commits/{sha}/pulls", lambda answer: names_head(pushed_pull_request(answer, sha)))
    except ApiError as error:
        return own(f"the pull request of {sha} could not be looked up: {error}", "push-lookup-api-error")
    pull = pushed_pull_request(pulls, sha)
    if pull is None:
        return own(f"GitHub names no pull request of {sha}", "no-pull-request")
    if not names_head(pull):
        return own(f"the pull request of {sha} names no head commit", "unreadable-pr-record")
    number, head = pull["number"], pull["head"]["sha"]

    def fallback_result(reason: str, fallback: str, **found) -> Lookup:
        return Lookup("pull-request", sha, landing, reason, number, **found, fallbacks={fallback: reason})

    try:
        runs_doc, _ = ask(api, f"actions/workflows/{urllib.parse.quote(workflow)}/runs?head_sha={head}&event=pull_request&status=success"
                               f"&per_page={PULL_REQUEST_RUNS_PER_PAGE}",
                          lambda answer: full_page(answer, "workflow_runs", PULL_REQUEST_RUNS_PER_PAGE))
        runs = [item for item in listed(runs_doc, "workflow_runs") if item.get("conclusion") != "cancelled"]
        if not runs:
            return fallback_result(f"pull request #{number} has no successful run of `{workflow}` on its head {head}", "no-passed-pr-run")
        chosen_run: int | None = None
        state: dict | None = None
        last_reason = ""
        for item in runs:
            candidate_state, state_fb, detail = read_tested_state_artifact(api, item["id"], number, head)
            if candidate_state is not None:
                chosen_run, state = item["id"], candidate_state
                break
            if state_fb == "unreadable-pr-record":
                return fallback_result(detail, state_fb)
            last_reason = detail
        if state is None or chosen_run is None:
            return fallback_result(last_reason or f"pull request #{number} has no `{TESTED_STATE_ARTIFACT}` artifact", "missing-pr-record")
        full, base, tree = state["tested_merge"], state["tested_base"], state["tree"]
        merge = api.json(f"git/commits/{full}")
    except ApiError as error:
        return fallback_result(f"the tested merge commit of pull request #{number} could not be read: {error}", "push-lookup-api-error")

    parents = [parent.get("sha") for parent in merge.get("parents") or []] if isinstance(merge, dict) else []
    merge_tree = (merge.get("tree") or {}).get("sha") if isinstance(merge, dict) else None
    if not isinstance(merge, dict) or merge.get("sha") != full or parents != [base, head] or merge_tree != tree:
        return fallback_result(f"the tested merge commit {full} of run {chosen_run} does not verify as the merge of {head} into {base} with tree {tree}",
                               "unreadable-pr-record")
    digests = parse_digests(state.get("digests"))
    found = dict(tested_merge=full, tested_base=base, tested_run=chosen_run, tested_digests=digests)
    pushed_tree = git(root, "rev-parse", f"{sha}^{{tree}}")
    if pushed_tree.returncode == 0 and pushed_tree.stdout.strip() == tree:
        return Lookup("identical", sha, landing,
                      f"the tree of {sha} equals the tested tree of {full}, which passed in run {chosen_run} of pull request #{number}",
                      number, **found)
    if landing is not None and base != landing and git(root, "merge-base", "--is-ancestor", base, landing).returncode == 0:
        return Lookup("behind", sha, landing, f"pull request #{number} was tested on {base} and landed on {landing}", number, **found)
    return fallback_result(f"the tree of {sha} differs from the tested tree of {full}, and its tested base {base} is no earlier commit of the landing base",
                           "tested-tree-differs", tested_merge=full, tested_base=base)


@dataclass(frozen=True)
class SharedLookup:
    """The shared CI digests that a run took, and those of the default branch's last passed run; ``previous`` is None
    when no record or plan gives them."""

    digests: dict[str, str]
    previous: dict[str, str] | None
    reason: str
    run: int | None = None
    commit: str | None = None
    fallback: str | None = None
    log: tuple[str, ...] = field(default=(), compare=False)  # the lines the lookup logs; not in the document

    def moved_digests(self, previous: dict[str, str] | None = None, *, use_given: bool = False) -> frozenset[str] | None:
        """The digest names that differ from ``previous`` (or ``self.previous``), or None when no readable previous
        digests exist (meaning every digest counts as moved). A digest present on either side and missing on the other
        counts as moved."""
        compared = previous if use_given else self.previous
        if compared is None:
            return None
        return frozenset(moved_digest_names(self.digests, compared))

    @property
    def moved(self) -> bool:
        moved = self.moved_digests()
        return moved is None or bool(moved)

    def document(self) -> dict:
        return {"digests": self.digests, "previous": self.previous, "reason": self.reason,
                "run": self.run, "commit": self.commit, "fallback": self.fallback}


def read_shared_lookup(path: Path) -> SharedLookup:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RecordError(f"the shared lookup {path} cannot be read: {error}") from error
    digests = parse_digests(raw.get("digests")) if isinstance(raw, dict) else None
    if digests is None:
        raise RecordError(f"the shared lookup {path} must name the shared CI digests")
    previous = parse_digests(raw.get("previous"))
    run = raw.get("run")
    commit = raw.get("commit")
    fallback = raw.get("fallback")
    return SharedLookup(digests, previous, str(raw.get("reason", "")),
                        run if isinstance(run, int) and not isinstance(run, bool) else None,
                        commit if isinstance(commit, str) and commit else None,
                        fallback if isinstance(fallback, str) and fallback else None)


def shared_lookup(digests: dict[str, str], default_record: Path | None, found: Lookup | None = None,
                  api: Api | None = None) -> SharedLookup:
    """Compare ``digests`` with the shared CI digests stored in the restored default-branch record, with no log
    scraping and no fixed walk limit. On a landing (``found``) they must be those of the last passed commit: when the
    record is gone or belongs to another commit, ``api`` reads them from the plan of that commit's run. Without
    readable digests ``previous`` is None with a fallback reason, so selection runs more."""
    record, fallback, detail = read_default_record(default_record)
    passed = found.last_passed if found is not None else None
    if record is not None and record.digests is None:
        fallback, detail = "unreadable-default-branch-digests", f"the default-branch record of run {record.run_id} on {record.commit} holds no readable shared CI digests"
    elif record is not None and passed is not None and record.commit != passed.commit:
        fallback, detail = "unreadable-default-branch-digests", f"the default-branch record of run {record.run_id} is of {record.commit} and not of the last passed commit {passed.commit}"
    if fallback is None:
        assert record is not None
        compared = "equal" if record.digests == digests else "differ from"
        why = f"the shared CI digests {compared} those of run {record.run_id}, the last passed default-branch record on {record.commit}"
        return SharedLookup(digests, record.digests, why, run=record.run_id, commit=record.commit, fallback=None,
                            log=(f"Read default-branch record of run {record.run_id} on {record.commit}.",))
    if passed is not None and api is not None:
        previous, problem = plan_digests(api, passed.run)
        if previous is not None:
            compared = "equal" if previous == digests else "differ from"
            why = f"the shared CI digests {compared} those in the plan of run {passed.run}, which passed the last passed commit {passed.commit}"
            return SharedLookup(digests, previous, why, run=passed.run, commit=passed.commit,
                                log=(f"Read the digests from the plan of run {passed.run}, because {detail}.",))
        detail += f", and {problem}"
    return SharedLookup(digests, None, detail, run=record.run_id if record is not None else None,
                        commit=record.commit if record is not None else None, fallback=fallback,
                        log=(f"No digests to compare with: {detail}.",))


def plan_digests(api: Api, run_id: int) -> tuple[dict[str, str] | None, str]:
    """The shared CI digests in the plan document of a run, or None with why."""
    try:
        plan, problem = run_artifact(api, run_id, PLAN_ARTIFACT, PLAN_FILE)
    except ApiError as error:
        return None, f"the plan of run {run_id} could not be read: {error}"
    if problem:
        return None, f"the `{PLAN_ARTIFACT}` artifact of run {run_id} is {problem}"
    digests = parse_digests(plan.get("digests")) if isinstance(plan, dict) else None
    return digests, "" if digests is not None else f"the plan of run {run_id} holds no readable shared CI digests"


def uses_tested_digests(found: Lookup | None) -> bool:
    """Whether ``found`` relies on the pull request's tested run and therefore compares against its tested digests."""
    return found is not None and found.case in ("identical", "behind")


def shared_markdown(found: SharedLookup) -> str:
    moved = found.moved_digests()
    if moved is None:
        prefix = "Every suite is selected: "
    elif moved:
        prefix = f"Moved digests ({', '.join(f'`{name}`' for name in sorted(moved))}): "
    else:
        prefix = "The selection runs as usual: "
    return f"## Shared CI digests\n\n{prefix}{found.reason}.\n"


def lookup_markdown(found: Lookup) -> str:
    text = last_passed_text(found)
    selects = ("Every suite runs" if found.last_passed is None
               else "The suites are selected over every change since the last passed commit")
    return f"## Push lookup\n\n{selects}: {text}.\n\n{found.reason[:1].upper()}{found.reason[1:]}.\n"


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

    def ignore_content(self, rules: IgnoreRules) -> dict:
        """The content of the ignore rules: the tracked ``.gitignore`` files and the tracked paths that they match, with
        their objects."""
        return {"files": [[path, self.entries[path]] for path in sorted(rules.files) if path in self.entries],
                "matched": [[path, self.entries[path]] for path in sorted(self.entries) if rules.ignored(path)]}


def content_digest(document: object) -> str:
    """The SHA-256 of a JSON document, independent of the order of its keys."""
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def unit_context(command, setups, versions: dict[str, str], label: str, shared_digests: dict[str, str] | None = None, *,
                 ignore_content: dict, unrecorded: dict | None = None) -> str:
    """The part of the reuse key that the stored lists do not decide: the digest of the command, the versions the setups
    pin, the runner label, the shared CI digests of the platform, tools and language steps the unit uses, the content
    of the ignore rules and the content of the unit's unrecorded inputs. ``store`` takes it from ``select`` to key a
    unit under the lists with applied additions."""
    return content_digest({"command": list(command or ()), "setups": {setup: versions.get(setup, "") for setup in setups},
                           "image": label, "digests": dict(sorted((shared_digests or {}).items())),
                           "ignore_content": ignore_content, "unrecorded": unrecorded or {}})


def unit_key(reads: dict, context: str) -> str:
    """The reuse key: the content of the reads, as ``Tree.reads`` gives it, with the unit's context (``unit_context``)."""
    return content_digest({"reads": reads, "context": context})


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

    def document(self) -> dict:
        return {
            "version": self.version,
            "run_id": self.run_id,
            "commit": self.commit,
            "tree": self.tree,
            "digests": self.digests,
            "passed": dict(sorted(self.passed.items())),
            "passed_on_tree": dict(sorted(self.passed_on_tree.items())),
        }

    def passes(self, tree: str, digests: dict[str, str] | None) -> dict[str, int]:
        """The passes that hold for a landing with ``tree`` and the shared CI ``digests``, by key or name."""
        exact = tree == self.tree and digests is not None and digests == self.digests
        return self.passed | (self.passed_on_tree if exact else {})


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
    return Record(version, run_id, commit, tree, digests, dict(passed), dict(passed_on_tree))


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


def landing_passes(default: Record | None, pull_request: Record | None, blocked: set[str], tree: str,
                   digests: dict[str, str] | None) -> dict[str, int]:
    """The passes that a landing with ``tree`` and the shared CI ``digests`` may take over, by key or name, each with the
    newest run that a record names for it. ``blocked`` holds the keys and names of the units that no pass of the pull
    request may stand for."""
    passes = default.passes(tree, digests) if default is not None else {}
    for key, run in (pull_request.passes(tree, digests) if pull_request is not None else {}).items():
        if key not in blocked:
            passes[key] = max(run, passes.get(key, run))
    return passes


def has_failing_job(needs: dict) -> bool:
    """Whether any job in ``needs`` failed, was cancelled, or timed out."""
    return any(isinstance(job, dict) and job.get("result") in FAILING_JOB_RESULTS for job in needs.values())


# --- the store ------------------------------------------------------------------------------------------------


def read_passed(directory: Path) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """The entry files that passed in a run's jobs, from every JSON file under the directory: those without additions,
    and those that ``recording.py keep`` marked with ``additions: true``."""
    passed, with_additions = set(), set()
    for path in sorted(directory.rglob("*.json")) if directory.is_dir() else ():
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
    """The ``outputs`` dict of ``selection_job`` when it ran ``select`` to completion, or None otherwise. Accepts a
    failed job whose ``plan`` output is non-empty and whose ``selection`` output is ``success``, so a failed light
    hygiene check in ``plan`` does not drop passed pull-request results; ``store_default_branch`` rejects any
    non-``success`` job before calling ``store``."""
    selection = needs.get(selection_job)
    if not isinstance(selection, dict):
        return None
    result = selection.get("result")
    outputs = selection.get("outputs") if isinstance(selection.get("outputs"), dict) else {}
    if result == "success":
        return outputs
    if result == "failure" and outputs.get("selection") == "success" and isinstance(outputs.get("plan"), str) and outputs.get("plan"):
        return outputs
    return None


def selection_outputs(needs: dict, selection_job: str) -> tuple[dict | None, dict | None]:
    """The outputs ``units`` and ``reused`` of the job that ran ``select``; None for both when it did not succeed
    (unless ``result`` is ``failure`` with a non-empty ``plan`` output and ``selection == 'success'``) or its outputs
    cannot be read."""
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


def store(needs: dict, passed: set[tuple[str, str]], run_id: int, commit: str, tree: str, digests: dict[str, str] | None,
          selection_job: str = "select", *, with_additions: set[tuple[str, str]] = frozenset(),
          applied: dict[str, str] | None = None) -> Record | None:
    """The record of a run that tested ``commit``: the results ``select`` took over, and every unit that ran and passed
    with all its entry files. ``selection_job`` names the job of the needs context that ran ``select``. Accepts a failed
    ``plan`` job whose ``plan`` output is non-empty and whose ``selection`` output is ``success``; returns None when the
    selection is not accepted, so that nothing is stored. A job that failed or was cancelled, such as a shard that
    reached its time limit, costs the record only the units whose passes no job reports. A unit without a stored list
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
    passes = {key: run for key, run in reused.items() if isinstance(run, int) and not isinstance(run, bool)}
    if applied is not None:
        for key, run in list(passes.items()):
            if key in applied:
                passes[applied[key]] = run
    for key, unit in units.items():
        if not isinstance(unit, dict) or not unit.get("entries"):
            continue
        pairs = [(unit.get("suite"), entry) for entry in unit["entries"]]
        if all(pair in passed for pair in pairs):
            passes[key] = run_id
        if applied is not None and key in applied and all(pair in passed or pair in with_additions for pair in pairs):
            passes[applied[key]] = run_id
    return Record(RECORD_VERSION, run_id, commit, tree, digests,
                  {key: run for key, run in passes.items() if HEX_DIGEST.fullmatch(key)},
                  {key: run for key, run in passes.items() if key.startswith(UNLISTED_PREFIX)})


def store_default_branch(needs: dict, passed: set[tuple[str, str]], run_id: int, commit: str, tree: str,
                         digests: dict[str, str] | None, selection_job: str = "plan") -> Record | None:
    """The default-branch record of a passed default-branch run, or None when any job failed or was cancelled."""
    selection = needs.get(selection_job)
    if not isinstance(selection, dict) or selection.get("result") != "success" or has_failing_job(needs):
        return None
    return (store(needs, passed, run_id, commit, tree, digests, selection_job)
            or Record(RECORD_VERSION, run_id, commit, tree, digests, {}, {}))


def environment_api() -> Api:
    return Api(os.environ.get("GITHUB_API_URL", "https://api.github.com"), os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN"))
