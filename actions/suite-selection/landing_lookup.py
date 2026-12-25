"""What GitHub says about a landing: which commit, run and digests count for it.

The push lookup (``lookup``) finds the pull request of a pushed commit through ``commits/<sha>/pulls``, reads the
structured ``tested-state`` artifact of that pull request's last successful code run of the calling workflow, and
verifies the tested merge commit from its parents through ``git/commits/<merge>``. It decides the case of the push
(``CASES``): its tree equals the passed tested tree, its pull request was behind, its pull request has no usable tested
state, or no pull request counts. In every case it names the last passed commit (``last_passed_commit``) from the default
branch's own runs of the calling workflow and their verdict jobs, never from the default-branch record. Of a pull
request that was behind it also establishes whether the landed tree is the merge of the tested head onto the landing base
(``merge_problem``).
``spared`` states which checks without a reuse key the landing's pull request spares it.
``newest_verdict`` gives the verdict on the newest of some commits by the same rule, for the notice of a red base
(``base_verdict``) and for the Measurement.
The shared lookup (``shared_lookup``) compares the shared CI digests with those of the default-branch record. On a
landing it takes them from the plan of the last passed commit's run when the record is gone or belongs to another commit.
Every answer that is missing or unreadable is a counted fallback by reason.

This module does not load ``reuse.py``, which computes on trees and records and takes its lookup types from here.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from revisions import ALL_ZERO, commit_id, git

if TYPE_CHECKING:
    from reuse import Record

HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
TESTED_STATE_VERSION = 1
TESTED_STATE_ARTIFACT = "tested-state"
TESTED_STATE_FILE = "tested-state.json"
PULL_REQUEST_RECORD_ARTIFACT = "pull-request-record"
PULL_REQUEST_RECORD_FILE = "record.json"
PLAN_ARTIFACT = "ci-plan"
PLAN_FILE = "ci-plan.json"
DISPATCH_TITLE = re.compile(r"dependabot-merged ([0-9a-f]{40})")  # the title that the fixed caller gives a dispatch run
VERDICT_JOB = "verdict"
VERDICT_RUN_CONCLUSIONS = ("success", "failure", "timed_out")  # a run with another conclusion reached no verdict
FAILED_JOB_CONCLUSIONS = ("failure", "timed_out", "cancelled")  # a job that reaches its time limit ends cancelled
NAMED_CHECKS = 5  # the most failed checks that a text names
RUNS_PER_PAGE = 30  # a page of 100 runs takes GitHub almost a second longer
JOBS_PER_PAGE = 100
PULL_REQUEST_RUNS_PER_PAGE = 20
LAST_PASSED_REQUESTS = 40  # the most requests that the search for the last passed commit starts
ANSWER_ATTEMPTS = 3
ANSWER_DELAY_SECONDS = 2.0
CASES = ("identical", "behind", "pull-request", "own")
API_TIMEOUT = 20  # seconds per request
FETCH_TIMEOUT = 60  # seconds per fetch of a commit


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
    landed_is_merge: bool = False  # behind: whether the landed tree is the merge of the tested head onto the landing base
    last_passed: LastPassed | None = None  # None when no commit at or before the landing base passed, or none was found
    fallbacks: dict[str, str] = field(default_factory=dict)  # each machine-readable reason to select more, with its detail

    @property
    def landing_base_passed(self) -> bool:
        return self.last_passed is not None and self.last_passed.commit == self.landing_base

    def document(self) -> dict:
        return {"case": self.case, "head": self.head, "landing_base": self.landing_base, "reason": self.reason,
                "pull_request": self.pull_request, "tested_merge": self.tested_merge, "tested_base": self.tested_base,
                "tested_run": self.tested_run, "tested_digests": self.tested_digests, "landed_is_merge": self.landed_is_merge,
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
                  parse_digests(raw.get("tested_digests")), raw.get("landed_is_merge") is True,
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
        except (http.client.HTTPException, OSError) as error:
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
            except (http.client.HTTPException, OSError) as error:
                if isinstance(error, urllib.error.HTTPError):
                    error.close()
                raise ApiError(f"GET {path} failed after its redirect: {error}") from error
        return body

    def text(self, path: str) -> str:
        """A text body; a redirect is followed once without the token."""
        return self.bytes(path).decode("utf-8", errors="replace")


def environment_api() -> Api:
    return Api(os.environ.get("GITHUB_API_URL", "https://api.github.com"), os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN"))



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


def verdict_runs(runs: list[dict], age: Mapping[str, int | tuple[int, int]]) -> list[tuple[str, dict]]:
    """The runs that can have given a verdict on a commit of ``age``, each with that commit. ``age`` is lower for a newer
    commit. The newest commit comes first and, of one commit, the newest run, so the first run with a verdict decides."""
    found = [(commit, run) for run in runs
             if run.get("conclusion") in VERDICT_RUN_CONCLUSIONS and (commit := default_branch_commit(run)) in age]
    return sorted(found, key=lambda item: (age[item[0]], -item[1]["id"]))


def is_verdict_job(job: dict) -> bool:
    return str(job.get("name")).rsplit(" / ", 1)[-1] == VERDICT_JOB


def jobs_verdict(jobs: list[dict]) -> str | None:
    """The conclusion of the verdict job among the jobs of a completed run, or None when it gave no verdict."""
    conclusion = next((job.get("conclusion") for job in jobs if is_verdict_job(job)), None)
    return conclusion if conclusion in ("success", "failure") else None


def run_jobs(api: Api, run_id: int) -> list[dict]:
    """The jobs in the latest attempt of a run."""
    jobs: list[dict] = []
    page = 1
    while True:
        path = f"actions/runs/{run_id}/jobs?per_page={JOBS_PER_PAGE}&page={page}"
        answer, complete = ask(api, path, lambda answer: full_page(answer, "jobs", JOBS_PER_PAGE, page))
        if not complete:
            raise ApiError(f"GET {path} stayed incomplete")
        jobs += listed(answer, "jobs")
        if page * JOBS_PER_PAGE >= total_count(answer):
            return jobs
        page += 1


@dataclass(frozen=True)
class CommitVerdict:
    """The verdict on a commit of the default branch, from its newest run that gave one."""

    commit: str
    run_url: str
    passed: bool
    failed_checks: tuple[str, ...]  # the names of the failed jobs under the verdict, as the run shows them

    @property
    def failed_text(self) -> str:
        if not self.failed_checks:
            return "no job but the verdict"
        named = ", ".join(f"`{name}`" for name in self.failed_checks[:NAMED_CHECKS])
        more = len(self.failed_checks) - NAMED_CHECKS
        return f"{named} and {more} more" if more > 0 else named


def newest_verdict(runs: list[dict], age: Mapping[str, int | tuple[int, int]], jobs_of: Callable[[int], list[dict]]) -> CommitVerdict | None:
    """The verdict on the newest commit of ``age`` that has one, or None. ``jobs_of`` gives the jobs of a run by its id.
    A run that lists no job is an incomplete answer, so nothing is known."""
    for commit, run in verdict_runs(runs, age):
        jobs = jobs_of(run["id"])
        if not jobs:
            return None
        verdict = jobs_verdict(jobs)
        if verdict is not None:
            failed = tuple(str(job.get("name")) for job in jobs if job.get("conclusion") in FAILED_JOB_CONCLUSIONS and not is_verdict_job(job))
            return CommitVerdict(commit, str(run.get("html_url")), verdict == "success", failed)
    return None


def base_verdict(api: Api, workflow: str, branch: str, base: str) -> CommitVerdict | None:
    """The verdict on ``base`` as a commit of ``branch``, the default branch, or None without one or when an answer
    fails. Most bases of another branch have no run here, so an empty list is not asked again."""
    try:
        answer = api.json(f"actions/workflows/{urllib.parse.quote(workflow)}/runs?branch={urllib.parse.quote(branch, safe='')}"
                          f"&head_sha={base}&per_page={RUNS_PER_PAGE}")
        return newest_verdict(listed(answer, "workflow_runs"), {base: 0}, lambda run_id: run_jobs(api, run_id))
    except ApiError:
        return None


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
            for commit, run in verdict_runs(listed(answer, "workflow_runs"), age):
                if commit in red:
                    continue
                if exhausted():
                    return None, fallbacks | limit
                verdict = jobs_verdict(run_jobs(api, run["id"]))
                if verdict == "success":
                    return LastPassed(commit, run["id"]), fallbacks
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
    an active artifact, or ``unreadable: <error>``. Each attempt of a run can leave an artifact of that name: the newest
    one, with the highest id, counts. An empty list is asked again when the run is ``expected`` to have the artifact."""
    answer, _ = ask(api, f"actions/runs/{run_id}/artifacts?name={name}", lambda answer: not expected or bool(listed(answer, "artifacts")))
    artifacts = answer.get("artifacts") if isinstance(answer, dict) else None
    chosen = max(
        (item for item in (artifacts or []) if isinstance(item, dict)
         and item.get("name") == name
         and not item.get("expired")
         and isinstance(item.get("id"), int) and not isinstance(item.get("id"), bool)),
        key=lambda item: item["id"],
        default=None,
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
        found = replace(found, fallbacks=found.fallbacks | {"unpassed-landing-base": f"the landing base {landing} has not passed; {last_passed_text(found)}"})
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


def fetch_problem(root: Path, commit: str) -> str:
    """Why the checkout cannot get ``commit``, or an empty text once it has it. The checkout of a landing holds the head
    of its pull request only while that branch exists, so a missing commit is fetched from ``origin``, again when that
    fails, but not after a fetch that reached its time limit. The fetch writes no ref and leaves no credentials."""
    if commit_id(root, commit) is not None:
        return ""
    problem = ""
    for attempt in range(ANSWER_ATTEMPTS):
        if attempt:
            time.sleep(ANSWER_DELAY_SECONDS)
        try:
            fetched = subprocess.run(["git", "-C", str(root), "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                                      "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", commit],
                                     capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=FETCH_TIMEOUT,
                                     env=os.environ | {"GIT_TERMINAL_PROMPT": "0"})
        except subprocess.TimeoutExpired:
            return f"the fetch took longer than {FETCH_TIMEOUT} seconds"
        if commit_id(root, commit) is not None:
            return ""
        problem = " ".join(fetched.stderr.split()) or f"git fetch exited with {fetched.returncode}"
    return problem


def merge_problem(root: Path, landing: str, head: str, tree: str) -> dict[str, str]:
    """The fallback of a landing of which ``tree`` is not the merge of ``head`` onto ``landing``, or of which that
    cannot be established; empty when it is that merge."""
    unavailable = fetch_problem(root, head)
    if unavailable:
        return {"landing-merge-unknown": f"the tested head {head} could not be fetched, so its merge onto {landing} is unknown: {unavailable}"}
    merged = git(root, "merge-tree", "--write-tree", "--no-messages", landing, head)
    if merged.returncode not in (0, 1):  # 1: the merge has conflicts
        return {"landing-merge-unknown": f"the merge of {head} onto {landing} could not be computed: {merged.stderr.strip()}"}
    if merged.returncode == 1 or merged.stdout.strip() != tree:
        return {"landing-merge-differs": f"the landed tree {tree} is not the merge of the tested head {head} onto {landing}"}
    return {}


def names_head(pull: dict | None) -> bool:
    return (pull is not None and isinstance(pull.get("number"), int) and not isinstance(pull.get("number"), bool)
            and isinstance((pull.get("head") or {}).get("sha"), str))


def pull_request_case(root: Path, api: Api, workflow: str, sha: str, landing: str | None, run_attempt: int) -> Lookup:
    """The case of a pushed commit from its pull request, whose last successful non-edited run of ``workflow`` uploaded
    a structured ``tested-state`` artifact."""
    if run_attempt > 1:
        return Lookup("own", sha, landing, f"attempt {run_attempt} is a re-run, which looks up no pull request")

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
        problem = merge_problem(root, landing, head, pushed_tree.stdout.strip())
        return Lookup("behind", sha, landing, "; ".join([f"pull request #{number} was tested on {base} and landed on {landing}", *problem.values()]),
                      number, **found, landed_is_merge=not problem, fallbacks=problem)
    return fallback_result(f"the tree of {sha} differs from the tested tree of {full}, and its tested base {base} is no earlier commit of the landing base",
                           "tested-tree-differs", tested_merge=full, tested_base=base)


def spared(found: Lookup, *, passed_on_tree: bool, affects: Callable[[str, str], bool], moved_since_passed: bool,
           moved_since_tested: bool) -> str | None:
    """Why a landing does not run a selected check that has no reuse key, or None when the check runs: ``taken-over``
    when its pull request's record holds the check's pass for exactly the landed tree and digests (``passed_on_tree``),
    ``unaffected`` when that pull request was tested on an older base, the landing is exactly the merge of its tested
    head, and its passed run covers the check, because nothing but the pull request's own change can affect it.
    ``affects`` says whether the changes between two commits can affect the check; ``moved_since_passed`` and
    ``moved_since_tested`` whether a digest of the check moved since the last passed commit's run and since the tested
    run."""
    if found.last_passed is None or found.landing_base is None or found.tested_base is None or found.tested_run is None:
        return None
    newer_base = found.tested_base != found.landing_base and affects(found.tested_base, found.landing_base)
    if passed_on_tree and (found.landing_base_passed or not newer_base):
        return "taken-over"
    if found.case != "behind" or not found.landed_is_merge or newer_base or moved_since_tested:
        return None
    if not found.landing_base_passed and (moved_since_passed or affects(found.last_passed.commit, found.landing_base)):
        return None
    return "unaffected"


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
    # On a landing: the checks without a reuse key that its pull request's record holds for exactly the landed tree and
    # these digests, by name with the run that earned the pass, and why that record could not be read.
    passed_on_tree: dict[str, int] = field(default_factory=dict)
    record_fallback: str | None = None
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
                "run": self.run, "commit": self.commit, "fallback": self.fallback,
                "passed_on_tree": self.passed_on_tree, "record_fallback": self.record_fallback}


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
                        fallback if isinstance(fallback, str) and fallback else None,
                        dict(raw.get("passed_on_tree") or {}), raw.get("record_fallback"))


def shared_lookup(digests: dict[str, str], restored: tuple[Record | None, str | None, str], found: Lookup | None = None,
                  api: Api | None = None) -> SharedLookup:
    """Compare ``digests`` with the shared CI digests of the default-branch record, ``restored`` as
    ``reuse.read_default_record`` gives it. On a landing (``found``) they must be those of the last passed commit: when
    the record is gone or belongs to another commit, ``api`` reads them from the plan of that commit's run. Without
    readable digests ``previous`` is None with a fallback reason, so selection runs more."""
    record, fallback, detail = restored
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
