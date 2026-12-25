"""The Linux side of the recording step: its strace command, the per-user cache of each entry file, and the reading of
a trace into file events. Only a recording on Linux loads this module, so only the digest of that platform covers it
(``PLATFORM_FILES`` in ``recording_modules.py``)."""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

from recorded_events import ENVIRONMENT, Event, RecordingError, normalize, resolve

PROCESS_CALLS = ("execve", "execveat", "chdir", "fchdir", "clone", "clone3", "fork", "vfork")
MID_SET = ("open", "openat", "openat2", "getdents", "getdents64", "access", "faccessat", "faccessat2",
           "stat", "lstat", "newfstatat", "statx", "readlink", "readlinkat") + PROCESS_CALLS
WIDE_SET = MID_SET
TRACE_SETS = {"mid": MID_SET, "wide": WIDE_SET}
STRACE = ("strace", "-f", "--seccomp-bpf", "-qq", "-y", "-s", "4096")
# An exec's environment is printed in full, so that check sees the pathspec variables of a git process; exec then keeps
# only those variables of each environment in the trace.
FULL_EXEC_ENVIRONMENT = ("-e", "abbrev=!execve,execveat")
SYSTEM_PREFIXES = ("/usr/", "/lib", "/etc/", "/proc/", "/sys/", "/dev/", "/run/", "/var/", "/bin/", "/sbin/", "/snap/", "/opt/")
OPENS = frozenset({"open", "openat", "openat2"})
STATS = frozenset({"stat", "lstat", "newfstatat", "statx"})
PROBES = frozenset({"access", "faccessat", "faccessat2"})
READLINKS = frozenset({"readlink", "readlinkat"})
EXECS = frozenset({"execve", "execveat"})
FORKS = frozenset({"clone", "clone3", "fork", "vfork"})
LISTINGS = frozenset({"getdents", "getdents64"})
AT_CALLS = frozenset({"openat", "openat2", "newfstatat", "statx", "faccessat", "faccessat2", "readlinkat", "execveat"})
ABSENT_ERRORS = ("ENOENT", "ENOTDIR")
WRITE_FLAGS = ("O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND", "O_TMPFILE")
STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
# The environment variables that change how Git reads pathspecs or replace refs.
GIT_ENV_VARIABLES = frozenset({"GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
                               "GIT_NO_REPLACE_OBJECTS"})
USER_CACHE = "user-cache"


def snapshot_user_cache(output: Path) -> Path:
    """Snapshot the job's Linux per-user cache into ``output / USER_CACHE`` after the setups finish."""
    snapshot = output / USER_CACHE
    job_env = json.loads((output / ENVIRONMENT).read_text(encoding="utf-8"))
    copy_user_cache(user_cache_source(job_env), snapshot, exclude=output)
    return snapshot


def prepare_user_cache(output: Path, work: Path, base: dict[str, str]) -> Path:
    """Prepare one unit's per-user cache under ``work / USER_CACHE`` from the post-setup snapshot or ``base``."""
    user_cache = work / USER_CACHE
    job_env = json.loads((output / ENVIRONMENT).read_text(encoding="utf-8"))
    snapshot = output / USER_CACHE
    source = user_cache_source(base)
    if snapshot.is_dir() and source == user_cache_source(job_env):
        source = snapshot
    copy_user_cache(source, user_cache, exclude=output)
    return user_cache


def user_cache_source(environment: dict[str, str]) -> Path | None:
    """The Linux per-user cache directory for ``environment``: ``XDG_CACHE_HOME`` when set to an absolute path,
    otherwise ``$HOME/.cache``."""
    configured = environment.get("XDG_CACHE_HOME", "")
    if configured and os.path.isabs(configured):
        return Path(configured)
    home = environment.get("HOME", "")
    if home:
        return Path(home) / ".cache"
    try:
        return Path.home() / ".cache"
    except RuntimeError:
        return None


def copy_user_cache(source: Path | None, destination: Path, *, exclude: Path | None = None) -> None:
    """Create ``destination`` as an independent copy of ``source`` when it exists as a directory, or an empty
    directory otherwise. Preserves symlinks and skips non-regular special files and ``exclude`` when it lies inside
    ``source``."""
    if source is None or not source.is_dir():
        destination.mkdir(parents=True, exist_ok=True)
        return
    resolved_exclude = exclude.resolve() if exclude is not None else None

    def ignore(directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        current = Path(directory)
        for name in names:
            candidate = current / name
            try:
                mode = os.lstat(candidate).st_mode
            except OSError:
                ignored.add(name)
                continue
            if stat.S_ISLNK(mode):
                continue
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                ignored.add(name)
                continue
            if resolved_exclude is not None and stat.S_ISDIR(mode) and candidate.resolve() == resolved_exclude:
                ignored.add(name)
        return ignored

    shutil.copytree(source, destination, symlinks=True, ignore=ignore, dirs_exist_ok=True)


def array_spans(text: str) -> list[tuple[int, int]]:
    """The spans of the arrays in the arguments of a strace call, each from its ``[`` to its ``]`` outside the quoted
    strings."""
    spans: list[tuple[int, int]] = []
    start, quoted, index = None, False, 0
    while index < len(text):
        character = text[index]
        if quoted:
            if character == "\\":
                index += 1
            elif character == '"':
                quoted = False
        elif character == '"':
            quoted = True
        elif character == "[":
            start = index
        elif character == "]" and start is not None:
            spans.append((start, index + 1))
            start = None
        index += 1
    return spans


def with_git_env_variables_only(line: str) -> str:
    """A strace line with only the Git pathspec and replace-ref variables left in the environment of an exec."""
    space = line.find(" ")
    paren = line.find("(", space + 1)
    if space <= 0 or paren < 0 or line[space + 1:paren].strip() not in EXECS:
        return line
    spans = array_spans(line[paren:])
    if len(spans) < 2:
        return line
    start, end = paren + spans[1][0], paren + spans[1][1]
    kept = [item for item in STRING.findall(line[start:end]) if is_git_env_variable(unescape(item))]
    return line[:start] + "[" + ", ".join(f'"{item}"' for item in kept) + "]" + line[end:]


def is_git_env_variable(entry: str) -> bool:
    """Whether an environment entry ``<name>=<value>`` sets a kept Git environment variable."""
    return entry.split("=", 1)[0] in GIT_ENV_VARIABLES


def keep_git_env_variables(trace: Path) -> None:
    """Keep only the Git pathspec and replace-ref variables in the environment of each exec in ``trace``."""
    kept = trace.with_name(trace.name + ".kept")
    with trace.open("r", encoding="utf-8", errors="surrogateescape") as source, \
            kept.open("w", encoding="utf-8", errors="surrogateescape", newline="") as target:
        for line in source:
            target.write(with_git_env_variables_only(line))
    kept.replace(trace)


def unescape(text: str) -> str:
    if "\\" not in text:
        return text
    try:
        return bytes(text, "latin-1").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return text


def descriptor_path(argument: str) -> str | None:
    """The path that ``-y`` prints for a descriptor argument such as ``3</dir>`` or ``AT_FDCWD</cwd>``."""
    start = argument.find("<")
    if start < 0 or not argument.endswith(">"):
        return None
    return argument[start + 1:-1]


def fork_parents(trace: Path) -> dict[str, str]:
    """The parent of each process that a clone or fork in one strace output returns, by the first such return."""
    parents: dict[str, str] = {}
    with trace.open("r", encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            pid, _, body = raw.partition(" ")
            body = body.strip()
            call = body[len("<... "):].split(" ", 1)[0] if body.startswith("<... ") else body.split("(", 1)[0]
            if pid.isdigit() and call in FORKS and " = " in body:
                child = body.rsplit(" = ", 1)[1].split(" ", 1)[0]
                if child.isdigit() and child != "0":
                    parents.setdefault(child, pid)
    return parents


def parse_trace(trace: Path, keep: tuple[str, ...], start: str) -> list[Event]:
    """The file events of one strace output, by string operations. Lines whose path lies under a system directory are
    skipped first, unless the path lies under one of ``keep`` (the checkout and the temporary directory). ``start`` is the
    working directory of the recorded command. A listing is the first ``getdents`` call on a descriptor since the open
    that returned it. A process whose own lines come before its parent's clone or fork return starts in the parent's
    working directory, which the parent cannot change before that return."""
    skip = tuple(prefix for prefix in SYSTEM_PREFIXES if not any((path + "/").startswith(prefix) for path in keep))
    parents = fork_parents(trace)
    cwd: dict[str, str] = {}
    executable: dict[str, str] = {}
    pending: dict[str, str] = {}
    listed: set[tuple[str, str]] = set()  # (process, descriptor) of each listing since the descriptor's open
    events: list[Event] = []
    with trace.open("r", encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            space = raw.find(" ")
            pid = raw[:space]
            if space <= 0 or not pid.isdigit():
                continue
            body = raw[space + 1:].strip()
            if body.endswith("<unfinished ...>"):
                pending[pid] = body[:-len("<unfinished ...>")].rstrip()
                continue
            if body.startswith("<... "):
                resumed = body.find(" resumed>")
                if resumed < 0 or pid not in pending:
                    continue
                body = pending.pop(pid) + body[resumed + len(" resumed>"):]
            paren = body.find("(")
            if paren <= 0:
                continue
            call = body[:paren]
            if call not in OPENS and call not in STATS and call not in PROBES and call not in READLINKS and call not in EXECS \
                    and call not in FORKS and call not in LISTINGS and call not in ("chdir", "fchdir"):
                continue
            rest = body[paren + 1:]
            if skip and (call in OPENS or call in STATS or call in PROBES):
                quote = rest.find('"')
                if quote >= 0 and rest.startswith(skip, quote + 1):
                    continue
            equals = rest.rfind(" = ")
            head = rest[:equals].rstrip() if equals >= 0 else ""
            if not head.endswith(")"):
                continue
            arguments, result = head[:-1], rest[equals + 3:]
            value = result.split(" ", 1)[0]
            returned = value[:value.find("<")] if "<" in value else value
            if not (returned.lstrip("-").isdigit() or returned == "?"):
                continue
            ok = returned != "-1"
            error = result.split(" ", 2)[1] if not ok and " " in result else None
            if ok and call in OPENS:
                listed.discard((pid, returned))
            unplaced, ancestor = [], pid
            while ancestor not in cwd and ancestor in parents and ancestor not in unplaced:
                unplaced.append(ancestor)
                ancestor = parents[ancestor]
            for child in reversed(unplaced):
                cwd[child] = cwd.get(parents[child], start)
                executable.setdefault(child, executable.get(parents[child], "?"))
            here = cwd.get(pid, start)
            if call in FORKS:
                if ok and returned.isdigit() and returned != "0":
                    # A child whose own lines came first has its place already; otherwise it starts here, whatever
                    # the parent does after this return.
                    cwd.setdefault(returned, here)
                    executable.setdefault(returned, executable.get(pid, "?"))
                continue
            if call == "fchdir":
                path = descriptor_path(arguments.strip())
                if ok and path:
                    cwd[pid] = normalize(path)
                continue
            first = arguments.split(",", 1)[0].strip()
            base = None
            if call in AT_CALLS:
                base = descriptor_path(first)
                if base is not None and first.startswith("AT_FDCWD"):
                    cwd[pid] = here = normalize(base)
                tail = arguments.split(",", 1)[1] if "," in arguments else ""
                found = STRING.search(tail)
                flags = tail
            else:
                found = STRING.match(arguments.strip())
                flags = arguments
            if call in LISTINGS:
                path = descriptor_path(first)
                descriptor = (pid, first.split("<", 1)[0])
                if ok and path and descriptor not in listed:
                    listed.add(descriptor)
                    events.append(Event(pid, executable.get(pid, "?"), "list", normalize(path), cwd=here))
                continue
            if found is None:
                continue
            name = unescape(found.group(1))
            if base is None:
                base = here
            path = normalize(base) if name == "" and "AT_EMPTY_PATH" in flags else resolve(base, name)
            if call == "chdir":
                if ok:
                    cwd[pid] = path
                continue
            if call in EXECS:
                if ok:
                    executable[pid] = posixpath.basename(path)
                    arrays = [arguments[start:end] for start, end in array_spans(arguments)]
                    argv = [unescape(item) for item in STRING.findall(arrays[0])] if arrays else []
                    environment = tuple(unescape(item) for item in STRING.findall(arrays[1])) if len(arrays) > 1 else None
                    events.append(Event(pid, executable[pid], "exec", path, here, tuple(argv), environment))
                elif error in ABSENT_ERRORS:
                    events.append(Event(pid, executable.get(pid, "?"), "exec-absent", path, cwd=here))
                continue
            program = executable.get(pid, "?")
            if call in OPENS:
                is_write = any(flag in flags for flag in WRITE_FLAGS)
                if ok:
                    target = descriptor_path(result.strip())
                    resolved_target = normalize(target) if target is not None and target.startswith("/") and not target.endswith(" (deleted)") else None
                    if is_write:
                        events.append(Event(pid, program, "write", path, cwd=here))
                        if resolved_target is not None and resolved_target != path:
                            events.append(Event(pid, program, "write", resolved_target, cwd=here))
                    if not is_write or ("O_RDWR" in flags and "O_TRUNC" not in flags):
                        kind = "diropen" if "O_DIRECTORY" in flags else "read"
                        events.append(Event(pid, program, kind, path, cwd=here))
                        if resolved_target is not None and resolved_target != path:
                            events.append(Event(pid, program, kind, resolved_target, cwd=here))
                elif error in ABSENT_ERRORS and not is_write:
                    events.append(Event(pid, program, "absent", path, cwd=here))
            elif call in STATS:
                if ok:
                    events.append(Event(pid, program, "statdir" if "S_IFDIR" in arguments else "stat", path, cwd=here))
                elif error in ABSENT_ERRORS:
                    events.append(Event(pid, program, "absent", path, cwd=here))
            elif call in PROBES or call in READLINKS:
                if ok or error == "EINVAL":
                    events.append(Event(pid, program, "exists", path, cwd=here))
                elif error in ABSENT_ERRORS:
                    events.append(Event(pid, program, "absent", path, cwd=here))
    return events


def parse_unit(arguments: tuple[str, tuple[str, ...], str]) -> list[Event]:
    trace, keep, start = arguments
    path = Path(trace)
    return parse_trace(path, keep, start) if path.is_file() else []


def find_tool(environment: dict[str, str]) -> str:
    """The ``strace`` of the job's environment."""
    tool = shutil.which("strace", path=environment.get("PATH", ""))
    if tool is None:
        raise RecordingError("strace is not on PATH; the recording step needs strace on Linux and installs nothing")
    return tool


def recorder(settings: dict, trace: Path) -> list[str]:
    """The command that runs a unit under strace and writes its trace to ``trace``."""
    calls = ",".join("?" + call for call in TRACE_SETS[settings["trace_set"]])
    return [settings["strace"], *STRACE[1:], "-o", str(trace), "-e", "trace=" + calls, *FULL_EXEC_ENVIRONMENT, "--"]


def recorder_record(command: list[str]) -> list[str]:
    """What a unit's record keeps of its ``recorder`` command: without the trace file and the paths of this machine."""
    return [*STRACE, *command[len(STRACE) + 2:-1]]


def terminate_process_tree(process: subprocess.Popen) -> None:
    """Kill ``process`` and every descendant it started."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        if process.poll() is None:
            process.kill()


def process_elapsed_seconds() -> float | None:
    """Wall seconds elapsed since the OS created this process, or None when unavailable."""
    try:
        boottime_clock = getattr(time, "CLOCK_BOOTTIME", None)
        if boottime_clock is None:
            return None
        stat_text = Path("/proc/self/stat").read_text(encoding="utf-8")
        fields = stat_text[stat_text.rindex(")") + 2:].split()
        start_ticks = int(fields[19])
        clk_tck = os.sysconf("SC_CLK_TCK")
        if clk_tck <= 0:
            return None
        return max(0.0, time.clock_gettime(boottime_clock) - start_ticks / clk_tck)
    except (AttributeError, IndexError, OSError, ValueError):
        return None
