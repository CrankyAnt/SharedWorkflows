"""Whether a change of the ignore rules can reveal or hide a file, for the selection and for the takeover of a pass.

A recording drops the untracked paths that the tracked ``.gitignore`` files match, so the stored lists hold no read of
them. A change that can reveal such a path, or that hides a tracked one, therefore affects every unit. The selection asks
``affecting_change`` about two commits, and the takeover of a stored pass about the rules that the pass ran under and those
of the tested tree. Git does the matching, in an empty repository without any other ignore source.
"""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from causes import CHANGED_FILE, Cause
from suite_list import SuiteListError, is_ignore_file, revision_text

FORCED = "was added and is matched by the ignore rules of the head commit"

Patterns = dict[str, tuple[str, ...]]  # the patterns of each ignore file by its path, in their order


@dataclass(frozen=True)
class IgnoreState:
    """The ignore rules of one tree and the tracked paths that they match."""

    files: tuple[tuple[str, tuple[str, ...]], ...]
    matched: tuple[str, ...]

    def document(self) -> dict:
        return {"files": {path: list(patterns) for path, patterns in self.files}, "matched": list(self.matched)}


def parse_state(raw: object) -> IgnoreState | None:
    """The state that ``IgnoreState.document`` wrote, or None when ``raw`` is none."""
    def texts(value: object) -> bool:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)

    if not isinstance(raw, dict) or not isinstance(raw.get("files"), dict) or not all(map(texts, [*raw["files"].values(), raw.get("matched")])):
        return None
    return IgnoreState(tuple(sorted((path, tuple(patterns)) for path, patterns in raw["files"].items())), tuple(raw["matched"]))


def ignore_state(root: Path, revision: str, tracked: Collection[str]) -> IgnoreState:
    """The state of a revision whose tracked paths are ``tracked``."""
    files = {path: _patterns(revision_text(root, revision, path) or "") for path in sorted(tracked) if is_ignore_file(path)}
    return IgnoreState(tuple(files.items()), tuple(sorted(matched_paths(files, tracked))))


def affecting_change(before: IgnoreState, after: IgnoreState, tracked: Collection[str]) -> Cause | None:
    """Why going from one state to another can reveal or hide a file, or None when it only adds patterns without negation
    that match no path of ``tracked``, the paths tracked before or after the change."""
    old, new = dict(before.files), dict(after.files)
    added: Patterns = {}
    for path in sorted(old.keys() | new.keys()):
        extra = _added_patterns(old.get(path, ()), new.get(path, ()))
        if extra is None:
            return Cause(CHANGED_FILE, path, "is a tracked ignore file: a pattern was removed or moved")
        negation = next((pattern for pattern in extra if pattern.startswith("!")), None)
        if negation is not None:
            return Cause(CHANGED_FILE, path, f"is a tracked ignore file: the negation `{negation}` was added")
        if extra:
            added[path] = extra
    # Git and the recording on Windows match without regard to case.
    hidden = matched_paths(added, tracked) | matched_paths(added, tracked, ignore_case=True)
    if hidden:
        return Cause(CHANGED_FILE, next(iter(added)), f"is a tracked ignore file: an added pattern matches the tracked `{min(hidden)}`")
    forced = set(after.matched) - set(before.matched)
    return Cause(CHANGED_FILE, min(forced), FORCED) if forced else None


def matched_paths(files: Patterns, paths: Collection[str], *, ignore_case: bool = False) -> set[str]:
    """The ``paths`` that Git ignores under the patterns of ``files``, tracked or not."""
    if not paths or not any(files.values()):
        return set()
    with tempfile.TemporaryDirectory(prefix="ignore-") as folder:
        for path, patterns in files.items():
            target = Path(folder, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes("".join(f"{pattern}\n" for pattern in patterns).encode("utf-8"))
        _git(folder, "init", "-q", "--template=")
        # Git reads a path that starts with a colon as a pathspec, so each path starts with "./".
        listed = _git(folder, "-c", "core.excludesFile=", "-c", f"core.ignoreCase={str(ignore_case).lower()}", "check-ignore", "--no-index",
                      "--stdin", "-z", text="".join(f"./{path}\0" for path in paths))
    return {path[2:] for path in listed.split("\0") if path}


def _git(folder: str, *arguments: str, text: str = "") -> str:
    completed = subprocess.run(["git", "--git-dir", str(Path(folder, ".git")), "--work-tree", folder, *arguments], cwd=folder,
                               input=text.encode("utf-8"), capture_output=True, check=False)
    if completed.returncode not in ((0, 1) if "check-ignore" in arguments else (0,)):
        raise SuiteListError(f"the ignore rules could not be matched: {completed.stderr.decode('utf-8', errors='replace').strip()}")
    return completed.stdout.decode("utf-8")


def _patterns(text: str) -> tuple[str, ...]:
    """The lines of an ignore file that Git reads as patterns."""
    lines = (line.removesuffix("\r") for line in text.removeprefix("\ufeff").split("\n"))
    return tuple(line for line in lines if line.strip(" ") and not line.startswith("#"))


def _added_patterns(old: tuple[str, ...], new: tuple[str, ...]) -> tuple[str, ...] | None:
    """The patterns that ``new`` adds to ``old``, or None when it lacks one or holds them in another order."""
    added, position = [], 0
    for pattern in new:
        if position < len(old) and pattern == old[position]:
            position += 1
        else:
            added.append(pattern)
    return tuple(added) if position == len(old) else None
