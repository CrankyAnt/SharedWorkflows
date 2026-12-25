"""Why a check runs: the causes that the plan document records for each unit and pipeline part.

The suite selection and the plan of the parts give every selected check a list of ``Cause``. The summary texts and the
counted fallbacks follow from that list, and the Measurement judges avoidable work by the kinds in it.

A row of the plan document, for a unit, a part, a PowerShell script or a language step, holds ``run`` and either
``causes``, when the check was selected, or ``reason``, why it was not. A selected check that took over a pass has
``reused`` and, in ``reused-run``, the run that earned the pass.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import NamedTuple

CHANGED_FILE = "changed-file"
MOVED_DIGEST = "moved-digest"
UNKNOWN_INPUTS = "unknown-inputs"
CHANGED_FILES_UNKNOWN = "changed-files-unknown"
DIGESTS_UNKNOWN = "digests-unknown"
NO_LAST_PASSED_COMMIT = "no-last-passed-commit"
UNREADABLE_WORKFLOW = "unreadable-workflow"
CUSTOM_FORMATTER = "custom-formatter"
UNREADABLE_CONFIGURATION = "unreadable-configuration"
ALWAYS = "always"
SWITCHED_ON = "switched-on"
FULL_RECORDING = "full-recording"

# The kinds that say that nothing states all inputs of the check, so that it runs on every change.
INPUTS_UNKNOWN_KINDS = frozenset({UNKNOWN_INPUTS, CUSTOM_FORMATTER, UNREADABLE_CONFIGURATION})
# The field of the document that names what the cause is about.
SUBJECTS = {CHANGED_FILE: "file", MOVED_DIGEST: "digest", DIGESTS_UNKNOWN: "digest", CUSTOM_FORMATTER: "file", UNREADABLE_CONFIGURATION: "file"}


class Cause(NamedTuple):
    """One cause: its kind, the changed file or the digest that it is about, and what makes that a cause."""

    kind: str
    subject: str = ""
    why: str = ""

    def document(self) -> dict[str, str]:
        subject = {SUBJECTS[self.kind]: self.subject} if self.subject else {}
        return {"kind": self.kind, **subject, **({"why": self.why} if self.why else {})}

    @property
    def text(self) -> str:
        if self.kind == CHANGED_FILE:
            return f"`{self.subject}` {self.why or 'changed'}"
        if self.kind == MOVED_DIGEST:
            return f"`{self.subject}` digest moved"
        if self.kind == DIGESTS_UNKNOWN:
            return f"`{self.subject}` digest could not be compared" if self.subject else "the shared CI digests could not be compared"
        if self.kind == CUSTOM_FORMATTER:
            return f"`{self.subject}` configures a custom formatter"
        if self.kind == UNREADABLE_CONFIGURATION:
            return f"`{self.subject}` could not be read" if self.subject else "the active configuration files could not be read"
        text = {UNKNOWN_INPUTS: "inputs unknown", CHANGED_FILES_UNKNOWN: "the changed files are unknown",
                NO_LAST_PASSED_COMMIT: "no last passed commit was found", UNREADABLE_WORKFLOW: "the calling workflow could not be read",
                ALWAYS: "always runs", SWITCHED_ON: "switched on", FULL_RECORDING: "the full recording runs every entry file"}[self.kind]
        return f"{text}: {self.why}" if self.why else text


def merged(*groups: Iterable[Cause]) -> tuple[Cause, ...]:
    """The causes of ``groups`` in order, one per kind and subject."""
    found: dict[tuple[str, str], Cause] = {}
    for group in groups:
        for cause in group:
            found.setdefault((cause.kind, cause.subject), cause)
    return tuple(found.values())


def documents(causes: Iterable[Cause]) -> list[dict[str, str]]:
    return [cause.document() for cause in causes]


def read_causes(row: dict) -> tuple[Cause, ...]:
    """The causes in a row of the plan document."""
    return tuple(Cause(item["kind"], item.get(SUBJECTS.get(item["kind"], ""), ""), item.get("why", "")) for item in row.get("causes", ()))


def causes_text(causes: Sequence[Cause]) -> str:
    more = len(causes) - 1
    return causes[0].text + (f" and {more} more cause{'' if more == 1 else 's'}" if more else "")


def row_text(row: dict) -> str:
    """What a summary says about a row of the plan document."""
    if "reused-run" in row:
        return f"takes over the pass of run {row['reused-run']}"
    if "combined-into" in row:
        return f"combined into {row['combined-into']}"
    causes = read_causes(row)
    return causes_text(causes) if causes else str(row.get("reason", ""))
