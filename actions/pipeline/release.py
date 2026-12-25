#!/usr/bin/env python3
"""Decide whether a run of the release workflow publishes a release, and publish it.

    python3 release.py preflight --ref REF --sha SHA [--schemas DIR] [--repository OWNER/NAME] [--api-url URL] [--github-output FILE] [--summary FILE]
    python3 release.py plan      --ref REF [--root DIR] [--schemas DIR] [--default-branch NAME] [--repository OWNER/NAME] [--api-url URL] [--github-output FILE] [--summary FILE]
    python3 release.py publish   --plan FILE --files DIR [--repository OWNER/NAME] [--api-url URL] [--summary FILE]

``plan`` reads ``.github/ci-config.yml`` of the checkout, which holds the tagged commit, and decides for the part
``github-release`` whether the run publishes. It publishes nothing and passes when the run is not for a tag, when the
repository has no configuration file or does not state the part, and when the tag matches none of the patterns of
``tags``. For a matching tag it reads the allowed-signers file from the default branch as the checkout holds it,
``origin/<default branch>``, and verifies the tag's SSH signature against it with ``git verify-tag``. A tag that is not
annotated, carries no signature or carries one that no allowed key made fails the command, as does a configuration
file that does not match its schema; the summary says why.

The output ``plan`` is one JSON document with the part under ``parts``: ``run`` and ``reason``, and for a run that
creates a release ``tag``, ``commit`` (the commit that the verified tag names, which the later jobs check out), ``title``,
``config``, ``script`` (the hook, empty without one), ``notes`` (the file of the release notes, empty without one), ``runner``, ``setups`` (the tool and the version of each named
setup, in the listed order), ``files`` (the files to publish, one per line) and ``earlier-tags`` (the tags that match a
pattern of ``tags`` and name a reachable commit, nearest first). The single-release form excludes tags on the
released commit itself. A named kind selects its package and publication settings and restricts ``earlier-tags``
to its notes base kind.

``notes`` of the part names a tracked file whose content becomes the release notes, the body of the release. ``plan``
fails when the commit that the verified tag names holds no such file, or one that is not UTF-8 text of at most
125000 characters, and ``publish`` reads the file from GitHub at that commit, so a script of the repository cannot
change it.

Without ``notes`` the body is the list of merged pull requests that GitHub generates for the tag
(``releases/generate-notes`` with ``target_commitish`` the verified commit), filtered. The list starts at the previous
release: the first tag of ``earlier-tags`` that has a published release, which the request names as
``previous_tag_name``. For a named kind, a release with no eligible base needs tracked ``notes``. The single-release
form sends no ``previous_tag_name`` when no earlier release qualifies. The filter reads each change line from its end. A line goes
when its title has the type ``docs``, ``style``, ``refactor``, ``test``, ``build``, ``ci`` or ``chore`` without ``!``,
in any case and with or without a scope, or when every author is a bot, a login that ends in ``[bot]``; every other
line stays. A line keeps "by" only for its external contributors, the authors that are not the repository owner as
GitHub reports it, not a bot and not ``Copilot``. "New Contributors" keeps the lines of external contributors, and a
heading without lines goes, a category heading of the repository's ``.github/release.yml`` included. A line that does
not have the shape of a change line stays as it is. Without a change line the body is the sentence "No user-facing
changes are listed for this release." and the line "Full Changelog", which is always the last line. A body of more than
125000 characters loses change lines from the end of the list until it fits, and says so in one sentence above "Full
Changelog".

``publish`` reads that document from a file and publishes the release through the GitHub API with ``GITHUB_TOKEN``: it
creates a draft for the tag, uploads each file of ``files`` from the folder under its file name, and then publishes the
draft according to its flags or leaves a configured draft in place. An opted-in successor can remove the nearest
older release of the same kind that this part published after GitHub confirms the successor and its assets. It
deletes by release ID and never writes a tag ref. It fails before publication when a file is missing or a release of the tag exists, and before it creates
anything when a request for the release notes, the previous release or the owner fails or GitHub answers without a
body. It reads the tag from
GitHub again twice: right before it creates the draft, and right before the request that publishes the draft, after
the uploads. A tag that no longer names ``commit``, the commit whose signature ``plan`` verified, or that no longer
exists, fails the command and publishes nothing; at the second reading the command also deletes the draft.

The exit code is 0 when the command passed, 1 when it failed and 2 when an input cannot be read.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterator, TypeGuard

PART_FOLDER = Path(__file__).resolve().parent
sys.path.insert(0, str(PART_FOLDER))
import plan  # noqa: E402
from local_submission import SubmissionError, VERIFICATION_RECORD, expected_assets, sha256, validate_submission  # noqa: E402

PART = "github-release"
NEXUS_PART = "nexus-release"
TAG_PREFIX = "refs/tags/"
DEFAULT_RUNNER = "ubuntu-26.04"
VERDICT_CHECK = "ci / verdict"
GITHUB_ACTIONS_APP_ID = 15368
RELEASE_MARKER = "<!-- shared-workflows.github-release.v1:{} -->"
RELEASE_MARKER_LENGTH = len(RELEASE_MARKER.format("0" * 64)) + 2
RELEASE_MARKER_END = re.compile(r"\n\n" + re.escape(RELEASE_MARKER).replace(r"\{\}", r"[0-9a-f]{64}") + r"\Z")
API_TIMEOUT = 60
NOTES_LIMIT = 125000  # the characters that GitHub accepts as the body of a release
TAG_DEPTH = 8  # how many tag objects a tag may chain before it names its commit
RELEASES_PAGE = 100  # the releases that one request lists, the most that GitHub gives
HIDDEN_TYPES = frozenset({"docs", "style", "refactor", "test", "build", "ci", "chore"})
NO_CHANGES = "No user-facing changes are listed for this release."
FULL_CHANGELOG = "**Full Changelog**"
CONTRIBUTORS_HEADING = "## New Contributors"
LOGIN = r"@[^\s,]+"
# A change line as GitHub generates it, read from its end: the greedy title leaves the authors and the address of the last
# " by ... in <address>", so a title that holds such words itself stays whole.
CHANGE_LINE = re.compile(rf"\* (?P<title>.+) by (?P<authors>{LOGIN}(?:(?:, and |, | and | with ){LOGIN})*) in (?P<address>\S+)")
CONTRIBUTOR_LINE = re.compile(rf"\* (?P<login>{LOGIN}) made their first contribution in (?P<address>\S+)")
COMMIT_TYPE = re.compile(r"(?P<type>[A-Za-z]+)(?:\([^()]*\))?(?P<breaking>!)?:")


class ReleaseError(Exception):
    """The run cannot publish and fails; the message says why."""


class PostPublicationError(ReleaseError):
    """GitHub accepted publication, but confirming it or cleaning up the previous release failed."""


class NoRelease(Exception):
    """The outcome "no release for this ref": the run publishes nothing and passes; the message says why."""


# --- the plan -------------------------------------------------------------------------------------------------------


def release_parts(root: Path, schemas: Path) -> tuple[dict, plan.SchemaVersion]:
    """The configured parts of the checkout when ``github-release`` is switched on, with the schema version."""
    path = root / plan.CONFIGURATION
    if not path.is_file():
        raise NoRelease(f"`{plan.CONFIGURATION}` does not exist")
    try:
        configuration, version = plan.checked_configuration(path.read_text(encoding="utf-8"), plan.schema_versions(schemas))
    except plan.PlanError as error:
        raise ReleaseError(f"`{plan.CONFIGURATION}` cannot be used:\n" + "\n".join(f"- {line}" for line in str(error).splitlines())) from error
    parts = plan.stated_parts(configuration)
    if PART not in parts:
        raise NoRelease(f"`{plan.CONFIGURATION}` does not switch the part `{PART}` on")
    return parts, version


def release_configuration(root: Path, schemas: Path) -> tuple[dict, plan.SchemaVersion]:
    """The values of the part in the configuration file of the checkout, with the schema version that the file matches."""
    parts, version = release_parts(root, schemas)
    return parts[PART], version


def select_nexus_target(parts: dict, selected: ReleaseKind, *, named: bool) -> tuple[str, dict] | None:
    """The configured Nexus Mods ``(mod-id, target)`` for the matched release, or None when none applies."""
    if NEXUS_PART not in parts or selected.values.get("draft", False):
        return None
    nexus = parts[NEXUS_PART]
    if not named:
        return nexus["mod-id"], nexus["targets"][0]
    kind_name = selected.values["name"]
    target = next((item for item in nexus["targets"] if item.get("release-kind") == kind_name), None)
    return (nexus["mod-id"], target) if target is not None else None


def nexus_plan(parts: dict, selected: ReleaseKind, tag: str, commit: str, *, named: bool) -> dict:
    """The ``nexus-release`` decision for the selected release."""
    if selected.values.get("draft", False):
        return {"run": False, "reason": f"the release kind `{display_name(selected.values['name'])}` is a draft"}
    matched = select_nexus_target(parts, selected, named=named)
    if matched is None:
        if NEXUS_PART not in parts:
            return {"run": False, "reason": f"`{plan.CONFIGURATION}` does not switch the part `{NEXUS_PART}` on"}
        return {"run": False, "reason": f"the release kind `{display_name(selected.values['name'])}` is not configured in `{NEXUS_PART}`"}
    mod_id, target = matched
    resolved = {
        "file-id": target["file-id"],
        "asset": target["asset"],
        "category": target.get("category", "main"),
        "archive-previous": bool(target.get("archive-previous", False)),
        "update-mod-version": bool(target.get("update-mod-version", False)),
        "display-name": target.get("display-name", target["asset"]),
        **({"description": target["description"]} if "description" in target else {}),
        **({"release-kind": selected.values["name"]} if named else {}),
    }
    return {
        "run": True,
        "reason": f"the published asset `{target['asset']}` uploads to Nexus Mods mod `{mod_id}` file `{target['file-id']}`",
        "tag": tag,
        "commit": commit,
        "mod-id": mod_id,
        "target": resolved,
    }


def display_name(value: str) -> str:
    """Show a configured name on one line, even if it contains control characters."""
    return json.dumps(value, ensure_ascii=False)[1:-1]


def quoted(items: list[str]) -> str:
    return plan.and_list([f"`{item}`" for item in items])


@dataclass(frozen=True)
class ReleaseKind:
    values: dict
    patterns: list[re.Pattern]

    def matching_pattern(self, tag: str) -> str | None:
        return next((pattern for pattern, expression in zip(self.values["tags"], self.patterns) if expression.fullmatch(tag)), None)


def select_kind(values: dict, tag: str) -> tuple[ReleaseKind, list[ReleaseKind]]:
    """Select one kind, or the single-release configuration, using the same rules before and after checkout."""
    kinds = [ReleaseKind(kind, [plan.pattern_expression(pattern) for pattern in kind["tags"]])
             for kind in values.get("release-kinds", [values])]
    matches = [kind for kind in kinds if kind.matching_pattern(tag)]
    if not matches:
        patterns = [pattern for kind in kinds for pattern in kind.values["tags"]]
        raise NoRelease(f"the tag `{tag}` matches none of the configured patterns {quoted(patterns)}")
    if len(matches) > 1:
        names = quoted([display_name(kind.values["name"]) for kind in matches])
        raise ReleaseError(f"the tag `{tag}` matches more than one release kind: {names}.")
    return matches[0], kinds


def preflight_match(schemas: Path, ref: str, sha: str, repository: str, api_url: str, token: str | None, *, manual: bool = False) -> str:
    """Decide before cloning whether ``ref`` matches a configured release part; returns the matching tag name,
    raises NoRelease when nothing is published and ReleaseError when the configuration cannot be read or used."""
    if not ref.startswith(TAG_PREFIX) or len(ref) == len(TAG_PREFIX):
        raise NoRelease("the run is not for a tag")
    tag = ref.removeprefix(TAG_PREFIX)
    if not repository or not sha:
        raise ReleaseError("the repository or commit SHA is not set, so the configuration file cannot be read before cloning.")
    repository_url = f"{api_url.rstrip('/')}/repos/{repository}"
    what = f"reading `{plan.CONFIGURATION}` at `{sha}`"
    try:
        status, document = request("GET", f"{repository_url}/contents/{urllib.parse.quote(plan.CONFIGURATION, safe='/')}?{urllib.parse.urlencode({'ref': sha})}", token)
    except ReleaseError as error:
        raise ReleaseError(f"{what} failed: {error}.") from error
    if status == 404:
        raise NoRelease(f"`{plan.CONFIGURATION}` does not exist")
    if not isinstance(document, dict) or document.get("type") != "file" or document.get("encoding") != "base64" or not isinstance(document.get("content"), str):
        raise ReleaseError(f"{what} failed: GitHub's answer holds no content of a file.")
    try:
        text = base64.b64decode(document["content"], validate=False).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as error:
        raise ReleaseError(f"{what} failed: `{plan.CONFIGURATION}` is not valid UTF-8.") from error
    try:
        configuration, _ = plan.checked_configuration(text, plan.schema_versions(schemas))
    except plan.PlanError as error:
        raise ReleaseError(f"`{plan.CONFIGURATION}` cannot be used:\n" + "\n".join(f"- {line}" for line in str(error).splitlines())) from error
    parts = plan.stated_parts(configuration)
    if PART not in parts:
        raise NoRelease(f"`{plan.CONFIGURATION}` does not switch the part `{PART}` on")
    selected, _ = select_kind(parts[PART], tag)
    named = "release-kinds" in parts[PART]
    has_nexus = select_nexus_target(parts, selected, named=named) is not None
    require_release_event(selected.values, tag, manual, has_nexus_target=has_nexus)
    return tag


def require_release_event(values: dict, tag: str, manual: bool, *, has_nexus_target: bool = False) -> None:
    if "local-build" in values and not manual:
        raise NoRelease(f"the local-build kind `{display_name(values['name'])}` requires a manual dispatch")
    if manual and "local-build" not in values and not has_nexus_target:
        raise ReleaseError(f"the selected tag `{tag}` does not match a local-build release kind or a `{NEXUS_PART}` target.")


def dispatch_ref(ref: str, default_branch: str, dispatch_tag: str) -> str:
    if not dispatch_tag:
        return ref
    if ref != f"refs/heads/{default_branch}":
        raise ReleaseError("start a manual release dispatch on the protected default branch.")
    if dispatch_tag.startswith("refs/") or any(character.isspace() for character in dispatch_tag):
        raise ReleaseError("enter the tag name without the refs/tags/ prefix.")
    return TAG_PREFIX + dispatch_tag


def dispatch_commit(repository_url: str, tag: str, token: str | None) -> str:
    what = f"resolving the selected tag `{tag}`"
    ref = step(what, "GET", f"{repository_url}/git/ref/tags/{urllib.parse.quote(tag, safe='/')}", token)
    target = ref.get("object") if isinstance(ref, dict) else None
    for depth in range(TAG_DEPTH + 1):
        if not isinstance(target, dict) or not isinstance(target.get("sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", target["sha"]):
            break
        if target.get("type") == "commit" and depth:
            return target["sha"]
        if target.get("type") != "tag" or depth == TAG_DEPTH:
            break
        tagged = step(what, "GET", f"{repository_url}/git/tags/{target['sha']}", token)
        if depth == 0 and (not isinstance(tagged, dict) or tagged.get("tag") != tag):
            raise ReleaseError(f"{what} failed: the tag object names a different tag.")
        target = tagged.get("object") if isinstance(tagged, dict) else None
    raise ReleaseError(f"{what} failed: an annotated tag naming a commit is required.")


def make_plan(root: Path, schemas: Path, ref: str, default_branch: str, repository: str = "", api_url: str = "https://api.github.com",
              token: str | None = None, *, manual: bool = False) -> dict[str, dict]:
    """The decisions for the release workflow parts; NoRelease for a run that is no release and ReleaseError for one that fails."""
    if not ref.startswith(TAG_PREFIX) or len(ref) == len(TAG_PREFIX):
        raise NoRelease("the run is not for a tag")
    tag = ref.removeprefix(TAG_PREFIX)
    parts, version = release_parts(root, schemas)
    settings = parts[PART]
    selected, kinds = select_kind(settings, tag)
    values = selected.values
    local = values.get("local-build")
    named = "release-kinds" in settings
    has_nexus = select_nexus_target(parts, selected, named=named) is not None
    require_release_event(values, tag, manual, has_nexus_target=has_nexus)
    problems = [] if named else value_problems(values)
    if problems:
        raise ReleaseError(f"`{plan.CONFIGURATION}` cannot be used:\n" + "\n".join(f"- {line}" for line in problems))
    if local:
        tag_object, commit = tag_identity(root, tag)
    else:
        tag_object, commit = verified_tag(root, tag, settings["allowed-signers"], default_branch)
    if named:
        tagged_config = plan.git(root, "cat-file", "blob", f"{commit}:{plan.CONFIGURATION}")
        if tagged_config.returncode != 0 or tagged_config.stdout != (root / plan.CONFIGURATION).read_text(encoding="utf-8"):
            raise ReleaseError(f"the checked-out `{plan.CONFIGURATION}` must match the file at the verified commit `{commit}`.")
    if not repository:
        raise ReleaseError(f"the repository is not set, so the verdict `{VERDICT_CHECK}` of commit `{commit}` cannot be checked.")
    repository_url = f"{api_url.rstrip('/')}/repos/{repository}"
    check_verdict(repository_url, commit, token)
    nexus = nexus_plan(parts, selected, tag, commit, named=named)
    if manual and not local:
        try:
            status, published = request("GET", f"{repository_url}/releases/tags/{urllib.parse.quote(tag, safe='')}", token)
        except ReleaseError as error:
            raise ReleaseError(f"looking up the published release of the tag `{tag}` failed: {error}.") from error
        if status == 404 or not isinstance(published, dict) or published.get("draft") is not False:
            raise ReleaseError(f"the tag `{tag}` has no published GitHub release; a manual dispatch for a hosted release only retries `{NEXUS_PART}` after GitHub publication.")
        return {
            PART: {"run": False, "reason": f"the tag `{tag}` is already published on GitHub; manual dispatch retries `{NEXUS_PART}`"},
            NEXUS_PART: nexus,
        }
    if "notes" in values:
        tracked_notes(root, commit, values["notes"])
    if named and not local and "script" not in values:
        check_tracked_assets(root, commit, values["files"])
    history = earlier_tags(root, commit, tag if named else None)
    if named:
        historical = named_history(selected, kinds, history)
    else:
        historical = {"earlier-tags": [record.name for record in history if selected.matching_pattern(record.name)]}
    github = {
        "run": not bool(local),
        "reason": f"the tag `{tag}` matches `{selected.matching_pattern(tag)}` "
                  + ("and was selected by manual dispatch" if local else "and carries a valid signature of an allowed key"),
        "tag": tag,
        "tag-object": tag_object,
        "commit": commit,
        "title": values.get("title", "{tag}").replace("{tag}", tag).replace("{version}", tag.removeprefix("v")),
        "config": values,
        "script": values.get("script", ""),
        "notes": values.get("notes", ""),
        "runner": values.get("runner-label", DEFAULT_RUNNER),
        "setups": [version.setups[setup] for setup in values.get("setups", [])],
        "files": "\n".join((local or values)["files"]),
        **({"local-build": True, "verifier": local.get("verifier", "")} if local else {}),
        **historical,
    }
    return {PART: github, NEXUS_PART: nexus}


@dataclass(frozen=True)
class EarlierTag:
    name: str
    commit: str
    tag_object: str
    older: bool


def earlier_tags(root: Path, commit: str, release_tag: str | None) -> list[EarlierTag]:
    """Reachable tags in topological order, newest tag first per commit. For a named release include same-commit
    tags with an earlier date. Only an earlier annotated tag can be a replacement candidate."""
    logged = plan.git(root, "log", "--topo-order", "--decorate=full", "--decorate-refs=refs/tags/", "--format=%H%x00%D", commit)
    created = plan.git(root, "for-each-ref", "--sort=-creatordate",
                       "--format=%(refname:strip=2)%00%(objecttype)%00%(objectname)%00%(creatordate:unix)", "refs/tags/")
    if logged.returncode != 0 or created.returncode != 0:
        raise ReleaseError(f"the tags that the commit `{commit}` reaches cannot be read: {(logged.stderr or created.stderr).strip()}")
    references = {}
    for index, line in enumerate(created.stdout.splitlines()):
        name, object_type, object_id, stamp = line.split("\0")
        references[name] = (index, object_id if object_type == "tag" else "", int(stamp) if stamp else None)
    release_date = references[release_tag][2] if release_tag in references else None
    found = []
    for line in logged.stdout.splitlines():
        held, _, decorations = line.partition("\0")
        if (held == commit and release_tag is None) or not decorations:
            continue
        tags = [name.removeprefix("tag: refs/tags/") for name in decorations.split(", ") if name.startswith("tag: refs/tags/")]
        for tag in sorted((tag for tag in tags if tag in references), key=lambda tag: references[tag][0]):
            _, tag_object, date = references[tag]
            older = release_date is not None and date is not None and date < release_date
            if held != commit or older:
                found.append(EarlierTag(tag, held, tag_object, older))
    return found


def named_history(selected: ReleaseKind, kinds: list[ReleaseKind], history: list[EarlierTag]) -> dict:
    values = selected.values
    base_name = values.get("notes-base", values["name"])
    base = next(kind for kind in kinds if kind.values["name"] == base_name)
    earlier = []
    replacements = []
    retention = []
    for tag in history:
        matching = [kind for kind in kinds if kind.matching_pattern(tag.name)]
        if matching == [base]:
            earlier.append(tag.name)
        if (values.get("replace-previous", False) and matching == [selected] and tag.tag_object and tag.older):
            replacements.append({"tag": tag.name, "tag-object": tag.tag_object, "commit": tag.commit})
        if values.get("keep-releases") and tag.tag_object and tag.older:
            retention.append({"tag": tag.name, "tag-object": tag.tag_object, "commit": tag.commit})
    return {"kind": values["name"], "draft": values.get("draft", False), "prerelease": values.get("prerelease", False),
            "latest": values.get("latest", False), "replace-previous": values.get("replace-previous", False),
            "notes-base": base_name, "notes-base-exclude-prereleases": not base.values.get("prerelease", False),
            "earlier-tags": earlier, "replacement-tags": replacements,
            **({"keep-releases": values["keep-releases"], "retention-tags": retention} if "keep-releases" in values else {})}


def check_tracked_assets(root: Path, commit: str, files: list[str]) -> None:
    """Without a script, every named asset must be a regular file of the signed commit."""
    listed = plan.git(root, "--literal-pathspecs", "ls-tree", "-r", "-z", "--full-tree", commit, "--", *files)
    if listed.returncode != 0:
        raise ReleaseError(f"the tracked files at commit `{commit}` cannot be read: {listed.stderr.strip()}")
    regular = {path for entry in listed.stdout.split("\0") for metadata, _, path in [entry.partition("\t")]
               if metadata.startswith(("100644 blob ", "100755 blob "))}
    for path in files:
        if path not in regular:
            raise ReleaseError(f"the file `{path}` is not a tracked regular file of the tagged commit `{commit}`.")


def value_problems(values: dict) -> list[str]:
    """What the schema cannot say about the part's values: a setting of the script's job without a script, a file name
    that two files share, and a path that the later steps cannot read as one line."""
    return [f"{plan.place(problem.path)}: {problem.message}" for problem in plan.release_value_problems(values, ("parts", PART))]


@dataclass(frozen=True)
class SignerPolicy:
    branch: str
    revision: str
    path: str
    contents: str


def signer_policy(root: Path, schemas: Path, default_branch: str, signers: str | None = None,
                  revision: str | None = None) -> SignerPolicy:
    if revision is None:
        result = plan.git(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{default_branch}^{{commit}}")
        if result.returncode != 0:
            raise ReleaseError(f"the checkout holds no default branch `origin/{default_branch}`, whose allowed-signers file decides.")
        revision = result.stdout.strip()
    if signers is None:
        config = plan.git(root, "show", f"{revision}:{plan.CONFIGURATION}")
        if config.returncode != 0:
            raise ReleaseError(f"the default branch policy at `{revision}` holds no `{plan.CONFIGURATION}`.")
        try:
            document, _ = plan.checked_configuration(config.stdout, plan.schema_versions(schemas))
            signers = plan.stated_parts(document)[PART]["allowed-signers"]
        except (plan.PlanError, KeyError) as error:
            raise ReleaseError(f"the default branch policy at `{revision}` does not configure allowed signers.") from error
    shown = plan.git(root, "show", f"{revision}:{signers}")
    if shown.returncode != 0:
        raise ReleaseError(f"the default branch `{default_branch}` holds no file `{signers}` with the keys that may sign a release tag.")
    return SignerPolicy(default_branch, revision, signers, shown.stdout)


def verified_tag(root: Path, tag: str, signers: str, default_branch: str) -> tuple[str, str]:
    tag_object, commit, _ = verify_tag_at(root, tag, signer_policy(root, plan.SCHEMAS, default_branch, signers))
    return tag_object, commit


def tag_identity(root: Path, tag: str) -> tuple[str, str]:
    """Resolve an annotated tag whose header names the requested tag."""
    ref = f"{TAG_PREFIX}{tag}"
    kind = plan.git(root, "cat-file", "-t", ref)
    if kind.returncode != 0:
        raise ReleaseError(f"the checkout holds no tag `{tag}`.")
    if kind.stdout.strip() != "tag":
        raise ReleaseError(f"the tag `{tag}` is not an annotated tag, so it carries no signature.")
    tag_object_result = plan.git(root, "rev-parse", "--verify", "--quiet", ref)
    if tag_object_result.returncode != 0 or not tag_object_result.stdout.strip():
        raise ReleaseError(f"the checkout holds no tag `{tag}`.")
    tag_object = tag_object_result.stdout.strip()
    raw_tag = plan.git(root, "cat-file", "tag", tag_object)
    if raw_tag.returncode != 0:
        raise ReleaseError(f"the tag object `{tag_object}` of tag `{tag}` could not be read.")
    header_tag = None
    for line in raw_tag.stdout.split("\n\n", 1)[0].splitlines():
        if line.startswith("tag "):
            header_tag = line.removeprefix("tag ")
            break
    if header_tag != tag:
        raise ReleaseError(f"the tag object `{tag_object}` names the tag `{header_tag or ''}`, not `{tag}`.")
    commit = plan.git(root, "rev-parse", "--verify", "--quiet", f"{tag_object}^{{commit}}")
    if commit.returncode != 0:
        raise ReleaseError(f"the tag `{tag}` names no commit.")
    return tag_object, commit.stdout.strip()


def verify_tag_at(root: Path, tag: str, policy: SignerPolicy) -> tuple[str, str, str]:
    """Verify the named tag and return its object, peeled commit and SSH key fingerprint."""
    tag_object, commit = tag_identity(root, tag)
    with tempfile.TemporaryDirectory() as directory:
        allowed = Path(directory) / "allowed_signers"
        allowed.write_text(policy.contents, encoding="utf-8", newline="\n")
        verified = plan.git(root, "-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={allowed.as_posix()}", "-c", "gpg.ssh.revocationFile=", "verify-tag", tag_object)
    fingerprint = re.search(r'(?m)^Good "git" signature for .+ with \S+ key (SHA256:[A-Za-z0-9+/]+)\s*$', verified.stderr or "")
    if verified.returncode != 0 or fingerprint is None:
        detail = " ".join(line.strip() for line in (verified.stderr or "").splitlines() if line.strip())
        raise ReleaseError(f"the tag `{tag}` carries no valid signature of a key in `{policy.path}` on the default branch `{policy.branch}`."
                           + (f" Git says: {detail}" if detail else ""))
    return tag_object, commit, fingerprint[1]


def notes_text(data: bytes, path: str, commit: str) -> str:
    """The release notes that the file holds; a ReleaseError when GitHub cannot take them as the body of a release."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ReleaseError(f"the file `{path}` of the release notes at commit `{commit}` is not UTF-8 text.") from error
    if len(text) > NOTES_LIMIT:
        raise ReleaseError(f"the file `{path}` of the release notes at commit `{commit}` holds {len(text)} characters; a release takes at most {NOTES_LIMIT}.")
    return text


def tracked_notes(root: Path, commit: str, path: str) -> str:
    """The release notes in the tracked file of the commit; a ReleaseError when the commit holds no such file."""
    shown = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{commit}:{path}"], capture_output=True, check=False)
    if shown.returncode != 0:
        raise ReleaseError(f"parts.{PART}.notes: the commit `{commit}` that the tag names holds no file `{path}`; the release notes are a tracked file of that commit.")
    return notes_text(shown.stdout, path, commit)


def append(path: str | None, text: str) -> None:
    plan.append(path, text)


def run_preflight(options: argparse.Namespace) -> int:
    title = "## Release"
    selected = options.dispatch_tag if options.event_name == "workflow_dispatch" else ""
    try:
        token = os.environ.get("GITHUB_TOKEN")
        ref = dispatch_ref(options.ref, options.default_branch, selected)
        sha = options.sha
        if selected:
            repository_url = f"{options.api_url.rstrip('/')}/repos/{options.repository}"
            sha = dispatch_commit(repository_url, selected, token)
        tag = preflight_match(Path(options.schemas), ref, sha, options.repository, options.api_url, token, manual=bool(selected))
    except NoRelease as no_release:
        if selected:
            print(f"The release failed: {no_release}.")
            append(options.summary, f"{title}\n\n**Failed.** Nothing is published: {no_release}.\n")
            return 1
        print(f"Nothing is published: {no_release}.")
        empty_plan = {"parts": {PART: {"run": False, "reason": str(no_release)}, NEXUS_PART: {"run": False, "reason": str(no_release)}}}
        append(options.github_output, "match=false\nplan=" + json.dumps(empty_plan, separators=(",", ":")) + "\n")
        append(options.summary, f"{title}\n\nNothing is published: {no_release}.\n")
        return 0
    except ReleaseError as error:
        print(f"The release failed: {error}")
        append(options.summary, f"{title}\n\n**Failed.** Nothing is published: {error}\n")
        return 1
    except plan.SchemaError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 2
    print(f"The tag {tag} matches the release configuration.")
    append(options.github_output, "match=true\n" + (f"checkout={sha}\n" if selected else ""))
    return 0


def run_plan(options: argparse.Namespace) -> int:
    title = "## Release"
    selected = options.dispatch_tag if options.event_name == "workflow_dispatch" else ""
    try:
        ref = dispatch_ref(options.ref, options.default_branch, selected)
        decisions = make_plan(Path(options.root), Path(options.schemas), ref, options.default_branch,
                              options.repository, options.api_url, os.environ.get("GITHUB_TOKEN"),
                              manual=bool(selected))
    except NoRelease as no_release:
        if selected:
            print(f"The release failed: {no_release}.")
            append(options.summary, f"{title}\n\n**Failed.** Nothing is published: {no_release}.\n")
            return 1
        print(f"Nothing is published: {no_release}.")
        empty_plan = {"parts": {PART: {"run": False, "reason": str(no_release)}, NEXUS_PART: {"run": False, "reason": str(no_release)}}}
        append(options.github_output, "plan=" + json.dumps(empty_plan, separators=(",", ":")) + "\n")
        append(options.summary, f"{title}\n\nNothing is published: {no_release}.\n")
        return 0
    except ReleaseError as error:
        print(f"The release failed: {error}")
        append(options.summary, f"{title}\n\n**Failed.** Nothing is published: {error}\n")
        return 1
    except plan.SchemaError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 2
    decision = decisions[PART]
    nexus = decisions[NEXUS_PART]
    append(options.github_output, "plan=" + json.dumps({"parts": decisions}, separators=(",", ":")) + "\n")
    if not decision.get("run") and not decision.get("local-build") and nexus.get("run"):
        print(f"The tag {nexus['tag']} is already published on GitHub; retrying {NEXUS_PART}.")
        lines = [title, "", f"The tag `{nexus['tag']}` is already published on GitHub at commit `{nexus['commit']}`; retrying `{NEXUS_PART}`: {nexus['reason']}."]
        append(options.summary, "\n".join(lines) + "\n")
        return 0
    print(f"The tag {decision['tag']} is released at commit {decision['commit']}.")
    if decision.get("local-build"):
        build = "The release uses the signed local-build submission in the staged draft."
    elif decision["script"]:
        build = f"The script `{decision['script']}` writes the files on `{decision['runner']}`."
    else:
        build = "The files are tracked files of the tagged commit."
    lines = [title, "", f"The tag `{decision['tag']}` is released at commit `{decision['commit']}`: {decision['reason']}.", "",
             build, "", *[f"- `{path}`" for path in decision["files"].splitlines()],
             *(["", f"The release notes are the file `{decision['notes']}` of the tagged commit."] if decision["notes"] else []),
             *(["", f"After GitHub publication, `{NEXUS_PART}` runs: {nexus['reason']}."] if nexus.get("run") else [])]
    append(options.summary, "\n".join(lines) + "\n")
    return 0


# --- the release ----------------------------------------------------------------------------------------------------


def request(method: str, url: str, token: str | None, body: bytes | None = None, content_type: str = "application/json") -> tuple[int, object]:
    """The status and the document of one request to GitHub; a 404 is an answer, any other failure a ReleaseError."""
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = content_type
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers, method=method), timeout=API_TIMEOUT) as response:  # noqa: S310 - the API host of the run
            return response.status, json.loads(response.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return 404, None
        raise ReleaseError(f"HTTP {error.code}") from error
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise ReleaseError(str(getattr(error, "reason", error))) from error


def step(what: str, method: str, url: str, token: str | None, body: bytes | None = None, content_type: str = "application/json") -> object:
    """The document of a request that must succeed; a ReleaseError names the step that failed."""
    try:
        status, document = request(method, url, token, body, content_type)
    except ReleaseError as error:
        raise ReleaseError(f"{what} failed: {error}.") from error
    if status == 404:
        raise ReleaseError(f"{what} failed: HTTP 404.")
    return document


def check_verdict(repository_url: str, commit: str, token: str | None, *, require_actions: bool = False) -> dict:
    """Fail unless ``commit`` has a completed, passed ``ci / verdict`` check run from GitHub Actions."""
    what = f"reading the verdict `{VERDICT_CHECK}` of commit `{commit}`"
    query = urllib.parse.urlencode({"check_name": VERDICT_CHECK, "per_page": 100})
    document = step(what, "GET", f"{repository_url}/commits/{commit}/check-runs?{query}", token)
    runs = document.get("check_runs") if isinstance(document, dict) else None
    if not isinstance(runs, list):
        raise ReleaseError(f"{what} failed: GitHub's answer holds no check runs.")
    matching = [item for item in runs if isinstance(item, dict) and item.get("name") == VERDICT_CHECK
                and (item["app"].get("id") == GITHUB_ACTIONS_APP_ID if isinstance(item.get("app"), dict) else not require_actions)]
    run = max(matching, key=lambda item: item.get("id", 0), default=None)
    if run is None:
        raise ReleaseError(f"the commit `{commit}` has no completed `{VERDICT_CHECK}` check run.")
    if run.get("status") != "completed":
        raise ReleaseError(f"the `{VERDICT_CHECK}` check run of commit `{commit}` has not completed ({run.get('status')}).")
    if run.get("conclusion") != "success":
        raise ReleaseError(f"the `{VERDICT_CHECK}` check run of commit `{commit}` concluded `{run.get('conclusion')}`, not `success`.")
    return run


def local_verdict(repository_url: str, commit: str, token: str | None) -> dict:
    check = check_verdict(repository_url, commit, token, require_actions=True)
    url = urllib.parse.urlsplit(str(check.get("details_url", "")))
    repository = repository_url.rsplit("/repos/", 1)[1]
    match = re.fullmatch(rf"/{re.escape(repository)}/actions/runs/([0-9]+)/job/([0-9]+)/?", url.path, flags=re.IGNORECASE)
    if not match or url.scheme != "https" or url.netloc != "github.com" or type(check.get("id")) is not int or check.get("head_sha") != commit:
        raise ReleaseError(f"GitHub did not identify the Actions run of the passing verdict for `{commit}`.")
    return {"run-id": int(match[1]), "job-id": int(match[2]), "check-id": check["id"],
            "check": VERDICT_CHECK, "conclusion": "success", "url": url.geturl()}


def check_tag(repository_url: str, tag: str, tag_object: str, commit: str, token: str | None) -> None:
    """Fail unless ``refs/tags/<tag>`` still names the verified tag object, whose header names ``tag`` and which peels
    to ``commit``."""
    what = f"reading the tag `{tag}`"
    verified = f"the commit `{commit}` whose signature was verified"
    again = "A run for the tag as it is now verifies its signature again."
    try:
        status, document = request("GET", f"{repository_url}/git/ref/tags/{urllib.parse.quote(tag, safe='/')}", token)
    except ReleaseError as error:
        raise ReleaseError(f"{what} failed: {error}.") from error
    if status == 404:
        raise ReleaseError(f"the tag `{tag}` no longer exists; it named {verified}. {again}")
    ref_obj = document.get("object") if isinstance(document, dict) else None
    if not isinstance(ref_obj, dict) or not isinstance(ref_obj.get("sha"), str) or ref_obj.get("type") not in ("commit", "tag"):
        raise ReleaseError(f"{what} failed: GitHub's answer names no commit.")
    if ref_obj["type"] != "tag" or ref_obj["sha"] != tag_object:
        raise ReleaseError(f"the tag `{tag}` moved after its signature was verified: it names {ref_obj['type']} `{ref_obj['sha']}`, "
                           f"not the verified tag object `{tag_object}`. {again}")
    tag_doc = step(what, "GET", f"{repository_url}/git/tags/{tag_object}", token)
    if not isinstance(tag_doc, dict):
        raise ReleaseError(f"{what} failed: GitHub's answer names no commit.")
    if tag_doc.get("tag") != tag:
        raise ReleaseError(f"the tag object `{tag_object}` names the tag `{tag_doc.get('tag') or ''}`, not `{tag}`. {again}")
    current: object = tag_doc
    for _ in range(TAG_DEPTH):
        target = current.get("object") if isinstance(current, dict) else None
        if not isinstance(target, dict) or not isinstance(target.get("sha"), str) or target.get("type") not in ("commit", "tag"):
            break
        if target["type"] == "commit":
            if target["sha"] != commit:
                raise ReleaseError(f"the tag `{tag}` moved after its signature was verified: it names the commit `{target['sha']}`, not {verified}. {again}")
            return
        current = step(what, "GET", f"{repository_url}/git/tags/{target['sha']}", token)
    raise ReleaseError(f"{what} failed: GitHub's answer names no commit.")


def published_notes(repository_url: str, commit: str, path: str, token: str | None) -> str:
    """The release notes in the file that the repository holds at the commit, read from GitHub."""
    what = f"reading the release notes `{path}` at commit `{commit}`"
    try:
        status, document = request("GET", f"{repository_url}/contents/{urllib.parse.quote(path, safe='/')}?{urllib.parse.urlencode({'ref': commit})}", token)
    except ReleaseError as error:
        raise ReleaseError(f"{what} failed: {error}.") from error
    if status == 404:
        raise ReleaseError(f"{what} failed: the commit holds no such file.")
    if not isinstance(document, dict) or document.get("type") != "file" or document.get("encoding") != "base64" or not isinstance(document.get("content"), str):
        raise ReleaseError(f"{what} failed: GitHub's answer holds no content of a file.")
    try:
        data = base64.b64decode(document["content"], validate=False)
    except (binascii.Error, ValueError) as error:
        raise ReleaseError(f"{what} failed: GitHub's answer holds no content of a file.") from error
    return notes_text(data, path, commit)


def release_pages(repository_url: str, token: str | None) -> Iterator[list[dict]]:
    what = "reading the releases of the repository"
    page = 1
    while True:
        listed = step(what, "GET", f"{repository_url}/releases?{urllib.parse.urlencode({'per_page': RELEASES_PAGE, 'page': page})}", token)
        if not isinstance(listed, list):
            raise ReleaseError(f"{what} failed: GitHub's answer holds no list of releases.")
        yield [item for item in listed if isinstance(item, dict) and isinstance(item.get("tag_name"), str)]
        if len(listed) < RELEASES_PAGE:
            break
        page += 1


def previous_release(earlier: list[str], pages: Iterator[list[dict]], exclude_prereleases: bool = False) -> str | None:
    """The previous release: the first of the earlier tags, nearest first, that has a published release; None without one."""
    if not earlier:
        return None
    published: set[str] = set()
    for listed in pages:
        published.update(item["tag_name"] for item in listed
                         if item.get("draft") is False and (not exclude_prereleases or item.get("prerelease") is False))
        if earlier[0] in published:
            break
    return next((tag for tag in earlier if tag in published), None)


def repository_owner(repository_url: str, token: str | None) -> str:
    """The login of the owner of the repository, as GitHub reports it."""
    what = "reading the owner of the repository"
    document = step(what, "GET", repository_url, token)
    owner = document.get("owner") if isinstance(document, dict) else None
    if not isinstance(owner, dict) or not isinstance(owner.get("login"), str) or not owner["login"]:
        raise ReleaseError(f"{what} failed: GitHub's answer names no owner.")
    return owner["login"]


def generated_notes(repository_url: str, tag: str, commit: str, previous: str | None, token: str | None) -> str:
    """The list of the merged pull requests that GitHub generates for the tag, from the previous release when there is one."""
    what = f"generating the release notes of the tag `{tag}`"
    request_body = {"tag_name": tag, "target_commitish": commit, **({"previous_tag_name": previous} if previous else {})}
    document = step(what, "POST", f"{repository_url}/releases/generate-notes", token, json.dumps(request_body).encode("utf-8"))
    if not isinstance(document, dict) or not isinstance(document.get("body"), str) or not document["body"].strip():
        raise ReleaseError(f"{what} failed: GitHub's answer holds no body.")
    return document["body"]


def shown_title(title: str) -> bool:
    """Whether a change line with this title stays: a hidden type without a breaking mark goes, any other title stays."""
    typed = COMMIT_TYPE.match(title)
    return not typed or typed["type"].lower() not in HIDDEN_TYPES or bool(typed["breaking"])


def bot(login: str) -> bool:
    """Whether the login is a bot's: one that ends in ``[bot]``."""
    return login.lower().endswith("[bot]")


def external(login: str, owner: str) -> bool:
    """Whether the author is an external contributor: not the owner, not a bot and not Copilot. Logins ignore case."""
    name = login.removeprefix("@").lower()
    return name != owner.lower() and not bot(name) and name != "copilot"


def authors_text(logins: list[str]) -> str:
    return logins[0] if len(logins) == 1 else ", ".join(logins[:-1]) + " and " + logins[-1]


def filtered_entries(body: str, owner: str) -> tuple[list[tuple[str, str]], str | None]:
    """The lines of the generated body after the filter, each with its kind, and the line "Full Changelog"."""
    entries: list[tuple[str, str]] = []
    full_changelog = None
    section = ""
    for line in body.replace("\r\n", "\n").split("\n"):
        if line.startswith(FULL_CHANGELOG):
            full_changelog = line
        elif line.startswith("## "):
            section = line.strip()
            entries.append(("section", line))
        elif line.startswith("### "):
            entries.append(("category", line))
        elif not line.strip():
            entries.append(("blank", ""))
        elif section == CONTRIBUTORS_HEADING and (contributor := CONTRIBUTOR_LINE.fullmatch(line)):
            if external(contributor["login"], owner):
                entries.append(("line", line))
        elif section != CONTRIBUTORS_HEADING and (change := CHANGE_LINE.fullmatch(line)):
            logins = re.findall(LOGIN, change["authors"])
            if all(bot(login) for login in logins) or not shown_title(change["title"]):
                continue
            kept = [login for login in logins if external(login, owner)]
            entries.append(("change", f"* {change['title']}" + (f" by {authors_text(kept)}" if kept else "") + f" in {change['address']}"))
        else:
            entries.append(("line", line))
    return entries, full_changelog


def rendered(entries: list[tuple[str, str]], full_changelog: str | None, shown: int, notice: str | None) -> str:
    """The body with the first ``shown`` change lines, without the headings that hold no line, and with the sentence
    that the list is shortened and the line "Full Changelog" at the end."""
    kept: list[tuple[str, str]] = []
    changes = 0
    for kind, text in entries:
        if kind == "change":
            changes += 1
            if changes > shown:
                continue
        kept.append((kind, text))
    # A heading goes when no line stands under it before the next heading of its level or a higher one.
    lines: list[str] = []
    for index, (kind, text) in enumerate(kept):
        if kind in ("section", "category"):
            ends = ("section",) if kind == "section" else ("section", "category")
            holds_line = False
            for next_kind, _ in kept[index + 1:]:
                if next_kind in ends or next_kind in ("line", "change"):
                    holds_line = next_kind in ("line", "change")
                    break
            if not holds_line:
                continue
        lines.append(text)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n")
    tail = [part for part in (notice, full_changelog) if part]
    return "\n\n".join(part for part in (text, *tail) if part)


def release_body(generated: str, owner: str, limit: int = NOTES_LIMIT) -> str:
    """The body of the release from the list that GitHub generated: the filtered lines, or the sentence that no change is
    listed, shortened from the end of the list to the length that GitHub accepts."""
    entries, full_changelog = filtered_entries(generated, owner)
    total = sum(kind == "change" for kind, _ in entries)
    if total == 0:
        return "\n\n".join(part for part in (NO_CHANGES, full_changelog) if part)
    body = rendered(entries, full_changelog, total, None)
    if len(body) <= limit:
        return body

    def shortened(shown: int) -> str:
        sentence = f"The list is shortened to its first {shown} of {total} changes to fit the length that GitHub accepts for a release."
        return rendered(entries, full_changelog, shown, sentence)

    low, high = 0, total - 1  # the most change lines that fit lies in [low, high]
    while low < high:
        middle = (low + high + 1) // 2
        if len(shortened(middle)) <= limit:
            low = middle
        else:
            high = middle - 1
    if low == 0:
        raise ReleaseError(f"the release notes that GitHub generated do not fit the {limit} characters of a release, not even with one change line.")
    return shortened(low)


def delete_draft(draft_url: str, token: str | None, verify_draft: bool = False) -> str:
    """Delete the draft of a release that must not be published, with its uploaded files; the sentence that says what became of it."""
    try:
        if verify_draft:
            status, current = request("GET", draft_url, token)
            if status == 404:
                return "The draft of the release no longer exists."
            if not isinstance(current, dict) or current.get("draft") is not True:
                return "The release is no longer a draft. Review it in GitHub."
        status, _ = request("DELETE", draft_url, token)
    except ReleaseError as error:
        return f"The draft of the release could not be deleted ({error}); it is not published, so remove it before this run publishes again."
    if status == 404:
        return "The draft of the release no longer exists."
    return "The draft of the release was deleted."


def release_marker(kind: str, release_id: int, tag: dict) -> str:
    """Bind the publication marker to this kind, this GitHub release and the verified Git tag."""
    identity = json.dumps([kind, release_id, tag["tag"], tag["tag-object"], tag["commit"]])
    return RELEASE_MARKER.format(hashlib.sha256(identity.encode("utf-8")).hexdigest())


def actions_bot(account: object) -> bool:
    return isinstance(account, dict) and account.get("login") == "github-actions[bot]" and account.get("type") == "Bot"


def owned_release(item: object, kind: str, tag: dict) -> TypeGuard[dict]:
    if not isinstance(item, dict) or item.get("draft") is not False or item.get("tag_name") != tag["tag"]:
        return False
    author, release_id, body = item.get("author"), item.get("id"), item.get("body")
    if type(release_id) is not int or not isinstance(body, str) or not body.endswith("\n\n" + release_marker(kind, release_id, tag)):
        return False
    if actions_bot(author):
        return True
    assets = item.get("assets")
    return item.get("immutable") is True and isinstance(assets, list) and any(
        isinstance(asset, dict) and asset.get("name") == VERIFICATION_RECORD and asset.get("state") == "uploaded"
        and actions_bot(asset.get("uploader")) for asset in assets
    )


def confirm_release(document: object, release_id: int, tag: str, draft: bool, prerelease: bool, assets: set[int]) -> None:
    held = document.get("assets") if isinstance(document, dict) else None
    uploaded = {asset["id"] for asset in held if isinstance(asset, dict) and type(asset.get("id")) is int
                and asset.get("state") == "uploaded"} if isinstance(held, list) else set()
    if (not isinstance(document, dict) or document.get("id") != release_id or document.get("tag_name") != tag
            or document.get("draft") is not draft or document.get("prerelease") is not prerelease or not assets.issubset(uploaded)):
        raise ReleaseError(f"GitHub did not confirm the expected release status and all of the uploaded assets for `{tag}` (release {release_id}).")


def previous_replacement(part: dict, listed: list[dict]) -> dict | None:
    by_tag = {item["tag_name"]: item for item in listed if item.get("draft") is False}
    for tag in part["replacement-tags"]:
        previous = by_tag.get(tag["tag"])
        if owned_release(previous, part["kind"], tag):
            return {**tag, "id": previous["id"]}
    return None


def replace_previous_release(part: dict, target: dict | None, repository_url: str, token: str | None, published_id: int) -> str:
    """Remove the selected predecessor. Retrying the same target is safe after deletion."""
    if target is None:
        return ""
    previous_id = target["id"]
    address = f"{repository_url}/releases/{previous_id}"
    what = f"removing the previous release `{target['tag']}` ({previous_id}) after publishing `{part['tag']}` ({published_id})"
    try:
        status, current = request("GET", address, token)
        if status == 404:
            return ""
        if not owned_release(current, part["kind"], target) or current.get("id") != previous_id:
            raise ReleaseError("the previous release changed before it could be removed")
        check_tag(repository_url, target["tag"], target["tag-object"], target["commit"], token)
        status, _ = request("DELETE", address, token)
        if status != 204:
            raise ReleaseError(f"HTTP {status}")
    except ReleaseError as error:
        raise PostPublicationError(f"{what} failed: {error}") from error
    return f"Removed the previous release of the tag `{target['tag']}`."


def retain_releases(part: dict, listed: list[dict], repository_url: str, token: str | None, published_id: int) -> list[str]:
    """Count this publication first and remove only surplus proven predecessors, in release-history order."""
    by_tag = {item["tag_name"]: item for item in listed if item.get("draft") is False}
    remaining = part["keep-releases"] - 1
    removed = []
    for tag in part["retention-tags"]:
        previous = by_tag.get(tag["tag"])
        if not owned_release(previous, part["kind"], tag):
            continue
        release_id = previous["id"]
        url = f"{repository_url}/releases/{release_id}"
        context = f"retaining releases after publishing `{part['tag']}` ({published_id}), checking `{tag['tag']}` ({release_id})"
        try:
            status, current = request("GET", url, token)
            if status == 404:
                continue
            if not owned_release(current, part["kind"], tag) or current["id"] != release_id:
                raise ReleaseError("the predecessor release changed")
            check_tag(repository_url, tag["tag"], tag["tag-object"], tag["commit"], token)
            if remaining:
                remaining -= 1
                continue
            status, _ = request("DELETE", url, token)
            if status != 204:
                raise ReleaseError(f"HTTP {status}")
        except ReleaseError as error:
            previous_results = " ".join(removed)
            raise PostPublicationError(f"{context} failed: {error}. {previous_results}".rstrip()) from error
        removed.append(f"Removed the release of the tag `{tag['tag']}` ({release_id}).")
    return removed


def publication_notes(part: dict, listed: list[dict], body_limit: int, repository_url: str, token: str | None) -> tuple[str, str]:
    tag, kind = part["tag"], part.get("kind")
    if part.get("notes"):
        body = published_notes(repository_url, part["commit"], str(part["notes"]), token)
        source = f"The release notes are the file `{part['notes']}` of the tagged commit."
    else:
        base = part.get("notes-base")
        pages = iter([listed]) if kind else release_pages(repository_url, token)
        previous = previous_release(part.get("earlier-tags", []), pages, part.get("notes-base-exclude-prereleases", False))
        if base and previous is None:
            raise ReleaseError(f"no reachable tag has a published release of the notes base kind `{display_name(base)}`. "
                               "Set `notes` to a tracked release-notes file for the first release.")
        generated = generated_notes(repository_url, tag, part["commit"], previous, token)
        body = release_body(generated, repository_owner(repository_url, token), body_limit)
        source = (f"The list of changes starts after the release of the tag `{previous}`." if previous
                  else "The list of changes names no previous release.")
    if len(body) > body_limit:
        raise ReleaseError(f"the release notes exceed {body_limit} characters, the limit after reserving space for the publication marker.")
    if kind and RELEASE_MARKER_END.search(body.rstrip()):
        raise ReleaseError("the release notes end with a reserved publication marker. Remove that marker before preparing the release.")
    return body, source


def publish(part: dict, files: Path, repository: str, api_url: str, token: str | None) -> tuple[str, list[str], str]:
    """Publish the release of the plan's tag with its files; the address of the release, the names of its files and the
    sentence that says where the body comes from."""
    tag = part["tag"]
    paths = [path for path in str(part["files"]).splitlines() if path]
    collected = {path: files / PurePosixPath(path).name for path in paths}
    for path, held in collected.items():
        if not held.is_file():
            raise ReleaseError(f"the file `{path}` is not among the collected files.")
    repository_url = f"{api_url.rstrip('/')}/repos/{repository}"
    releases = f"{repository_url}/releases"
    kind = part.get("kind")
    draft_only = part.get("draft", False)
    prerelease = part.get("prerelease", False)
    already_exists = f"a release of the tag `{tag}` exists. A release is published once; remove it before this run publishes again."
    try:
        status, _ = request("GET", f"{releases}/tags/{urllib.parse.quote(tag, safe='')}", token)
    except ReleaseError as error:
        raise ReleaseError(f"looking up the release of the tag `{tag}` failed: {error}.") from error
    if status != 404:
        raise ReleaseError(already_exists)
    # The lookup by tag omits drafts. Include them when detecting duplicates for named releases.
    listed = [item for page in release_pages(repository_url, token) for item in page] if kind else []
    if any(item["tag_name"] == tag for item in listed):
        raise ReleaseError(already_exists)
    body_limit = NOTES_LIMIT - (RELEASE_MARKER_LENGTH if kind and not draft_only else 0)
    body, source = publication_notes(part, listed, body_limit, repository_url, token)
    creation = {"tag_name": tag, "name": part.get("title") or tag, "body": body, "draft": True}
    if kind:
        creation.update(prerelease=prerelease, make_latest="false")
    check_verdict(repository_url, part["commit"], token)
    check_tag(repository_url, tag, part["tag-object"], part["commit"], token)
    draft = step(f"creating the release of the tag `{tag}`", "POST", releases, token,
                 json.dumps(creation).encode("utf-8"))
    if not isinstance(draft, dict) or not isinstance(draft.get("upload_url"), str) or type(draft.get("id")) is not int:
        raise ReleaseError(f"creating the release of the tag `{tag}` failed: GitHub's answer names no release.")
    upload, draft_id = draft["upload_url"].split("{", 1)[0], draft["id"]
    kept = "The release stays a draft, which is not published; remove it before this run publishes again."
    assets: set[int] = set()
    try:
        for held in collected.values():
            asset = step(f"uploading `{held.name}`", "POST", f"{upload}?{urllib.parse.urlencode({'name': held.name})}", token, held.read_bytes(), "application/octet-stream")
            if kind:
                if not isinstance(asset, dict) or type(asset.get("id")) is not int or asset["id"] in assets:
                    raise ReleaseError(f"GitHub did not confirm the upload of `{held.name}`.")
                assets.add(asset["id"])
    except ReleaseError as error:
        raise ReleaseError(f"{error} {kept}") from error
    release_url = f"{releases}/{draft_id}"
    if draft_only:
        confirmed = step(f"reading the draft of the tag `{tag}`", "GET", release_url, token)
        confirm_release(confirmed, draft_id, tag, True, prerelease, assets)
    try:
        # The uploads take time: the tag is read once more, right before the request that publishes.
        check_tag(repository_url, tag, part["tag-object"], part["commit"], token)
    except ReleaseError as error:
        raise ReleaseError(f"{error} {delete_draft(release_url, token, verify_draft=bool(kind))}") from error
    names = [held.name for held in collected.values()]
    if draft_only:
        return str(draft.get("html_url") or ""), names, source
    publication: dict[str, bool | str] = {"draft": False}
    if kind:
        publication.update(make_latest="true" if part.get("latest") else "false",
                           body=body + "\n\n" + release_marker(kind, draft_id, part))
    try:
        published = step(f"publishing the release of the tag `{tag}`", "PATCH", release_url, token, json.dumps(publication).encode("utf-8"))
    except ReleaseError as error:
        raise ReleaseError(f"{error} {kept}") from error
    address = published.get("html_url") if isinstance(published, dict) else None
    if kind:
        try:
            confirm_release(published, draft_id, tag, False, prerelease, assets)
        except ReleaseError as error:
            raise PostPublicationError(str(error)) from error
        if part.get("replace-previous"):
            target = previous_replacement(part, listed)
            removed = replace_previous_release(part, target, repository_url, token, draft_id)
            if removed:
                source += " " + removed
        if part.get("keep-releases"):
            source = " ".join([source, *retain_releases(part, listed, repository_url, token, draft_id)])
    return str(address or draft.get("html_url") or ""), names, source


class AssetRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or target.username is not None or target.password is not None:
            raise ReleaseError("GitHub redirected the asset download to an invalid URL.")
        # Downloads can redirect to signed storage URLs. The repository token stays at the API.
        return urllib.request.Request(newurl, headers={"Accept": "application/octet-stream"})  # noqa: S310


def fetch_asset(repository_url: str, asset_id: int, target: Path, token: str | None) -> str:
    url = f"{repository_url}/releases/assets/{asset_id}"
    headers = {"Accept": "application/octet-stream", "X-GitHub-Api-Version": "2022-11-28"}
    query = urllib.request.Request(url, headers=headers)  # noqa: S310
    if token:
        query.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.build_opener(AssetRedirect()).open(query, timeout=API_TIMEOUT) as response, target.open("xb") as output:
            shutil.copyfileobj(response, output)
    except (OSError, ValueError) as error:
        raise ReleaseError(f"downloading `{target.name}` (asset {asset_id}) failed: {error}.") from error
    return sha256(target)


def local_release(part: dict, repository_url: str, token: str | None) -> tuple[dict, list[dict]]:
    listed = [item for page in release_pages(repository_url, token) for item in page]
    matches = [item for item in listed if item.get("tag_name") == part["tag"]]
    if len(matches) != 1 or type(matches[0].get("id")) is not int:
        raise ReleaseError(f"the tag `{part['tag']}` needs exactly one staged draft or completed release. Found {len(matches)}.")
    return read_local_release(part, matches[0]["id"], repository_url, token), listed


def read_local_release(part: dict, release_id: int, repository_url: str, token: str | None) -> dict:
    what = f"reading the release of `{part['tag']}` ({release_id})"
    release = step(what, "GET", f"{repository_url}/releases/{release_id}", token)
    if (not isinstance(release, dict) or release.get("id") != release_id or release.get("tag_name") != part["tag"]
            or type(release.get("draft")) is not bool):
        raise ReleaseError(f"{what} failed: GitHub did not confirm the release identity.")
    return release


def local_assets(release_id: int, repository_url: str, token: str | None) -> dict[str, dict]:
    found: dict[str, dict] = {}
    ids: set[int] = set()
    for page in range(1, sys.maxsize):
        what = f"listing the assets of release {release_id}"
        items = step(what, "GET", f"{repository_url}/releases/{release_id}/assets?per_page=100&page={page}", token)
        if not isinstance(items, list):
            raise ReleaseError(f"{what} failed: GitHub returned no asset list.")
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or type(item.get("id")) is not int:
                raise ReleaseError(f"{what} failed: GitHub returned an asset without an identity.")
            name, asset_id = item["name"], item["id"]
            if name in found or asset_id in ids:
                raise ReleaseError(f"release {release_id} has a duplicate asset `{name}` ({asset_id}).")
            found[name] = item
            ids.add(asset_id)
        if len(items) < 100:
            return found
    raise ReleaseError(f"could not finish listing release {release_id} assets.")


def asset_difference(actual: set[str], expected: set[str], release_id: int) -> None:
    if actual != expected:
        missing = ", ".join(sorted(expected - actual)) or "none"
        extra = ", ".join(sorted(actual - expected)) or "none"
        raise ReleaseError(f"release {release_id} has a different asset set. Missing: {missing}. Extra: {extra}.")


def download_submission(receipt: dict, directory: Path, repository_url: str, token: str | None) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, asset in receipt["files"].items():
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?", name) or type(asset.get("id")) is not int:
            raise ReleaseError("the verification receipt has an invalid asset name or ID.")
        digest = fetch_asset(repository_url, asset["id"], directory / name, token)
        if "sha256" in asset and asset["sha256"] != digest:
            raise ReleaseError(f"the bytes of `{name}` changed after the submission was verified.")
        asset["sha256"] = digest


def current_policy(root: Path, default_branch: str, repository_url: str, token: str | None) -> SignerPolicy:
    policy = signer_policy(root, plan.SCHEMAS, default_branch)
    check_policy_tip(policy, repository_url, token)
    return policy


def check_policy_tip(policy: SignerPolicy, repository_url: str, token: str | None) -> None:
    branch = step("reading the default branch signer policy", "GET",
                  f"{repository_url}/branches/{urllib.parse.quote(policy.branch, safe='')}", token)
    head = branch.get("commit") if isinstance(branch, dict) else None
    if not isinstance(branch, dict) or branch.get("protected") is not True:
        raise ReleaseError(f"the signer policy branch `{policy.branch}` must be protected.")
    if not isinstance(head, dict) or head.get("sha") != policy.revision:
        raise ReleaseError(f"the signer policy on `{policy.branch}` changed during the run. Dispatch again with a fresh checkout.")


def record_identity(part: dict, repository: str, release_id: int) -> dict:
    return {"version": 1, "repository": repository, "kind": part["kind"], "tag": part["tag"],
            "tag-object": part["tag-object"], "commit": part["commit"], "release-id": release_id}


def read_hosted_record(release_id: int, asset: dict, repository_url: str, token: str | None) -> tuple[dict, str]:
    if not actions_bot(asset.get("uploader")) or asset.get("state") != "uploaded":
        raise ReleaseError(f"release {release_id} has no workflow-uploaded `{VERIFICATION_RECORD}`.")
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / VERIFICATION_RECORD
        digest = fetch_asset(repository_url, asset["id"], destination, token)
        try:
            return json.loads(destination.read_text(encoding="utf-8")), digest
        except ValueError as error:
            raise ReleaseError(f"release {release_id} has an invalid `{VERIFICATION_RECORD}`.") from error


def verify_local_submission(part: dict, repository: str, root: Path, default_branch: str, release: dict,
                            assets: dict[str, dict], files: Path, repository_url: str,
                            token: str | None) -> tuple[dict, SignerPolicy, str, tuple[dict, str] | None]:
    config = part["config"]["local-build"]
    release_id = release["id"]
    expected = expected_assets(config)
    record_asset = assets.get(VERIFICATION_RECORD)
    asset_difference(set(assets), expected | ({VERIFICATION_RECORD} if record_asset else set()), release_id)
    if any(assets[name].get("state") != "uploaded" for name in expected):
        raise ReleaseError(f"release {release_id} has a submitted asset whose upload is incomplete.")
    policy = current_policy(root, default_branch, repository_url, token)
    record_digest = None
    record = None
    if not release["draft"]:
        if release.get("immutable") is not True or not owned_release(release, part["kind"], part) or not record_asset:
            raise ReleaseError(f"release {release_id} is public and conflicts with the requested immutable publication.")
        record, record_digest = read_hosted_record(release_id, record_asset, repository_url, token)
        identity = record_identity(part, repository, release_id)
        if not isinstance(record, dict) or any(record.get(key) != value for key, value in identity.items()):
            raise ReleaseError(f"release {release_id} has a conflicting hosted verification record.")
        record_policy = record.get("signer-policy")
        revision = record_policy.get("revision") if isinstance(record_policy, dict) else None
        if (not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision)
                or plan.git(root, "merge-base", "--is-ancestor", revision, policy.revision).returncode != 0):
            raise ReleaseError(f"release {release_id} has no recorded signer policy in the protected default branch history.")
        policy = signer_policy(root, plan.SCHEMAS, default_branch, revision=revision)
    elif record_asset and not actions_bot(record_asset.get("uploader")):
        raise ReleaseError(f"release {release_id} has a `{VERIFICATION_RECORD}` that the workflow did not upload.")
    tag_object, commit, fingerprint = verify_tag_at(root, part["tag"], policy)
    if (tag_object, commit) != (part["tag-object"], part["commit"]):
        raise ReleaseError(f"the tag `{part['tag']}` changed after the release was planned.")
    check_tag(repository_url, part["tag"], tag_object, commit, token)
    receipt = {"release-id": release_id, "files": {name: {"id": assets[name]["id"]} for name in sorted(expected)}}
    download_submission(receipt, files, repository_url, token)
    with tempfile.TemporaryDirectory() as directory:
        signer_list = Path(directory) / "allowed_signers"
        signer_list.write_text(policy.contents, encoding="utf-8", newline="\n")
        try:
            checked = validate_submission(files, config, repository=repository, kind=part["kind"], tag_object=tag_object,
                                          commit=commit, tag_fingerprint=fingerprint, allowed_signers=signer_list)
        except SubmissionError as error:
            raise ReleaseError(str(error)) from error
    if checked != {name: asset["sha256"] for name, asset in receipt["files"].items()}:
        raise ReleaseError(f"the verified files of release {release_id} differ from the downloaded assets.")
    if record is not None and (record.get("files") != checked or record["signer-policy"] != policy_identity(policy, fingerprint)):
        raise ReleaseError(f"the hosted verification record for release {release_id} differs from the approved submission or signer.")
    return receipt, policy, fingerprint, (record, record_digest) if record is not None and record_digest is not None else None


def policy_identity(policy: SignerPolicy, fingerprint: str) -> dict:
    return {"revision": policy.revision, "path": policy.path, "fingerprint": fingerprint}


def confirm_local_assets(release_id: int, expected: dict[str, str], repository_url: str, token: str | None) -> None:
    assets = local_assets(release_id, repository_url, token)
    asset_difference(set(assets), set(expected), release_id)
    changed = []
    for name, digest in expected.items():
        actual = assets[name].get("digest")
        if actual is None:
            with tempfile.TemporaryDirectory() as directory:
                actual = "sha256:" + fetch_asset(repository_url, assets[name]["id"], Path(directory) / name, token)
        if assets[name].get("state") != "uploaded" or actual != "sha256:" + digest:
            changed.append(f"{name} (expected sha256:{digest}, got {actual})")
    if changed:
        raise ReleaseError(f"the assets of release {release_id} differ from the approved files: " + "; ".join(changed))


def check_immutability(repository_url: str, admin_token: str | None) -> None:
    if not admin_token:
        raise ReleaseError("the release workflow has no Administration: read installation token for the immutability check.")
    enabled = step("checking repository release immutability", "GET", f"{repository_url}/immutable-releases", admin_token)
    if not isinstance(enabled, dict) or enabled.get("enabled") is not True:
        raise ReleaseError("GitHub did not confirm that immutable releases are enabled. The draft stays unpublished.")


def upload_verification(release: dict, assets: dict[str, dict], record: bytes, repository_url: str, token: str | None) -> str:
    digest = hashlib.sha256(record).hexdigest()
    existing = assets.get(VERIFICATION_RECORD)
    if existing:
        if existing.get("state") == "uploaded":
            _, old_digest = read_hosted_record(release["id"], existing, repository_url, token)
            if digest == old_digest:
                return digest
        if existing.get("state") not in ("starter", "uploaded") or not actions_bot(existing.get("uploader")):
            raise ReleaseError(f"release {release['id']} has a conflicting `{VERIFICATION_RECORD}`.")
        step("removing the earlier hosted verification record", "DELETE", f"{repository_url}/releases/assets/{existing['id']}", token)
    upload = str(release.get("upload_url", "")).split("{", 1)[0]
    host = urllib.parse.urlsplit(upload)
    api = urllib.parse.urlsplit(repository_url)
    if host.scheme != api.scheme or host.netloc not in ({api.netloc, "uploads.github.com"} if api.scheme == "https" else {api.netloc}):
        raise ReleaseError(f"GitHub did not give a trusted upload URL for release {release['id']}.")
    query = urllib.parse.urlencode({"name": VERIFICATION_RECORD})
    try:
        step("uploading the hosted verification record", "POST", f"{upload}?{query}", token, record, "application/octet-stream")
    except ReleaseError as error:
        # GitHub can accept the upload even if the response is lost.
        refreshed = local_assets(release["id"], repository_url, token).get(VERIFICATION_RECORD)
        if not refreshed or refreshed.get("state") != "uploaded" or read_hosted_record(release["id"], refreshed, repository_url, token)[1] != digest:
            raise ReleaseError(f"{error} The verification record upload was not confirmed. Dispatch again to resume release {release['id']}.") from error
    return digest


LOCAL_NOTES = ("\n\n## Release verification\n\n"
               "The hosted workflow verified the signed tag and submission, the declared package contents, "
               "the evidence signatures and the CI verdict for the tagged commit. See `verification.json`.\n\n"
               "The maintainer's signed compatibility claims and tested versions are in `compatibility.intoto.json`.")


def repository_notes(body: str) -> str:
    """The release notes in the body of a published release, without the text and the marker that ``publish`` appends."""
    before, _, after = body.replace("\r\n", "\n").rpartition(LOCAL_NOTES.strip())
    return RELEASE_MARKER_END.sub("", before + after)


def finish_local_release(part: dict, release_id: int, expected: dict[str, str], repository_url: str, token: str | None) -> dict:
    try:
        release = read_local_release(part, release_id, repository_url, token)
        if release["draft"]:
            raise ReleaseError("GitHub still shows the release as a draft.")
        if release.get("immutable") is not True:
            raise ReleaseError("GitHub does not report the release as immutable.")
        if release.get("prerelease") is not part["prerelease"] or release.get("name") != part["title"]:
            raise ReleaseError("the release title or prerelease flag differs from the plan.")
        if not owned_release(release, part["kind"], part):
            raise ReleaseError("the release is missing the workflow's publication marker or verification record.")
        check_tag(repository_url, part["tag"], part["tag-object"], part["commit"], token)
        confirm_local_assets(release_id, expected, repository_url, token)
    except ReleaseError as error:
        raise PostPublicationError(f"release `{part['tag']}` ({release_id}): {error}") from error
    return release


def cleanup_local_release(part: dict, record: dict, listed: list[dict], repository_url: str, token: str | None) -> list[str]:
    if part.get("keep-releases"):
        return retain_releases(part, listed, repository_url, token, record["release-id"])
    if part.get("replace-previous") and (target := record.get("replacement")) is not None:
        if not isinstance(target, dict) or type(target.get("id")) is not int or not all(
            isinstance(target.get(key), str) for key in ("tag", "tag-object", "commit")
        ):
            raise PostPublicationError("the hosted verification record does not identify a valid replacement target.")
        removed = replace_previous_release(part, target, repository_url, token, record["release-id"])
        return [removed] if removed else []
    return []


def publish_local(part: dict, staged: dict, root: Path, default_branch: str, repository: str, api_url: str,
                  token: str | None, admin_token: str | None) -> tuple[str, list[str], str]:
    repository_url = f"{api_url.rstrip('/')}/repos/{repository}"
    release, listed = local_release(part, repository_url, token)
    release_id = release["id"]
    if staged.get("release-id") != release_id:
        raise ReleaseError(f"staged release {staged.get('release-id')} was replaced by release {release_id}.")
    assets = local_assets(release_id, repository_url, token)
    with tempfile.TemporaryDirectory() as directory:
        receipt, policy, fingerprint, completed = verify_local_submission(
            part, repository, root, default_branch, release, assets, Path(directory), repository_url, token)
    if receipt != staged:
        raise ReleaseError(f"the submitted assets of release {release_id} changed since verification.")
    expected = {name: item["sha256"] for name, item in receipt["files"].items()}
    if completed is not None:
        record, digest = completed
        expected[VERIFICATION_RECORD] = digest
        confirmed = finish_local_release(part, release_id, expected, repository_url, token)
        source = "GitHub already holds this immutable release and its approved assets."
        source = " ".join([source, *cleanup_local_release(part, record, listed, repository_url, token)])
        return str(confirmed["html_url"]), sorted(expected), source

    verdict = local_verdict(repository_url, part["commit"], token)
    check_immutability(repository_url, admin_token)
    body, source = publication_notes(part, listed, NOTES_LIMIT - RELEASE_MARKER_LENGTH - len(LOCAL_NOTES), repository_url, token)
    record = {**record_identity(part, repository, release_id), "ci": verdict,
              "signer-policy": policy_identity(policy, fingerprint), "files": expected.copy()}
    if part.get("replace-previous"):
        record["replacement"] = previous_replacement(part, listed)
    record_bytes = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
    expected[VERIFICATION_RECORD] = upload_verification(release, assets, record_bytes, repository_url, token)
    publication = {"draft": False, "prerelease": part["prerelease"], "name": part["title"],
                   "make_latest": "true" if part["latest"] else "false",
                   "body": body + LOCAL_NOTES + "\n\n" + release_marker(part["kind"], release_id, part)}
    # GitHub offers no atomic comparison of the draft, tag and assets with the update.
    # The consumer freezes the staged draft and protects the tag during this handoff.
    check_immutability(repository_url, admin_token)
    check_policy_tip(policy, repository_url, token)
    check_tag(repository_url, part["tag"], part["tag-object"], part["commit"], token)
    current, _ = local_release(part, repository_url, token)
    if current["id"] != release_id or current["draft"] is not True:
        raise ReleaseError(f"the staged draft of `{part['tag']}` changed before publication (expected release {release_id}).")
    confirm_local_assets(release_id, expected, repository_url, token)
    try:
        step(f"publishing staged release {release_id}", "PATCH", f"{repository_url}/releases/{release_id}", token,
             json.dumps(publication).encode("utf-8"))
    except ReleaseError as error:
        try:
            current = read_local_release(part, release_id, repository_url, token)
        except ReleaseError as uncertain:
            raise PostPublicationError(f"the publication outcome for release {release_id} is uncertain. {error} {uncertain}") from uncertain
        if current["draft"]:
            raise ReleaseError(f"{error} Release {release_id} is still a draft. Dispatch again to resume it.") from error
    confirmed = finish_local_release(part, release_id, expected, repository_url, token)
    source = " ".join([source, *cleanup_local_release(part, record, listed, repository_url, token)])
    return str(confirmed["html_url"]), sorted(expected), source


def load_publication_plan(path: str) -> dict:
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    part = document["parts"][PART]
    if (part.get("run") is True) == (part.get("local-build") is True) or not all(
        isinstance(part.get(key), str) and part[key] for key in ("tag", "tag-object", "commit", "files")
    ):
        raise ValueError("the plan does not publish")
    earlier = part.get("earlier-tags", [])
    if not isinstance(earlier, list) or not all(isinstance(tag, str) and tag for tag in earlier):
        raise ValueError("earlier-tags is not a list of tags")
    return part


def read_receipt(path: str | None) -> dict:
    if not path:
        raise ValueError("the trusted staged-submission receipt is required")
    receipt = json.loads(Path(path).read_text(encoding="utf-8"))
    if (not isinstance(receipt, dict) or type(receipt.get("release-id")) is not int or not isinstance(receipt.get("files"), dict)
            or not receipt["files"] or any(not isinstance(value, dict) or type(value.get("id")) is not int
                                            or not re.fullmatch(r"[0-9a-f]{64}", str(value.get("sha256", "")))
                                            for value in receipt["files"].values())):
        raise ValueError("the receipt must identify one release and give IDs and SHA-256 digests for its files")
    return receipt


def run_stage(options: argparse.Namespace) -> int:
    try:
        part = load_publication_plan(options.plan)
        if not part.get("local-build"):
            raise ValueError("staging requires a local-build release plan")
        token = os.environ.get("GITHUB_TOKEN")
        repository_url = f"{options.api_url.rstrip('/')}/repos/{options.repository}"
        release, _ = local_release(part, repository_url, token)
        assets = local_assets(release["id"], repository_url, token)
        receipt, _, _, _ = verify_local_submission(part, options.repository, Path(options.root), options.default_branch,
                                                   release, assets, Path(options.files), repository_url, token)
    except (ReleaseError, OSError, ValueError, TypeError, KeyError) as error:
        print(f"The submitted release could not be verified: {error}")
        append(options.summary, f"## Release\n\n**Submission verification failed.** {error}\n")
        return 1
    append(options.github_output, "receipt=" + json.dumps(receipt, separators=(",", ":")) + "\n")
    append(options.summary, f"## Release\n\nVerified the signed submission in release {release['id']}.\n")
    return 0


def run_verify_staged(options: argparse.Namespace) -> int:
    try:
        receipt = read_receipt(options.receipt)
        files = {path.name: path for path in Path(options.files).iterdir()}
        asset_difference(set(files), set(receipt["files"]), receipt["release-id"])
        for name, path in files.items():
            if path.is_symlink() or not path.is_file():
                raise ReleaseError(f"`{name}` is not a regular file.")
            if sha256(path) != receipt["files"][name]["sha256"]:
                raise ReleaseError(f"`{name}` has a different SHA-256 digest from the approved submission.")
    except (ReleaseError, OSError, ValueError) as error:
        print(f"The submitted release assets could not be handed to the verifier: {error}")
        return 1
    return 0


def run_publish(options: argparse.Namespace) -> int:
    try:
        part = load_publication_plan(options.plan)
        receipt = read_receipt(options.receipt) if part.get("local-build") else None
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"::error::The plan {options.plan} cannot be used: {error}", file=sys.stderr)
        return 2
    title = "## Release"
    try:
        token = os.environ.get("GITHUB_TOKEN")
        if receipt is not None:
            address, names, source = publish_local(part, receipt, Path(options.root), options.default_branch, options.repository,
                                                   options.api_url, token, os.environ.get("RELEASE_ADMIN_TOKEN"))
        else:
            address, names, source = publish(part, Path(options.files), options.repository, options.api_url, token)
    except PostPublicationError as error:
        print(f"Publication or a later check could not be confirmed: {error}")
        append(options.summary, f"{title}\n\n**Publication or a later check could not be confirmed.** {error}\n")
        return 1
    except ReleaseError as error:
        print(f"The release failed: {error}")
        append(options.summary, f"{title}\n\n**Failed.** Nothing is published: {error}\n")
        return 1
    action = "Prepared the draft release" if part.get("draft") else "Published the release"
    print(f"{action} of the tag {part['tag']}: {address}")
    append(options.summary, "\n".join([title, "", f"{action} of the tag `{part['tag']}`: {address}", "", *[f"- `{name}`" for name in names], "", source]) + "\n")
    return 0


# --- the command line -----------------------------------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(description="Decide whether a run of the release workflow publishes a release, and publish it.")
    commands = main_parser.add_subparsers(dest="command", required=True)
    preflighting = commands.add_parser("preflight", help="decide before cloning whether the ref matches a configured release part")
    preflighting.add_argument("--schemas", default=str(plan.SCHEMAS), help="the schema folder of the configuration file")
    preflighting.add_argument("--ref", required=True, help="the ref of the run, such as refs/tags/v1.0.0")
    preflighting.add_argument("--sha", default="", help="the commit SHA at which the configuration file is read")
    preflighting.add_argument("--default-branch", default="main")
    preflighting.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""), help="the repository of the run, as OWNER/NAME")
    preflighting.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"), help="the address of the GitHub API")
    preflighting.add_argument("--github-output", help="the file that receives the match and plan outputs")
    preflighting.add_argument("--summary", help="the file that receives the Markdown summary")
    planning = commands.add_parser("plan", help="decide from the configuration file, the tag, its signature and the verdict whether the run publishes")
    planning.add_argument("--root", default=".", help="the repository's checkout, with its full history and its tags")
    planning.add_argument("--schemas", default=str(plan.SCHEMAS), help="the schema folder of the configuration file")
    planning.add_argument("--ref", required=True, help="the ref of the run, such as refs/tags/v1.0.0")
    planning.add_argument("--default-branch", default="main", help="the repository's default branch, which holds the allowed-signers file")
    planning.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""), help="the repository of the run, as OWNER/NAME")
    planning.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"), help="the address of the GitHub API")
    planning.add_argument("--github-output", help="the file that receives the output plan")
    planning.add_argument("--summary", help="the file that receives the Markdown summary")
    for command in (preflighting, planning):
        command.add_argument("--event-name", default="", help="the GitHub Actions event that started the run")
        command.add_argument("--dispatch-tag", default="", help="the selected local-build tag")
    publishing = commands.add_parser("publish", help="publish the release of the plan's tag with the collected files")
    publishing.add_argument("--plan", required=True, help="a file with the output plan of the command plan")
    publishing.add_argument("--receipt", help="the staged-submission receipt for a local-build release")
    publishing.add_argument("--summary", help="the file that receives the Markdown summary")
    staging = commands.add_parser("stage", help="verify the signed local-build submission in the staged release")
    staging.add_argument("--plan", required=True)
    staging.add_argument("--github-output", help="the file that receives the trusted staged-submission receipt")
    staging.add_argument("--summary", help="the file that receives the Markdown summary")
    checking = commands.add_parser("verify-staged", help="check the handed-off files against the trusted staging receipt")
    checking.add_argument("--receipt", required=True)
    checking.add_argument("--files", required=True)
    for command in (staging, publishing):
        command.add_argument("--root", default=".", help="the repository's checkout, with its full history and tags")
        command.add_argument("--default-branch", default="main", help="the branch from which to read the active signer policy")
    for command in (staging, publishing):
        command.add_argument("--files", required=True, help="the folder that holds each file under its release asset name")
        command.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""), help="the repository of the run, as OWNER/NAME")
        command.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"), help="the address of the GitHub API")
    return main_parser


def main(argv: list[str] | None = None) -> int:
    options = parser().parse_args(argv)
    return {"preflight": run_preflight, "plan": run_plan, "stage": run_stage, "verify-staged": run_verify_staged, "publish": run_publish}[options.command](options)


if __name__ == "__main__":
    sys.exit(main())
