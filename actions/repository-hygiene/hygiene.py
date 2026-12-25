"""Run one repository-hygiene check with the pinned tools; the pipeline calls one subcommand per step.

    python3 hygiene.py changes    [--root DIR] --base SHA --head SHA [--compare merge-base|direct] [--definition GLOB ...] [--packages-definition PATH#INPUT ...] [--markdown-definition PATH#INPUT ...] [--shared-lookup FILE] [--fallbacks FILE] [--github-output FILE] [--summary FILE]
    python3 hygiene.py changes    [--root DIR] --lookup FILE [definitions as above] [--shared-lookup FILE] [--fallbacks FILE] [--github-output FILE] [--summary FILE]
    python3 hygiene.py actionlint [--tools DIR] [--root DIR]
    python3 hygiene.py zizmor     [--tools DIR] [--root DIR] [--persona NAME] [--policy FILE]
    python3 hygiene.py gitleaks   [--tools DIR] [--root DIR] [--config PATH] [--baseline PATH]
    python3 hygiene.py reuse      [--tools DIR] [--root DIR]
    python3 hygiene.py coverage   [--root DIR] [--ecosystems FILE] [--exclude PATH ...] [--exclude-from FILE|-]
    python3 hygiene.py links      [--root DIR] [--exclude GLOB ...] [--exclude-from FILE|-] [--summary FILE]

``changes`` writes ``actionlint``, ``zizmor``, ``packages``, ``markdown`` and ``reuse`` as ``true`` or ``false``. The
compatible ``workflows`` output is the union of the two linters. Each output says whether changed files can affect that
check. A change that cannot be read, or one to a shared ``--definition`` glob or selector, sets all outputs to
``true``; ``reuse`` stays ``false`` in a repository without a ``REUSE.toml``. A definition can select an input
(``PATH#INPUT``), step (``PATH#step:ID``), or exact mapping value (``PATH#key:outputs.path.value``). A value selector
(``PATH#value:parts.repository-hygiene.link-exclude``) compares the value at that dotted path as the YAML reader of the
configuration file reads it; a value that neither revision states is unchanged, and a revision that the reader cannot
read counts as a change. Check-specific definitions select only their check. ``--lookup``
takes the push lookup of ``suite_selection.py lookup`` in place of ``--base`` and ``--head``: ``changes`` then decides over
every change since the last passed commit and writes ``taken-over``, a JSON object from each check whose pass it takes
from the landing's pull request to the run that earned it, and ``gitleaks`` scans every commit since the last passed
commit. ``--tools`` names the directory
that install_tools.py filled; without it the tools come from PATH. An empty ``--persona``, ``--config`` or
``--baseline`` leaves the tool on its own default. The exit code is the tool's.
"""

from __future__ import annotations

import argparse
import fnmatch
import functools
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

RESOURCES = Path(__file__).resolve().parent
sys.path[:0] = [str(RESOURCES), str(RESOURCES.parent / "suite-selection")]
import dependabot_coverage  # noqa: E402
import landing_lookup  # noqa: E402
import link_check  # noqa: E402

ZIZMOR_POLICY = RESOURCES / "zizmor-policy.yml"
ACTIONLINT_IGNORE = r'specifying action "\$/[^"]*" in invalid format because ref is missing'
ACTIONLINT_WORKFLOW_IGNORE = r'reusable workflow call "\$/\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml" at "uses" is not following the format'
ACTIONLINT_LABEL_IGNORE = r'label "ubuntu-26\.04" is unknown'
CONSUMER_ZIZMOR_CONFIGS = (".github/zizmor.yml", ".github/zizmor.yaml", "zizmor.yml", "zizmor.yaml")


class ToolMissing(RuntimeError):
    """A required executable is not where the tools directory or PATH should hold it."""


def executable(name: str, tools: Path | None) -> Path:
    if tools is not None:
        for candidate in (tools / name, tools / f"{name}.exe"):
            if candidate.is_file():
                return candidate
        raise ToolMissing(f"{name} is missing from {tools}")
    found = shutil.which(name)
    if not found:
        raise ToolMissing(f"{name} is not on PATH")
    return Path(found)


def run(command: list[str], root: Path) -> int:
    print("+ " + " ".join(command), flush=True)
    return subprocess.run(command, cwd=root, check=False).returncode


def actionlint(root: Path, tools: Path | None) -> int:
    """actionlint over the repository's workflows with an explicit ShellCheck; a missing ShellCheck is a failure."""
    shellcheck = executable("shellcheck", tools)
    probe = subprocess.run([str(shellcheck), "--version"], capture_output=True, check=False)
    if probe.returncode != 0:
        raise ToolMissing(f"{shellcheck} does not run (exit {probe.returncode}); actionlint would silently skip ShellCheck")
    linter = executable("actionlint", tools)
    return run([str(linter), "-shellcheck", str(shellcheck), "-ignore", ACTIONLINT_IGNORE,
                "-ignore", ACTIONLINT_WORKFLOW_IGNORE, "-ignore", ACTIONLINT_LABEL_IGNORE], root)


def zizmor(root: Path, tools: Path | None, persona: str, policy: Path) -> int:
    """zizmor offline over workflows and action definitions, with the repository's own configuration when it has one."""
    config = next((root / relative for relative in CONSUMER_ZIZMOR_CONFIGS if (root / relative).is_file()), None)
    if config is None:
        print(f"no zizmor configuration in the repository; using the shared policy {policy}")
        config = policy
    else:
        print(f"using the repository's zizmor configuration {config.relative_to(root).as_posix()}")
    command = [str(executable("zizmor", tools)), "--offline", "--no-progress", "--collect=workflows", "--collect=actions", "--config", str(config)]
    if persona:
        command += ["--persona", persona]
    return run(command + ["."], root)


def _relative_to_root(root: Path, value: str) -> str | None:
    if not value:
        return None
    try:
        return (root / value).resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def _file_sha256(root: Path, value: str) -> str | None:
    if not value:
        return None
    target = Path(value) if Path(value).is_absolute() else root / value
    if not target.is_file():
        return None
    return hashlib.sha256(target.read_bytes()).hexdigest()


def _gitleaks_pin_version(pins_path: Path | None) -> str | None:
    if pins_path is None:
        return None
    try:
        data = json.loads(pins_path.read_text(encoding="utf-8"))
        version = data["tools"]["gitleaks"]["version"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return None
    return version if isinstance(version, str) and version else None


def _in_repo_pins_path(root: Path) -> str | None:
    try:
        folder = RESOURCES.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        folder = HYGIENE_FOLDER if (root / HYGIENE_FOLDER).is_dir() else None
    if folder is None:
        return None
    candidate = f"{folder}/pins.json"
    return candidate if (root / candidate).is_file() else None


def _gitleaks_pin_changed(root: Path, start: str, head: str, pins_rel: str) -> bool:
    before_lines = git_file(root, start, pins_rel)
    after_lines = git_file(root, head, pins_rel)
    if before_lines is None or after_lines is None:
        return True
    try:
        before = json.loads("\n".join(before_lines))["tools"]["gitleaks"]["version"]
        after = json.loads("\n".join(after_lines))["tools"]["gitleaks"]["version"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return True
    return before != after


def _gitleaks_marker_key(root: Path, config: str, baseline: str, pins: Path | None) -> dict[str, object]:
    return {
        "version": _gitleaks_pin_version(pins),
        "config": config,
        "config_sha256": _file_sha256(root, config),
        "baseline": baseline,
        "baseline_sha256": _file_sha256(root, baseline),
    }


def _marker_matches(marker: Path, key: dict[str, object]) -> bool:
    if key["version"] is None:
        return False
    try:
        stored = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return stored == key


def _commit_exists(root: Path, revision: str) -> bool:
    return subprocess.run(["git", "rev-parse", "--verify", f"{revision}^{{commit}}"], cwd=root, capture_output=True, text=True, check=False).returncode == 0


# The counted reasons of the hygiene fallbacks to running more, each emitted as a notice in the form of the suite
# selection's ``reuse.fallback_notice``: ``changes`` counts them in the file of ``--fallbacks``, which ``plan.py plan``
# adds to the plan's fallbacks. A full Gitleaks scan because the configuration, baseline or pin changed is the rule,
# not a fallback.
UNREADABLE_PUSH_LOOKUP = "hygiene-unreadable-push-lookup"
CHANGED_FILES_UNKNOWN = "hygiene-changed-files-unknown"
GITLEAKS_UNREADABLE_PUSH_LOOKUP = "gitleaks-unreadable-push-lookup"
GITLEAKS_RANGE_UNKNOWN = "gitleaks-range-unknown"
# Why a landing without a last passed commit scans the full history. That is the rule: the push lookup counts the
# fallback when an unreadable answer or its request limit hid the commit.
NO_LAST_PASSED_COMMIT = "no last passed commit was found, so no commit is known to be scanned"
UNREADABLE_SHARED_DIGESTS = "hygiene-unreadable-shared-digests"
UNREADABLE_TESTED_DIGESTS = "hygiene-unreadable-tested-digests"
SHARED_DIGEST_FALLBACK_SUFFIX = "digest could not be compared"
TESTED_DIGEST_FALLBACK_SUFFIX = "digest could not be compared with the tested digests"
MISSING_PULL_REQUEST_RECORD = "hygiene-{}"  # with the reason why the pull request's record could not be read
# Shared CI hygiene digests checked for each hygiene check when ``--shared-lookup`` is passed.
CHECK_DIGESTS: dict[str, tuple[str, ...]] = {
    "actionlint": ("hygiene:actionlint",),
    "zizmor": ("hygiene:zizmor", "hygiene:zizmor-policy"),
    "packages": ("hygiene:packages",),
    "markdown": ("hygiene:markdown",),
    "reuse": ("hygiene:reuse",),
}


def _check_digests(root: Path | None) -> dict[str, tuple[str, ...]]:
    """The hygiene check digests that apply to ``root``; omits ``hygiene:zizmor-policy`` when ``root`` has its own
    zizmor configuration."""
    mapping = dict(CHECK_DIGESTS)
    if root is not None and any((root / path).is_file() for path in CONSUMER_ZIZMOR_CONFIGS):
        mapping["zizmor"] = ("hygiene:zizmor",)
    return mapping


def _read_shared_lookup(path: Path) -> landing_lookup.SharedLookup | None:
    try:
        return landing_lookup.read_shared_lookup(path)
    except landing_lookup.RecordError:
        return None


def fallback_notice(reason: str, detail: str) -> str:
    """The notice of one fallback, in the form of the suite selection's ``reuse.fallback_notice``."""
    return f"::notice title=ci-fallback::{reason}: {detail}"


def _resolve_gitleaks_range(root: Path, base: str, head: str, compare: str, lookup: Path | None) -> tuple[str | None, str | None, str]:
    if lookup is not None:
        try:
            found = landing_lookup.read_lookup(lookup)
        except landing_lookup.RecordError as error:
            return None, None, f"push lookup could not be read: {error}"
        if found.last_passed is None:
            return None, None, NO_LAST_PASSED_COMMIT
        start, target = found.last_passed.commit, found.head
    elif base or head:
        if not base or ALL_ZERO.match(base) or not head:
            return None, None, "the added commit range could not be determined"
        if compare == "merge-base":
            merge_base = subprocess.run(["git", "merge-base", base, head], cwd=root, capture_output=True, text=True, check=False)
            if merge_base.returncode != 0:
                return None, None, "the merge base could not be determined"
            start = merge_base.stdout.strip()
        else:
            start = base
        target = head
    else:
        return None, None, "no commit range was given"
    if not (_commit_exists(root, start) and _commit_exists(root, target)):
        return None, None, "the commit range is not in the checkout"
    return start, target, ""


def gitleaks_fallback(root: Path, base: str, head: str, compare: str, lookup: Path | None) -> tuple[str, str] | None:
    """The counted reason and detail of Gitleaks's fallback to a full scan because it cannot read the range of added
    commits, or None when it can: the push lookup cannot be read, the range cannot be resolved, or the changed files of
    the range cannot be determined. ``changes`` counts it from the same arguments as the Gitleaks step."""
    start, target, reason = _resolve_gitleaks_range(root, base, head, compare, lookup)
    if reason == NO_LAST_PASSED_COMMIT:
        return None
    if start is None or target is None:
        key = GITLEAKS_UNREADABLE_PUSH_LOOKUP if reason.startswith("push lookup could not be read") else GITLEAKS_RANGE_UNKNOWN
        return key, f"Gitleaks scans the full history: {reason}"
    if changed_files(root, start, target, "direct") is None:
        return GITLEAKS_RANGE_UNKNOWN, "Gitleaks scans the full history: the changed files could not be determined"
    return None


def gitleaks(root: Path, tools: Path | None, config: str, baseline: str, base: str = "", head: str = "", compare: str = "direct",
             lookup: Path | None = None, pins: Path | None = None, marker: Path | None = None, record_marker: Path | None = None,
             github_output: Path | None = None) -> int:
    """Gitleaks over the commits a run adds to a ref, on a landing (``lookup``) every commit since the last passed
    commit. It scans all reachable history when the configuration, baseline or pinned version changes, when the
    default-branch marker is missing or does not match, when a landing has no last passed commit, or when the range
    cannot be read."""
    start, target, fallback_reason = _resolve_gitleaks_range(root, base, head, compare, lookup)
    full_scan = False
    reason = ""
    if start is None or target is None:
        full_scan = True
        reason = fallback_reason
    else:
        changed = changed_files(root, start, target, "direct")
        config_rel = _relative_to_root(root, config)
        baseline_rel = _relative_to_root(root, baseline)
        pins_rel = _in_repo_pins_path(root)
        if changed is None:
            full_scan, reason = True, "the changed files could not be determined"
        elif config_rel and config_rel in changed:
            full_scan, reason = True, f"the Gitleaks configuration `{config_rel}` changed"
        elif baseline_rel and baseline_rel in changed:
            full_scan, reason = True, f"the Gitleaks baseline `{baseline_rel}` changed"
        elif pins_rel and pins_rel in changed and _gitleaks_pin_changed(root, start, target, pins_rel):
            full_scan, reason = True, "the pinned Gitleaks version changed"
        elif marker is not None and not _marker_matches(marker, _gitleaks_marker_key(root, config, baseline, pins)):
            full_scan, reason = True, "the default-branch Gitleaks marker is missing or differs from the current version, configuration or baseline"
        else:
            reason = f"scanning added commits {start}..{target}"

    if full_scan:
        log_opts = "--all"
        print(f"gitleaks: full history scan ({reason})", flush=True)
        fallback = gitleaks_fallback(root, base, head, compare, lookup)
        if fallback is not None:
            print(fallback_notice(*fallback), flush=True)
    else:
        count = subprocess.run(["git", "rev-list", "--count", f"{start}..{target}"], cwd=root, capture_output=True, text=True, check=False)
        if count.returncode == 0 and count.stdout.strip() == "0":
            print(f"gitleaks: no added commits in {start}..{target}", flush=True)
            if github_output is not None:
                with github_output.open("a", encoding="utf-8") as handle:
                    handle.write("recorded-marker=false\n")
            return 0
        log_opts = f"{start}..{target}"
        print(f"gitleaks: {reason}", flush=True)

    command = [str(executable("gitleaks", tools)), "git", f"--log-opts={log_opts}", "--redact", "--no-banner", "--no-color"]
    if config:
        command += ["--config", config]
    if baseline:
        command += ["--baseline-path", baseline]
    returncode = run(command + ["."], root)
    recorded = False
    if returncode == 0 and full_scan and record_marker is not None:
        key = _gitleaks_marker_key(root, config, baseline, pins)
        if key["version"] is not None:
            record_marker.parent.mkdir(parents=True, exist_ok=True)
            record_marker.write_text(json.dumps(key, sort_keys=True) + "\n", encoding="utf-8")
            recorded = True
    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as handle:
            handle.write(f"recorded-marker={'true' if recorded else 'false'}\n")
    return returncode


def reuse(root: Path, tools: Path | None) -> int:
    """``reuse lint`` over the repository; its report names every file without a copyright and licence assignment."""
    return run([str(executable("reuse", tools)), "--root", ".", "lint"], root)


# The files whose change can change what actionlint and zizmor report: workflows, action definitions and the zizmor
# configuration. zizmor collects action definitions from the whole tree, so the pattern is not limited to .github/.
ACTIONLINT_CONFIGS = (".github/actionlint.yml", ".github/actionlint.yaml")
WORKFLOW_PATTERNS = ("*.github/workflows/*", "action.yml", "action.yaml", *CONSUMER_ZIZMOR_CONFIGS, *ACTIONLINT_CONFIGS)
ALL_ZERO = re.compile(r"^0+$")


def _resolve_start(root: Path, base: str, head: str, compare: str) -> str | None:
    if not base or ALL_ZERO.match(base) or not head:
        return None
    if compare == "merge-base":
        merge_base = subprocess.run(["git", "merge-base", base, head], cwd=root, capture_output=True, text=True, check=False)
        if merge_base.returncode != 0:
            return None
        return merge_base.stdout.strip()
    return base


def changed_files(root: Path, base: str, head: str, compare: str) -> list[str] | None:
    """The files that differ between the commits, as the suite selection reads them, or None when they cannot be read:
    an all-zero or absent previous head, or commits the checkout does not hold. ``compare`` is ``merge-base`` for a
    pull request and ``direct`` for a push. A deleted or renamed file counts under each of its paths."""
    start = _resolve_start(root, base, head, compare)
    if start is None:
        return None
    listing = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", start, head], cwd=root, capture_output=True, text=True, check=False)
    if listing.returncode != 0:
        return None
    return sorted({item for item in listing.stdout.split("\0") if item})


REUSE_TAG = re.compile(r"\b(?:SPDX|REUSE)-[A-Za-z0-9-]+\b")


def added_or_removed_files(root: Path, start: str, head: str) -> set[str]:
    """The files that the change added or removed; a renamed file counts as both, under each of its paths."""
    listing = subprocess.run(["git", "diff", "--name-only", "--no-renames", "--diff-filter=AD", "-z", start, head], cwd=root, capture_output=True, text=True, check=True)
    return {item for item in listing.stdout.split("\0") if item}


def reuse_tag_changed_files(root: Path, start: str, head: str) -> set[str]:
    """Existing files whose diff between ``start`` and ``head`` adds, removes or edits an SPDX or REUSE tag."""
    diff = subprocess.run(["git", "-c", "core.quotepath=false", "diff", "-U0", "--no-renames", "--no-ext-diff", start, head],
                          cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if diff.returncode != 0:
        return set()
    matched: set[str] = set()
    current: str | None = None
    for line in diff.stdout.splitlines():
        if line.startswith("diff --git "):
            current = None
        elif line.startswith("+++ b/"):
            current = line.removeprefix("+++ b/")
        elif line.startswith("+++ "):
            current = None
        elif current is not None and len(line) > 1 and line[0] in "+-" and not line.startswith("--- "):
            if REUSE_TAG.search(line[1:]):
                matched.add(current)
    return matched


def has_reuse_config(root: Path | None) -> bool:
    """Whether ``root`` holds any tracked (or root) ``REUSE.toml``."""
    if root is None:
        return False
    if (root / REUSE_CONFIG).is_file():
        return True
    listing = subprocess.run(["git", "ls-files", "-z", "--", REUSE_CONFIG, f"**/{REUSE_CONFIG}"], cwd=root, capture_output=True, text=True, check=False)
    return listing.returncode == 0 and any(item for item in listing.stdout.split("\0") if item)


def matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(PurePosixPath(path).name, pattern) for pattern in patterns)


def git_file(root: Path, revision: str, path: str) -> list[str] | None:
    """The file at ``revision``, split into lines, or None when that revision lacks it."""
    result = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    return result.stdout.splitlines() if result.returncode == 0 else None


def key_block(lines: list[str], key: str) -> set[int]:
    """Line numbers in YAML mappings named ``key``. The workflow inputs use ordinary indentation-only mappings."""
    match_key = re.compile(rf"^(?P<indent>[ \t]*){re.escape(key)}:\s*.*$")
    numbers: set[int] = set()
    for index, line in enumerate(lines):
        match = match_key.match(line)
        if match is None:
            continue
        indent = len(match.group("indent").expandtabs(8))
        numbers.add(index + 1)
        for nested, candidate in enumerate(lines[index + 1:], start=index + 2):
            stripped = candidate.strip()
            if stripped and len(candidate) - len(candidate.lstrip(" \t")) <= indent:
                break
            numbers.add(nested)
    return numbers


def parse_definition(value: str, option: str) -> tuple[str, str]:
    """A precise input, step ID, or dotted mapping path inside a repository file."""
    path, separator, key = value.partition("#")
    if not separator or not path or not key:
        raise ValueError(f"{option} must be PATH#INPUT, got {value!r}")
    if ":" in key and not re.fullmatch(r"(?:step:[A-Za-z_][A-Za-z0-9_-]*|(?:key|value):[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)", key):
        raise ValueError(f"{option} has an invalid selector in {value!r}; expected INPUT, step:ID, key:DOTTED.PATH or value:DOTTED.PATH")
    return path, key


def block_end(lines: list[str], start: int, indent: int) -> int:
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.strip() and not line.lstrip().startswith("#") and len(line) - len(line.lstrip()) <= indent:
            return index
    return len(lines)


def selector_block(lines: list[str], selector: str) -> set[int]:
    """Locate an ordinary indentation-based YAML mapping or a step by its ID, without importing a YAML package.

    Step IDs are unique within the selected file. Flow mappings and ambiguous IDs are rejected when selected.
    Legacy input selectors retain their original behavior across caller and workflow input mappings.
    """
    if selector.startswith("step:"):
        wanted = selector.removeprefix("step:")
        found: list[set[int]] = []
        for start, line in enumerate(lines):
            match = re.match(r"^( *)-\s+", line)
            if match is None:
                continue
            indent = len(match.group(1))
            end = block_end(lines, start, indent)
            for index in range(start, end):
                candidate = lines[index][indent + 2:]
                identifier = re.fullmatch(r"id:\s*['\"]?([A-Za-z_][A-Za-z0-9_-]*)['\"]?\s*(?:#.*)?", candidate)
                if identifier and identifier.group(1) == wanted:
                    found.append(set(range(start + 1, end + 1)))
                    break
        if len(found) > 1:
            raise ValueError(f"step ID {wanted!r} is ambiguous")
        return found[0] if found else set()
    if selector.startswith("key:"):
        wanted = selector.removeprefix("key:").split(".")
        start, end, parent_indent = 0, len(lines), -1
        for key in wanted:
            matches = []
            child_indent = None
            for index in range(start, end):
                line = lines[index]
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                indent = len(line) - len(line.lstrip())
                if indent <= parent_indent:
                    break
                if child_indent is None:
                    child_indent = indent
                if indent == child_indent and re.match(rf" *['\"]?{re.escape(key)}['\"]?:", line):
                    matches.append(index)
            if not matches:
                return set()
            if len(matches) > 1:
                raise ValueError(f"mapping path {selector!r} is ambiguous")
            selected = matches[0]
            parent_indent = len(lines[selected]) - len(lines[selected].lstrip())
            end = min(end, block_end(lines, selected, parent_indent))
            start = selected + 1
        return set(range(selected + 1, end + 1))
    return key_block(lines, selector)


def without_comment(line: str, keep_directives: bool = False) -> str:
    """Strip a comment outside quoted text, preserving linter controls when comparing linter inputs."""
    quote = None
    escaped = False
    for index, character in enumerate(line):
        if escaped:
            escaped = False
        elif character == "\\" and quote != "'":
            escaped = True
        elif quote:
            if character == quote:
                quote = None
        elif character in "'\"":
            quote = character
        elif character == "#" and (index == 0 or line[index - 1].isspace()):
            if keep_directives and re.match(r"#\s*(?:shellcheck\b|zizmor\s*:|actionlint\b)", line[index:], re.IGNORECASE):
                break
            return line[:index].rstrip()
    return line.rstrip()


def definition_content(lines: list[str] | None, block: set[int], selector: str) -> list[str]:
    """Compare executable data, ignoring blank lines, comments, and a step's display name."""
    if lines is None:
        return []
    selected = [without_comment(lines[number - 1]) for number in sorted(block)]
    step_indent = min((len(line) - len(line.lstrip()) for line in selected if line.strip() and not line.lstrip().startswith("#")), default=0)
    result = []
    for line in selected:
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        if selector.startswith("step:"):
            field = line[step_indent + 2:]
            if re.match(r"(?:name|id):", field):
                continue
        result.append(line[step_indent:].rstrip())
    return result


def delegated_workflow_refs(lines: list[str] | None, path: str) -> set[str]:
    """A same-named caller delegates its steps to the referenced reusable workflow."""
    if lines is None or not path.startswith(".github/workflows/"):
        return set()
    refs = set()
    for line in lines:
        match = re.fullmatch(r"uses:\s*['\"]?([^\s'\"]+)['\"]?", without_comment(line).strip())
        if match and "@" in match[1] and match[1].split("@", 1)[0].endswith("/" + path):
            refs.add(match[1])
    return refs


UNREADABLE = object()  # a revision whose file the YAML reader cannot read; it differs from every other value


def stated_value(lines: list[str] | None, dotted: str) -> object:
    """The value at a dotted path of a YAML file as the reader of the configuration file reads it; None when the file or
    a key on the path is missing, and ``UNREADABLE`` when the reader cannot read the file."""
    if lines is None:
        return None
    try:
        value = dependabot_coverage.parse_yaml("\n".join(lines) + "\n")
    except dependabot_coverage.YamlError:
        return UNREADABLE
    for key in dotted.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def definition_inputs_changed(root: Path, base: str, head: str, definitions: list[str], option: str, changed_paths: set[str] | None = None) -> set[str]:
    """Definitions whose selected data changed between revisions; malformed precise selectors fail explicitly."""
    changed: set[str] = set()
    for definition in definitions:
        path, key = parse_definition(definition, option)
        if changed_paths is not None and path not in changed_paths:
            continue
        old_lines, new_lines = git_file(root, base, path), git_file(root, head, path)
        if old_lines == new_lines:
            continue
        if key.startswith("value:"):
            old_value, new_value = stated_value(old_lines, key.removeprefix("value:")), stated_value(new_lines, key.removeprefix("value:"))
            if old_value is UNREADABLE or new_value is UNREADABLE or old_value != new_value:
                changed.add(path)
            continue
        try:
            old_block = selector_block(old_lines, key) if old_lines is not None else set()
            new_block = selector_block(new_lines, key) if new_lines is not None else set()
            if ":" in key and not old_block and not new_block:
                local_steps = any(re.match(r"\s+['\"]?steps['\"]?\s*:", without_comment(line))
                                  for lines in (old_lines, new_lines) for line in lines or [])
                if key.startswith("step:") and not local_steps:
                    old_refs = delegated_workflow_refs(old_lines, path)
                    new_refs = delegated_workflow_refs(new_lines, path)
                    if old_refs or new_refs:
                        if old_refs != new_refs:
                            changed.add(path)
                        continue
                raise ValueError(f"selector {key!r} was not found in either revision of {path}")
        except ValueError as error:
            raise ValueError(f"{option}: {error}") from error
        if definition_content(old_lines, old_block, key) != definition_content(new_lines, new_block, key):
            changed.add(path)
    return changed


def comment_only_paths(root: Path, base: str, head: str, changed: list[str]) -> set[str]:
    """Workflow files with the same data, ignoring ordinary comments but retaining linter directives."""
    comment_only: set[str] = set()
    for path in changed:
        if not matches_any(path, WORKFLOW_PATTERNS):
            continue
        before, after = git_file(root, base, path), git_file(root, head, path)
        if before is None or after is None:
            continue
        old = [code for line in before if (code := without_comment(line, keep_directives=True)).strip()]
        new = [code for line in after if (code := without_comment(line, keep_directives=True)).strip()]
        if old == new:
            comment_only.add(path)
    return comment_only


CHECKS = ("workflows", "packages", "markdown", "actionlint", "zizmor", "reuse")
# The scripts and data of this folder that each check runs on: a change to one of them can change what that check
# reports, and nothing else. hygiene.py drives every check; install_tools.py and the pins install actionlint, zizmor,
# ShellCheck and reuse; the policy and the ecosystems file are the inputs of zizmor and the coverage check. In a
# repository that holds this folder (this repository itself), a changed file of a check's list runs that check; a caller
# that loads the folder from the shared workflow's revision has none of these files in its tree.
CHECK_SCRIPTS = {
    "workflows": ("hygiene.py", "install_tools.py", "pins.py", "pins.json", "zizmor-policy.yml"),
    "packages": ("hygiene.py", "dependabot_coverage.py", "package-ecosystems.json"),
    "markdown": ("hygiene.py", "link_check.py"),
    "actionlint": ("hygiene.py", "install_tools.py", "pins.py", "pins.json"),
    "zizmor": ("hygiene.py", "install_tools.py", "pins.py", "pins.json", "zizmor-policy.yml"),
    "reuse": ("hygiene.py", "install_tools.py", "pins.py", "pins.json"),
}
REUSE_CONFIG = "REUSE.toml"


HYGIENE_FOLDER = "actions/repository-hygiene"  # where the repository that owns this script keeps it


def check_script_patterns(root: Path | None) -> dict[str, tuple[str, ...]]:
    """The repository paths of each check's scripts: under this folder when it lies inside ``root``, under the owning
    repository's folder when ``root`` holds one (a copy of this script deciding for that checkout), empty otherwise."""
    if root is None:
        return {name: () for name in CHECKS}
    try:
        folder = RESOURCES.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        folder = HYGIENE_FOLDER if (root / HYGIENE_FOLDER).is_dir() else None
    if folder is None:
        return {name: () for name in CHECKS}
    patterns = {name: tuple(f"{folder}/{script}" for script in scripts) for name, scripts in CHECK_SCRIPTS.items()}
    if any((root / path).is_file() for path in CONSUMER_ZIZMOR_CONFIGS):
        patterns["zizmor"] = tuple(path for path in patterns["zizmor"] if not path.endswith("/zizmor-policy.yml"))
    return patterns


def local_action_definitions(root: Path | None) -> set[str]:
    """The local action metadata actionlint can load from workflow uses declarations."""
    if root is None:
        return set()
    paths: set[str] = set()
    folder = root / ".github/workflows"
    for workflow in folder.glob("*"):
        if workflow.suffix not in (".yml", ".yaml") or not workflow.is_file():
            continue
        for match in re.finditer(r"(?m)^\s*(?:-\s*)?uses:\s*['\"]?\./([^\s'\"#]+)", workflow.read_text(encoding="utf-8")):
            action = match.group(1).rstrip("/")
            paths.update((f"{action}/action.yml", f"{action}/action.yaml"))
    return paths


def decide_changes(changed: list[str] | None, definition: list[str], packages_definition: set[str], markdown_definition: set[str], ecosystems: dict[str, list[str]], root: Path | None = None, ignored: set[str] | None = None, added_or_removed: set[str] | None = None, reuse_tag_changed: set[str] | None = None) -> dict[str, tuple[bool, str]]:
    """Which checks the change can affect: ``workflows`` (actionlint, zizmor), ``packages`` (Dependabot coverage) and
    ``markdown`` (the link check), each with its reason. A change that cannot be read, or one to the CI definition,
    runs every check; a change to a script of one check (``CHECK_SCRIPTS``) runs that check. A caller definition can
    change ``link-exclude``, so it runs only the link check. The link check also runs for a changed Markdown file and
    for a file that the change removed, since a link to it dies without any Markdown changing; ``root`` is where
    removal and the scripts' location are read, when given. REUSE runs only in a repository with a ``REUSE.toml``:
    for a file that ``added_or_removed`` holds (a rename is both), a change to any ``REUSE.toml``, ``LICENSES/``,
    ``.license`` file, or an SPDX or REUSE tag in an existing file."""
    decisions = _decide_changes(changed, definition, packages_definition, markdown_definition, ecosystems, root, ignored, added_or_removed or set(), reuse_tag_changed or set())
    if not has_reuse_config(root):
        decisions["reuse"] = (False, f"the repository has no {REUSE_CONFIG}")
    return decisions


def _decide_changes(changed: list[str] | None, definition: list[str], packages_definition: set[str], markdown_definition: set[str], ecosystems: dict[str, list[str]], root: Path | None, ignored: set[str] | None, added_or_removed: set[str], reuse_tag_changed: set[str]) -> dict[str, tuple[bool, str]]:
    if changed is None:
        reason = "the changed files could not be determined, so every check runs"
        return {name: (True, reason) for name in CHECKS}
    definition_hit = next((path for path in changed if matches_any(path, tuple(definition))), None)
    if definition_hit is not None:
        reason = f"`{definition_hit}` belongs to the CI definition, so every check runs"
        return {name: (True, reason) for name in CHECKS}
    ignored = ignored or set()
    relevant = [path for path in changed if path not in ignored]
    scripts = check_script_patterns(root)
    manifest_patterns = tuple(pattern for patterns in ecosystems.values() for pattern in patterns) + dependabot_coverage.CONFIG_PATHS
    removed = [] if root is None else [path for path in changed if not (root / path).exists()]
    local_actions = local_action_definitions(root)
    # Per check: what the change touched, in the order of the reasons: its own scripts first, then its inputs.
    inputs: dict[str, list[tuple[list[str], str]]] = {
        "workflows": [([path for path in relevant if path in scripts["workflows"]], "is a script or an input of actionlint and zizmor"),
                      ([path for path in relevant if matches_any(path, WORKFLOW_PATTERNS)], "is a workflow, an action definition or the zizmor configuration")],
        "packages": [([path for path in relevant if path in scripts["packages"]], "is a script or an input of the Dependabot coverage check"),
                     ([path for path in sorted(packages_definition) if path in changed], "is a check definition that can change coverage exclusions or execution"),
                     ([path for path in relevant if matches_any(path, manifest_patterns)], "is a package file or the Dependabot configuration"),
                     ([path for path in relevant if dependabot_coverage.is_solution(path)], "is a solution, which can cover the project files it lists")],
        "markdown": [([path for path in relevant if path in scripts["markdown"]], "is a script of the link check"),
                     ([path for path in sorted(markdown_definition) if path in changed], "is a check definition that can change link exclusions or execution"),
                     ([path for path in relevant if path.lower().endswith(".md")], "is a Markdown file"),
                     (removed, "was removed, which a link may point to")],
        "actionlint": [([path for path in relevant if path in scripts["actionlint"]], "is a script or an input of actionlint"),
                       ([path for path in relevant if matches_any(path, ("*.github/workflows/*", *ACTIONLINT_CONFIGS)) or path in local_actions], "is a workflow, referenced local action or actionlint configuration")],
        "zizmor": [([path for path in relevant if path in scripts["zizmor"]], "is a script or an input of zizmor"),
                   ([path for path in relevant if matches_any(path, ("*.github/workflows/*", "action.yml", "action.yaml", *CONSUMER_ZIZMOR_CONFIGS))], "is a workflow, an action definition or the zizmor configuration")],
        "reuse": [([path for path in changed if path in scripts["reuse"]], "is a script or an input of REUSE"),
                  ([path for path in changed if PurePosixPath(path).name == REUSE_CONFIG or path.startswith("LICENSES/") or path.endswith(".license")], "is the REUSE assignment or a licence text"),
                  ([path for path in changed if path in added_or_removed], "was added, renamed or removed"),
                  ([path for path in changed if path in reuse_tag_changed], "changed an SPDX or REUSE tag")],
    }
    none = {
        "workflows": "no changed file is a workflow, an action definition or the zizmor configuration",
        "packages": "no changed file is a package file, a solution or the Dependabot configuration",
        "markdown": "no changed file is a Markdown file and none was removed",
        "actionlint": "no changed file is an input of actionlint",
        "zizmor": "no changed file is an input of zizmor",
        "reuse": "no file was added, renamed or removed, and neither REUSE.toml nor LICENSES/ changed",
    }
    decisions = {}
    for name in CHECKS:
        hit = next(((paths[0], reason) for paths, reason in inputs[name] if paths), None)
        decisions[name] = (True, f"`{hit[0]}` {hit[1]}") if hit else (False, none[name])
    if not any(decisions[name][0] for name in ("actionlint", "zizmor")):
        decisions["workflows"] = (False, none["workflows"])
    return decisions


def decisions_between(root: Path, base: str, head: str, compare: str, definition: list[str], packages_definition: list[str], markdown_definition: list[str], ecosystems: Path) -> tuple[list[str] | None, dict[str, tuple[bool, str]]]:
    """The changed files between ``base`` and ``head`` and the decision of every check over them."""
    start = _resolve_start(root, base, head, compare)
    changed = None if start is None else changed_files(root, start, head, "direct")
    if changed is None:
        return None, decide_changes(None, definition, set(), set(), dependabot_coverage.load_ecosystems(ecosystems), root)
    changed_paths = set(changed)
    precise = [value for value in definition if "#" in value]
    global_definitions = [value for value in definition if "#" not in value]
    global_definitions.extend(definition_inputs_changed(root, start, head, precise, "--definition", changed_paths))
    return changed, decide_changes(changed, global_definitions, definition_inputs_changed(root, start, head, packages_definition, "--packages-definition", changed_paths), definition_inputs_changed(root, start, head, markdown_definition, "--markdown-definition", changed_paths), dependabot_coverage.load_ecosystems(ecosystems), root, comment_only_paths(root, start, head, changed), added_or_removed_files(root, start, head), reuse_tag_changed_files(root, start, head))


def _moved_digest(digests: tuple[str, ...], moved: frozenset[str] | None) -> str | None:
    """The first of a check's ``digests`` that moved; every digest counts as moved when ``moved`` is unknown."""
    return next((digest for digest in digests if moved is None or digest in moved), None)


def _spare_landing(decisions: dict[str, tuple[bool, str]], found: landing_lookup.Lookup, shared: landing_lookup.SharedLookup | None,
                   checks: dict[str, tuple[str, ...]], since_passed: frozenset[str] | None, between) -> tuple[dict[str, int], bool]:
    """Drop from ``decisions`` the checks that the landing's pull request spares it. Returns the passes taken over, by
    check with the run that earned each, and whether a check runs only because the tested digests are unreadable.
    ``between`` gives the decisions over the changes between two commits."""
    taken_over: dict[str, int] = {}
    passes = shared.passed_on_tree if shared is not None else {}
    since_tested = shared.moved_digests(found.tested_digests, use_given=True) if shared is not None else frozenset()
    tested_unreadable = False
    for name, digests in checks.items():
        if not decisions[name][0]:
            continue
        key = f"hygiene:{name}"
        spared = functools.partial(landing_lookup.spared, found, passed_on_tree=key in passes,
                                   affects=lambda base, head: between(base, head)[name][0],
                                   moved_since_passed=_moved_digest(digests, since_passed) is not None)
        why = spared(moved_since_tested=_moved_digest(digests, since_tested) is not None)
        if why == "taken-over":
            taken_over[name] = passes[key]
            decisions[name] = (False, f"takes over the pass of run {passes[key]} of pull request #{found.pull_request} on the same tree")
        elif why == "unaffected":
            decisions[name] = (False, f"only the change of pull request #{found.pull_request} can affect it, and its run {found.tested_run} passed")
        elif since_tested is None and spared(moved_since_tested=False) is not None:
            tested_unreadable = True
            decisions[name] = (True, f"`{digests[0]}` {TESTED_DIGEST_FALLBACK_SUFFIX}")
    return taken_over, tested_unreadable


def changes(root: Path, base: str, head: str, compare: str, definition: list[str], packages_definition: list[str], markdown_definition: list[str], ecosystems: Path, output: Path | None, summary: Path | None, lookup: Path | None = None, fallbacks_output: Path | None = None, shared_lookup: Path | None = None) -> int:
    """Write individual check decisions and the compatible ``workflows`` union for the workflow's gates. With
    ``shared_lookup``, a check also runs when one of its hygiene-check digests moved since the default branch's last
    passed run. With ``lookup``, a landing decides over every change since the last passed commit, runs every check
    without one, and leaves out the checks that its pull request spares it (``landing_lookup.spared``). With
    ``fallbacks_output``, write the hygiene fallbacks to running more as a JSON map of counts by reason: a check runs
    because the push lookup, the changed files, the shared or tested digests or the pull request's record cannot be
    read, and Gitleaks scans the full history because it cannot read its range (``gitleaks_fallback``, whose notice the
    Gitleaks step emits)."""
    inputs = (definition, packages_definition, markdown_definition, ecosystems)
    every_check = functools.partial(decide_changes, None, definition, set(), set(), dependabot_coverage.load_ecosystems(ecosystems), root)
    heading = None
    found: landing_lookup.Lookup | None = None
    fallbacks: dict[str, int] = {}

    def count_fallback(reason: str, detail: str) -> None:
        fallbacks[reason] = 1
        print(fallback_notice(reason, detail))

    @functools.cache
    def between(start: str, end: str) -> dict[str, tuple[bool, str]]:
        return decisions_between(root, start, end, "direct", *inputs)[1]

    if lookup is None:
        changed, decisions = decisions_between(root, base, head, compare, *inputs)
    else:
        try:
            found = landing_lookup.read_lookup(lookup)
        except landing_lookup.RecordError as error:
            heading = f"Push lookup could not be read: {error}."
            print(f"::notice title=push-lookup::{error}")
            changed, decisions = None, every_check()
        else:
            heading = f"Push lookup: `{found.case}`, {found.reason}; {landing_lookup.last_passed_text(found)}."
            if found.last_passed is None:
                changed = []
                decisions = {name: (run, "no last passed commit was found, so every check runs" if run else reason)
                             for name, (run, reason) in every_check().items()}
            else:
                changed, decisions = decisions_between(root, found.last_passed.commit, found.head, "direct", *inputs)
    if lookup is not None and found is None:
        count_fallback(UNREADABLE_PUSH_LOOKUP, "every hygiene check runs: the push lookup could not be read")
    elif changed is None:
        count_fallback(CHANGED_FILES_UNKNOWN, "every hygiene check runs: the changed files could not be determined")
    gitleaks_fell_back = gitleaks_fallback(root, base, head, compare, lookup)
    if gitleaks_fell_back is not None:
        fallbacks[gitleaks_fell_back[0]] = 1
    checks = {name: digests for name, digests in _check_digests(root).items() if name != "reuse" or has_reuse_config(root)}
    shared = _read_shared_lookup(shared_lookup) if shared_lookup is not None else None
    moved: frozenset[str] | None = frozenset()
    if shared_lookup is not None:
        moved = shared.moved_digests() if shared is not None else None
    uncompared = set()
    for name, digests in checks.items():
        digest = _moved_digest(digests, moved)
        if digest is not None and not decisions[name][0]:
            decisions[name] = (True, f"`{digest}` {SHARED_DIGEST_FALLBACK_SUFFIX}" if moved is None else f"`{digest}` digest moved")
            if moved is None:
                uncompared.add(name)
    taken_over: dict[str, int] = {}
    if found is not None:
        taken_over, tested_unreadable = _spare_landing(decisions, found, shared, checks, moved, between)
        if tested_unreadable:
            count_fallback(UNREADABLE_TESTED_DIGESTS, "hygiene checks run: the tested shared CI digests could not be read")
        if found.case == "identical" and shared is not None and shared.record_fallback and any(decisions[name][0] for name in checks):
            count_fallback(MISSING_PULL_REQUEST_RECORD.format(shared.record_fallback), "hygiene checks run: the passed results of the pull request could not be read")
    if any(decisions[name][0] for name in uncompared):
        count_fallback(UNREADABLE_SHARED_DIGESTS, "hygiene checks run: the shared CI digests could not be compared")
    if fallbacks_output is not None:
        fallbacks_output.parent.mkdir(parents=True, exist_ok=True)
        fallbacks_output.write_text(json.dumps(dict(sorted(fallbacks.items()))) + "\n", encoding="utf-8")
    if any(decisions[name][0] for name in ("actionlint", "zizmor")):
        if not decisions["workflows"][0]:
            first = next(name for name in ("actionlint", "zizmor") if decisions[name][0])
            decisions["workflows"] = (True, decisions[first][1])
    else:
        decisions["workflows"] = (False, decisions["workflows"][1] if not decisions["workflows"][0] else "no check of actionlint and zizmor runs")
    lines = ["## Hygiene checks for this change", ""]
    if heading is not None:
        lines += [heading, ""]
    lines.append("The changed files could not be determined." if changed is None else f"{len(changed)} changed file{'' if len(changed) == 1 else 's'}.")
    lines += ["", "| Checks | Run | Reason |", "| --- | --- | --- |"]
    for name, label in (("workflows", "actionlint, zizmor"), ("actionlint", "actionlint"), ("zizmor", "zizmor"), ("packages", "Dependabot coverage"), ("markdown", "Relative links"), ("reuse", "REUSE")):
        decided, reason = decisions[name]
        print(f"{name}={'true' if decided else 'false'}: {reason}")
        lines.append(f"| {label} | {'yes' if decided else 'no'} | {reason} |")
    lines.append("| Gitleaks | yes | every event |")
    if output is not None:
        with output.open("a", encoding="utf-8") as handle:
            handle.write("".join(f"{name}={'true' if decided else 'false'}\n" for name, (decided, _) in decisions.items()))
            if found is not None:
                handle.write(f"taken-over={json.dumps(taken_over, separators=(',', ':'))}\n")
    if summary is not None:
        with summary.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The command line of this script; the part's tests parse the workflow's invocations with it."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subcommands = parser.add_subparsers(dest="check", required=True)
    for name in ("actionlint", "zizmor", "gitleaks", "reuse"):
        subcommand = subcommands.add_parser(name)
        subcommand.add_argument("--tools", type=Path)
        subcommand.add_argument("--root", type=Path, default=Path("."))
    subcommands.choices["zizmor"].add_argument("--persona", default="")
    subcommands.choices["zizmor"].add_argument("--policy", type=Path, default=ZIZMOR_POLICY)
    gitleaks_parser = subcommands.choices["gitleaks"]
    gitleaks_parser.add_argument("--config", default="")
    gitleaks_parser.add_argument("--baseline", default="")
    gitleaks_parser.add_argument("--base", default="")
    gitleaks_parser.add_argument("--head", default="")
    gitleaks_parser.add_argument("--compare", choices=("merge-base", "direct"), default="direct")
    gitleaks_parser.add_argument("--lookup", type=Path)
    gitleaks_parser.add_argument("--pins", type=Path)
    gitleaks_parser.add_argument("--marker", type=Path)
    gitleaks_parser.add_argument("--record-marker", type=Path)
    gitleaks_parser.add_argument("--github-output", type=Path)
    coverage = subcommands.add_parser("coverage")
    coverage.add_argument("--root", type=Path, default=Path("."))
    coverage.add_argument("--ecosystems", type=Path, default=dependabot_coverage.ECOSYSTEMS_PATH)
    coverage.add_argument("--exclude", action="append", default=[])
    coverage.add_argument("--exclude-from")
    linking = subcommands.add_parser("links")
    linking.add_argument("--root", type=Path, default=Path("."))
    linking.add_argument("--exclude", action="append", default=[])
    linking.add_argument("--exclude-from")
    linking.add_argument("--summary", type=Path)
    deciding = subcommands.add_parser("changes")
    deciding.add_argument("--root", type=Path, default=Path("."))
    deciding.add_argument("--base", default="", help="the previous head of a push, or the base commit of a pull request")
    deciding.add_argument("--head", default="", help="the pushed commit, or the head commit of a pull request")
    deciding.add_argument("--compare", choices=("merge-base", "direct"), default="direct")
    deciding.add_argument("--definition", action="append", default=[], help="a glob or PATH#SELECTOR shared by every check (repeatable)")
    deciding.add_argument("--packages-definition", action="append", default=[], help="PATH#SELECTOR that can change coverage; INPUT, step:ID, key:DOTTED.PATH or value:DOTTED.PATH (repeatable)")
    deciding.add_argument("--markdown-definition", action="append", default=[], help="PATH#SELECTOR that can change links; INPUT, step:ID, key:DOTTED.PATH or value:DOTTED.PATH (repeatable)")
    deciding.add_argument("--ecosystems", type=Path, default=dependabot_coverage.ECOSYSTEMS_PATH)
    deciding.add_argument("--lookup", type=Path, help="the push lookup of a push or dispatch run, in place of --base and --head")
    deciding.add_argument("--shared-lookup", type=Path, help="the shared CI digests lookup written by suite_selection.py shared-lookup")
    deciding.add_argument("--github-output", type=Path)
    deciding.add_argument("--summary", type=Path)
    deciding.add_argument("--fallbacks", type=Path, help="the JSON file of the hygiene fallbacks to running more, counted by reason, for plan.py plan")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    if arguments.check == "changes":
        if arguments.lookup is not None and (arguments.base or arguments.head):
            parser.error("changes takes --lookup without --base and --head")
        try:
            return changes(arguments.root.resolve(), arguments.base, arguments.head, arguments.compare, arguments.definition, arguments.packages_definition, arguments.markdown_definition,
                           arguments.ecosystems, arguments.github_output, arguments.summary, arguments.lookup,
                           arguments.fallbacks, arguments.shared_lookup)
        except ValueError as error:
            print(f"::error::{error}", file=sys.stderr)
            return 2
    if arguments.check == "coverage":
        passthrough = ["--root", str(arguments.root), "--ecosystems", str(arguments.ecosystems)]
        for exclude in arguments.exclude:
            passthrough += ["--exclude", exclude]
        if arguments.exclude_from:
            passthrough += ["--exclude-from", arguments.exclude_from]
        return dependabot_coverage.main(passthrough)
    if arguments.check == "links":
        return link_check.check(arguments.root.resolve(), link_check.read_exclusions(arguments.exclude, arguments.exclude_from), arguments.summary)
    root = arguments.root.resolve()
    tools = arguments.tools.resolve() if arguments.tools else None
    try:
        if arguments.check == "actionlint":
            return actionlint(root, tools)
        if arguments.check == "zizmor":
            return zizmor(root, tools, arguments.persona, arguments.policy)
        if arguments.check == "reuse":
            return reuse(root, tools)
        return gitleaks(root, tools, arguments.config, arguments.baseline, arguments.base, arguments.head, arguments.compare,
                        arguments.lookup, arguments.pins, arguments.marker, arguments.record_marker, arguments.github_output)
    except ToolMissing as error:
        print(f"::error::{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
