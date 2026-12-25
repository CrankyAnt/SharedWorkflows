"""The Windows side of the recording step: the live Kernel-File ETW session of the committed consumer, and the reading
of its neutral event file into file events. Only a recording on Windows loads this module, so only the digest of that
platform covers it (``PLATFORM_FILES`` in ``recording_modules.py``)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from recorded_events import Event, RecordingError, dos_form, program_name, unescape_field

CONSUMER = Path(__file__).resolve().parent / "etw-consumer" / "build" / "EtwConsumer.dll"
ETW_SESSION = "shared-ci-recording"
ETW_EVENTS = "events.tsv"
ETW_WAIT_SECONDS = 60
ETW_SUMMARY = re.compile(r"drained_ms=(\d+) events=(\d+) lines=(\d+) lost=(-?\d+)")
WILDCARDS = frozenset('*?<>"')
# The event kinds of the consumer's opens; an attribute-only open, such as CPython's stat, is a stat, as on Linux.
ETW_KINDS = {"open": "read", "openattr": "stat", "opendir": "diropen", "write": "write", "absent": "absent"}
MAIN_STREAM = "::$DATA"
WINDOWS_SYSTEM_PREFIXES = ("windows", "programdata/microsoft/crypto")
WINDOWS_USER_CACHE_SUBPATHS = (
    "/appdata/locallow/microsoft/cryptneturlcache",
    "/appdata/roaming/microsoft/systemcertificates",
)


def dos_devices() -> dict[str, str]:
    """The NT device of every drive letter, such as ``\\Device\\HarddiskVolume3`` for ``D:``."""
    import ctypes

    kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
    devices = {}
    mask = kernel.GetLogicalDrives()
    for index in range(26):
        if mask & (1 << index):
            drive = chr(ord("A") + index) + ":"
            buffer = ctypes.create_unicode_buffer(1024)
            if kernel.QueryDosDeviceW(drive, buffer, len(buffer)):
                devices[buffer.value] = drive
    return devices


def running_processes() -> set[int]:
    """The ids of the processes that run now."""
    import ctypes
    from ctypes import wintypes

    enumerate_processes = ctypes.WinDLL("kernel32", use_last_error=True).K32EnumProcesses  # type: ignore[attr-defined]
    enumerate_processes.argtypes = (ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    size, used = 4096, wintypes.DWORD()
    while True:
        ids = (wintypes.DWORD * size)()
        if not enumerate_processes(ids, ctypes.sizeof(ids), ctypes.byref(used)):
            raise RecordingError(f"the running processes cannot be listed: {ctypes.FormatError(ctypes.get_last_error())}")  # type: ignore[attr-defined]
        if used.value < ctypes.sizeof(ids):
            return set(ids[:used.value // ctypes.sizeof(wintypes.DWORD)])
        size *= 2


def device_path(path: str, devices: dict[str, str]) -> str:
    drives = {drive.upper(): device for device, drive in devices.items()}
    device = drives.get(path[:2].upper())
    if device is None:
        raise RecordingError(f"{path} lies on no drive with an NT device")
    return device + path[2:]


def start_session(output: Path, root: Path, dotnet: str, environment: dict[str, str], git_directories: list[str]) -> dict:
    """Start the ETW consumer on the checkout, its Git directories and the output directory, wait until its session runs
    and return the settings of the recording. The checkout counts in its given and in its resolved form, since a process
    names a path in the form it was given. The session gets a name that no other recording has: a session that starts
    under the name of a running one ends it, and this process ends while the session runs, so its process id can return."""
    if not CONSUMER.is_file():
        raise RecordingError(f"the committed ETW consumer {CONSUMER} is missing")
    devices = dos_devices()
    roots = list(dict.fromkeys((os.path.abspath(root), str(root.resolve()))))
    # A linked worktree's Git directory and common directory lie outside the checkout.
    outside = [directory for directory in git_directories
               if not any(directory.lower().startswith(path.lower() + os.sep) for path in roots)]
    ready, stop, log = output / "logs" / "etw.ready", output / "logs" / "etw.stop", output / "logs" / "etw.log"
    session = f"{ETW_SESSION}-{uuid.uuid4().hex}"
    command = [dotnet, str(CONSUMER), session, str(output / ETW_EVENTS), str(ready), str(stop),
               *(device_path(path, devices) for path in roots + outside), device_path(str(output), devices)]
    # The processes without a start in the event file: those that ran before the session or started while it began.
    processes = running_processes()
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
    with log.open("wb") as handle:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT, creationflags=flags, env=environment)
    deadline = time.monotonic() + ETW_WAIT_SECONDS
    while not ready.is_file():
        if process.poll() is not None:
            raise RecordingError(f"the ETW consumer exited with {process.returncode} before its session ran; it needs administrator "
                                 "rights or, without elevation, an account that the one-time setup tests/etw_access.ps1 of "
                                 f"CrankyAnt/SharedWorkflows prepared: {log.read_text(encoding='utf-8', errors='replace').strip()}")
        if time.monotonic() > deadline:
            raise RecordingError(f"the ETW session did not start within {ETW_WAIT_SECONDS} s")
        time.sleep(0.05)
    return {"trace_set": "etw", "roots": roots, "git_directories": outside, "devices": devices, "events": ETW_EVENTS, "session": session,
            "processes": sorted(processes | running_processes()),
            "consumer": process.pid, "consumer_started": process_started(process.pid)}


def process_started(pid: int, *, ended: bool = False) -> int | None:
    """The start time of the running process ``pid``, in the system's own unit, or None when no process runs under it;
    with ``ended``, on Windows, also that of an ended process whose handle this process still holds. A process id comes back after its
    process ends; the start time tells the processes that held it apart."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code, times = wintypes.DWORD(), [wintypes.FILETIME() for _ in range(4)]
            # An ended process whose handle a process still holds can be opened; its exit code is no longer 259.
            if not ended and (not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259):  # STILL_ACTIVE
                return None
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(time) for time in times)):
                return None
            return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
        finally:
            kernel.CloseHandle(handle)
    try:
        status = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields = status[status.rindex(")") + 2:].split()  # the command name in parentheses may hold spaces
    return None if fields[0] in ("Z", "X") else int(fields[19])


def consumer_runs(settings: dict) -> bool:
    """Whether the ETW consumer that start stored still runs: a process under its id with its start time."""
    pid, started = settings.get("consumer"), settings.get("consumer_started")
    return isinstance(pid, int) and started is not None and process_started(pid) == started


def read_log(log: Path) -> tuple[re.Match | None, str]:
    """The consumer's summary line in its log, None before it wrote one, and the log's text."""
    text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    return ETW_SUMMARY.search(text), text


def quoted_log(log: Path, text: str) -> str:
    return f"its log {log} reads: {text.strip()}" if text.strip() else f"its log {log} is empty"


def stop_session(output: Path, settings: dict) -> tuple[float, re.Match]:
    """Stop the ETW consumer unless it has stopped, and return the seconds the stop took and its summary line. A consumer
    whose process is gone without a summary line fails at once; one that still runs fails after the wait."""
    log, stop = output / "logs" / "etw.log", output / "logs" / "etw.stop"
    consumer = f"the ETW consumer (process {settings.get('consumer')})"
    started = time.perf_counter()
    deadline = None  # set when check writes the stop file
    while True:
        found, text = read_log(log)
        if found is None and not consumer_runs(settings):
            found, text = read_log(log)  # the summary line may have come just before the consumer ended
            if found is None:
                when = "before the stop" if deadline is None else "after the stop without writing its summary line"
                raise RecordingError(f"{consumer} ended {when}; {quoted_log(log, text)}")
        if found is not None:
            return time.perf_counter() - started, found
        if deadline is None:
            stop.write_text("stop\n", encoding="utf-8")
            deadline = time.monotonic() + ETW_WAIT_SECONDS
        elif time.monotonic() > deadline:
            raise RecordingError(f"{consumer} still runs {ETW_WAIT_SECONDS} s after the stop; {quoted_log(log, text)}")
        time.sleep(0.05)


@dataclass(frozen=True)
class EtwLine:
    pid: str
    ppid: str
    operation: str  # start, stop, open, openattr, opendir, write, absent, enum, enum-absent
    path: str  # an NT device path
    command: str | None = None  # of a start: the command line, None when the consumer did not receive it
    started: str | None = None  # of a start: the process's start time, None in an event file of an earlier consumer


def parse_line(raw: str) -> EtwLine | None:
    """A line of a neutral event file, None for one of another form. A start's command line has its backslashes, tabs and
    line breaks escaped, and is empty when the consumer did not receive it; a start of an earlier consumer then has no
    fifth column, and never a sixth."""
    parts = raw.rstrip("\r\n").split("\t")
    if len(parts) not in (4, 5, 6) or not parts[0].isdigit():
        return None
    pid, ppid, operation, path, *start = parts
    command = unescape_field(start[0]) if start else None
    started = start[1] if len(start) == 2 else None
    return EtwLine(pid, ppid, operation, path, None if started and not command else command, started)


def read_events(path: Path) -> list[EtwLine]:
    """The lines of a neutral event file, in stream order."""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        return [line for line in map(parse_line, handle) if line is not None]


def windows_argv(command: str) -> list[str]:
    """The arguments of a Windows command line, split as the C runtime splits it: the program up to a space unless
    quoted, then arguments separated by spaces or tabs outside quotes, with ``2n`` backslashes before a quote giving
    ``n`` backslashes and a quote, ``2n + 1`` giving ``n`` backslashes and a literal quote, and ``""`` inside quotes a
    literal quote."""
    command = command.lstrip(" \t")
    if command.startswith('"'):
        end = command.find('"', 1)
        end = len(command) if end < 0 else end
        program, index = command[1:end], end + 1
    else:
        end = next((position for position, character in enumerate(command) if character in " \t"), len(command))
        program, index = command[:end], end
    arguments = [program] if command else []
    current: list[str] | None = None
    quoted = False
    while index < len(command):
        character = command[index]
        if character in " \t" and not quoted:
            if current is not None:
                arguments.append("".join(current))
                current = None
            index += 1
            continue
        current = [] if current is None else current
        if character == "\\":
            count = len(command[index:]) - len(command[index:].lstrip("\\"))
            index += count
            if command[index:index + 1] == '"':
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')
                    index += 1
            else:
                current.append("\\" * count)
        elif character == '"':
            if quoted and command[index + 1:index + 2] == '"':
                current.append('"')
                index += 2
            else:
                quoted = not quoted
                index += 1
        else:
            current.append(character)
            index += 1
    if current is not None:
        arguments.append("".join(current))
    return arguments


@dataclass
class WindowsPaths:
    """Maps the NT device paths of a Windows recording to absolute paths of the form ``/D:/dir/name``, with the recorded
    checkout replaced by the checkout that ``check`` reads, its paths spelled as Git tracks them."""

    devices: dict[str, str]
    drive: str  # the drive of the recorded checkout, such as ``D:``
    recorded_roots: tuple[str, ...]  # the forms of the recorded checkout, as paths of the form above
    root: str
    spelling: dict[str, str]  # tracked file or directory in lower case -> its tracked spelling
    temporary: str = ""  # the temporary directory of the unit whose lines are converted

    @staticmethod
    def of(settings: dict, root: str, tracked: frozenset[str]) -> WindowsPaths:
        """The paths of a recording with ``settings``; ``tracked`` holds the tracked files and directories."""
        spelling = {path.lower(): path for path in tracked if path}
        roots = tuple(sorted({dos_form(path) for path in settings["roots"]}, key=len, reverse=True))
        return WindowsPaths(settings["devices"], settings["roots"][0][:2], roots, root, spelling)

    def dos(self, path: str) -> str:
        for device, drive in sorted(self.devices.items(), key=lambda item: -len(item[0])):
            if path[:len(device)].lower() == device.lower() and path[len(device):len(device) + 1] in ("", "\\"):
                return drive + path[len(device):]
        return path

    def convert(self, path: str) -> str:
        """The absolute form of a device or drive path."""
        form = dos_form(self.dos(path))
        folded = form.lower()
        if self.temporary and folded.startswith(self.temporary.lower() + "/"):
            return self.temporary + form[len(self.temporary):]
        for base in self.recorded_roots:
            if folded == base.lower():
                return self.root
            if folded.startswith(base.lower() + "/"):
                return self.root + "/" + self.respell(form[len(base) + 1:])
        return form

    def respell(self, relative: str) -> str:
        found = self.spelling.get(relative.lower())
        if found is not None:
            return found
        parts = relative.split("/")
        for index in range(len(parts) - 1, 0, -1):
            known = self.spelling.get("/".join(parts[:index]).lower())
            if known is not None:
                return known + "/" + "/".join(parts[index:])
        return relative


def windows_arguments(command: list[str], convert=dos_form) -> list[str]:
    """The arguments with forward slashes, each drive-prefixed path (standalone or after ``-C`` / ``--<opt>=``)
    converted by ``convert``."""
    converted: list[str] = []
    for argument in command:
        if re.match(r"^[A-Za-z]:[\\/]", argument):
            converted.append(convert(argument))
        elif argument.startswith("-C") and re.match(r"^[A-Za-z]:[\\/]", argument[2:]):
            converted.append("-C" + convert(argument[2:]))
        elif "=" in argument and re.match(r"^[A-Za-z]:[\\/]", argument.split("=", 1)[1]):
            option, value = argument.split("=", 1)
            converted.append(option + "=" + convert(value))
        else:
            converted.append(argument.replace("\\", "/"))
    return converted


def starts_root(line: EtwLine, record: dict) -> bool:
    """Whether a start is that of the root process of a unit, given that it has its process id: it has the start time of
    that process, or, for a record or an event file without start times, the process id of its launcher."""
    if "started" in record and line.started is not None:
        return line.started == str(record["started"])
    return line.ppid == str(record["launcher"])


@dataclass
class Holder:
    """The process that a process id names at a point of the event file."""

    unit: str | None  # the unit it belongs to, None for a process of no unit
    running: bool = True
    # The index of the line since which this may be another process, whose start is missing, or a descendant of one; None
    # when the event file shows which process it is.
    unclear_since: int | None = None


def root_starts(lines: list[EtwLine], records: list[dict]) -> tuple[dict[int, str], dict[str, str]]:
    """The unit of each start of a root process, by the index of its line, and by unit name why the event file does not
    show the start of its root process: it has none, or it has several candidates, which only records without a start
    time leave."""
    by_pid: dict[str, list[dict]] = {}
    for record in records:
        by_pid.setdefault(str(record["pid"]), []).append(record)
    starts: dict[str, list[int]] = {record["unit"]: [] for record in records}
    claims: dict[int, list[str]] = {}
    for index, line in enumerate(lines):
        if line.operation == "start":
            for record in by_pid.get(line.pid, ()):
                if starts_root(line, record):
                    starts[record["unit"]].append(index)
                    claims.setdefault(index, []).append(record["unit"])
    roots, reasons = {}, {}
    for unit, indices in starts.items():
        if not indices:
            reasons[unit] = "the event file has no start of its root process"
        elif len(indices) > 1 or len(claims[indices[0]]) > 1:
            reasons[unit] = "the event file does not show which process start is that of its root process"
        else:
            roots[indices[0]] = unit
    return roots, reasons


def attribute(lines: list[EtwLine], records: list[dict],
              processes: list[int] | None = None) -> tuple[dict[str, list[tuple[int, EtwLine]]], dict[str, str]]:
    """The lines of each unit, by its unit name, and by unit name why its recording is incomplete. A process belongs to
    the unit whose root process it descends from, each process id by its latest start before the line. A process id can
    name a process whose start is missing: after the process that held it stopped, when a root process without a start
    has it, and when it has no start and is none of ``processes``, those that ran when the recording began. File events
    of such a process or of its descendants leave the unit of the last known holder incomplete, and every unit that had
    a running process since. A root process without a start takes the lines under its process id while no other process
    holds that id and no other unit lacks its start."""
    roots, reasons = root_starts(lines, records)
    unstarted: dict[str, str | None] = {}
    for record in records:
        if record["unit"] in reasons:
            pid = str(record["pid"])
            unstarted[pid] = None if pid in unstarted else record["unit"]
    earlier = None if processes is None else {str(pid) for pid in processes}
    holders: dict[str, Holder] = {}
    running = {record["unit"]: 0 for record in records}  # by unit, how many of its processes run
    ended: dict[str, int] = {}  # by unit, the index of the line at which its last running process stopped
    unclear: set[str] = set()
    grouped: dict[str, list[tuple[int, EtwLine]]] = {record["unit"]: [] for record in records}

    def holder_of(pid: str) -> Holder:
        if pid in holders:
            return holders[pid]
        known = earlier is None or pid in earlier or pid in unstarted
        return Holder(unstarted.get(pid), unclear_since=None if known else 0)

    def release(pid: str, index: int) -> None:
        holder = holders.get(pid)
        if holder is not None and holder.running and holder.unit is not None:
            running[holder.unit] -= 1
            if not running[holder.unit]:
                ended[holder.unit] = index

    for index, line in enumerate(lines):
        if line.operation == "stop":
            unit = holder_of(line.pid).unit
            release(line.pid, index)
            holders[line.pid] = Holder(unit, running=False, unclear_since=index)
            continue
        if line.operation == "start":
            parent = holder_of(line.ppid)
            unit = roots.get(index, parent.unit)
            since = None if index in roots else parent.unclear_since
            if since is None and line.pid in unstarted:
                since = index
            release(line.pid, index)
            holders[line.pid] = Holder(unit, unclear_since=since)
            if unit is not None:
                running[unit] += 1
        else:
            holder = holder_of(line.pid)
            unit = holder.unit
            if holder.unclear_since is not None:
                unclear.update(name for name, count in running.items() if count or name == unit or ended.get(name, -1) >= holder.unclear_since)
                if not holder.running:
                    continue
        if unit is not None:
            grouped[unit].append((index, line))
    late = "the event file has file events that one of its processes may have made, of a process that stopped or whose start is missing"
    return grouped, dict.fromkeys(sorted(unclear), late) | reasons


def file_of_main_stream(path: str) -> str | None:
    """A Windows path without a ``::$DATA`` suffix, which names the file's main stream, or None for a path that names
    another stream, such as a download's ``<file>:Zone.Identifier``."""
    if path.upper().endswith(MAIN_STREAM):
        path = path[:-len(MAIN_STREAM)]
    return None if ":" in (path[2:] if re.match(r"^[A-Za-z]:", path) else path) else path


def windows_events(lines: list[tuple[int, EtwLine]], record: dict, paths: WindowsPaths) -> list[Event]:
    """The file events of one unit's lines, in the records that ``classify`` takes on Linux. The consumer writes the
    first enumeration of each open of a directory, so each listing is one event, as on Linux."""
    executable: dict[str, str] = {}
    root_program = program_name(record["command"][0])
    cache = dos_form(record["cache"])
    paths.temporary = dos_form(record["temporary"])
    cwd = paths.convert(record["cwd"])
    root_pid = str(record["pid"])
    # ETW reports no working directory, so only the unit's root process has one: the working directory of its record.
    workdirs: dict[str, str | None] = {root_pid: cwd}
    events = []
    for _, line in lines:
        if line.operation == "stop":
            continue
        if line.operation != "start":
            file_path = file_of_main_stream(line.path)
            if file_path is None:
                continue  # another stream than the main one is no repository path
            line = replace(line, path=file_path)
        if line.operation == "start":
            executable[line.pid] = program_name(line.path)
            workdirs[line.pid] = cwd if line.pid == root_pid and starts_root(line, record) else None
            arguments = None if line.command is None else tuple(windows_arguments(windows_argv(line.command), paths.convert))
            events.append(Event(line.pid, executable[line.pid], "exec", paths.convert(line.path), workdirs[line.pid], arguments))
            continue
        program = executable.get(line.pid, root_program if line.pid == root_pid else "?")
        workdir = workdirs.get(line.pid)
        if line.operation in ("enum", "enum-absent"):
            directory, _, pattern = line.path.rpartition("\\")
            if not pattern or WILDCARDS & set(pattern):
                events.append(Event(line.pid, program, "list", paths.convert(directory), workdir))
            else:
                events.append(Event(line.pid, program, "stat" if line.operation == "enum" else "absent", paths.convert(line.path), workdir))
            continue
        path = dos_form(paths.dos(line.path))
        if path.lower().startswith(cache.lower() + "/"):
            # The bytecode cache mirrors a source path without its drive; give it the checkout's drive and map it.
            path = cache + paths.convert(paths.drive + path[len(cache):])
        else:
            path = paths.convert(line.path)
        if line.operation in ETW_KINDS:
            events.append(Event(line.pid, program, ETW_KINDS[line.operation], path, workdir))
    return events


def is_windows_system_path(probe: str, system_root: str | None = None) -> bool:
    """Whether a lowercased Windows ``dos_form`` path outside the checkout lies in an OS directory or OS-managed cache."""
    if system_root and (probe == system_root or probe.startswith(system_root + "/")):
        return True
    if len(probe) >= 4 and probe[0] == "/" and probe[1].isalpha() and probe[2:4] == ":/":
        rest = probe[4:]
        if any(rest == prefix or rest.startswith(prefix + "/") for prefix in WINDOWS_SYSTEM_PREFIXES):
            return True
    return any(probe.endswith(subpath) or (subpath + "/") in probe for subpath in WINDOWS_USER_CACHE_SUBPATHS)


def find_tool(environment: dict[str, str]) -> str:
    """The ``dotnet`` of the job's environment."""
    tool = shutil.which("dotnet", path=environment.get("PATH", ""))
    if tool is None:
        raise RecordingError("dotnet is not on PATH; the recording step runs its ETW consumer on the .NET runtime and installs nothing")
    return tool


def terminate_process_tree(process: subprocess.Popen) -> None:
    """Kill ``process`` and every descendant it started."""
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if process.poll() is None:
        process.kill()


def process_elapsed_seconds() -> float | None:
    """Wall seconds elapsed since the OS created this process, or None when unavailable."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.GetSystemTimePreciseAsFileTime.argtypes = [ctypes.POINTER(wintypes.FILETIME)]
        creation, exited, kernel, user, now = (
            wintypes.FILETIME(),
            wintypes.FILETIME(),
            wintypes.FILETIME(),
            wintypes.FILETIME(),
            wintypes.FILETIME(),
        )
        if not kernel32.GetProcessTimes(
            kernel32.GetCurrentProcess(), ctypes.byref(creation), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return None
        kernel32.GetSystemTimePreciseAsFileTime(ctypes.byref(now))
        created_100ns = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        now_100ns = (now.dwHighDateTime << 32) | now.dwLowDateTime
        return max(0.0, (now_100ns - created_100ns) / 1e7)
    except (AttributeError, OSError, ValueError):
        return None
