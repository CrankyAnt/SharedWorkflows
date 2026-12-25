"""The file events that a recording holds, in the one form that the reader of each platform gives them and that
``recording.py`` classifies, with the path forms and the error that they share."""

from __future__ import annotations

import re
from dataclasses import dataclass

ENVIRONMENT = "environment.json"  # the job's environment before its setups, in the output directory


class RecordingError(Exception):
    """The recording or its inputs cannot be used; the message says why."""


@dataclass(frozen=True)
class Event:
    pid: str
    executable: str  # the base name of the program the process ran when it made the call
    # read, exec, exec-absent, stat, statdir, exists, absent, diropen, list (one per listing of a directory); on Windows an
    # enumeration of one literal name that finds it is a stat
    kind: str
    path: str  # absolute and normalized
    cwd: str | None = None  # the working directory the recording knows for the event's process, None where it knows none
    # Of an exec: the argument vector, its absolute paths in the form of ``path``; None when the recording lacks it.
    arguments: tuple[str, ...] | None = ()
    # Of an exec: the entries of its environment that the trace keeps, the pathspec variables; None when the recording
    # lacks its environment.
    environment: tuple[str, ...] | None = None


def normalize(path: str) -> str:
    parts: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if parts:
                parts.pop()
            continue
        parts.append(segment)
    return "/" + "/".join(parts)


def resolve(base: str, path: str) -> str:
    return normalize(path if path.startswith("/") else base + "/" + path)


def dos_form(path: str) -> str:
    """``D:\\dir\\name`` as ``/D:/dir/name``; a path without a drive keeps its own form with forward slashes."""
    return normalize("/" + path.replace("\\", "/"))


def program_name(path: str) -> str:
    """The base name of a Windows program as an executable name, without ``.exe``, in lower case."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


ESCAPES = {"\\": "\\", "t": "\t", "n": "\n", "r": "\r"}


def unescape_field(text: str) -> str:
    """A field of the neutral event file or of a lookup report with its escaped backslashes, tabs and line breaks restored."""
    return re.sub(r"\\(.)", lambda found: ESCAPES.get(found.group(1), found.group(0)), text)
