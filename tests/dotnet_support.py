"""A stand-in for the ``dotnet`` command that selects its SDK as the real one does, for the tests of the parts that build
.NET projects."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

# STAND_IN_SDKS names the installed SDKs in the order in which the real command lists them. ``dotnet <folder>/dotnet.dll``
# runs the SDK in that folder. Otherwise the nearest global.json at or above the working directory selects a version that
# must be installed or, with rollForward latestMajor, the newest one; without a version there, the newest installed one.
# The code after this one finds the SDK in ``selected`` and its arguments in ``arguments``.
SELECTION = """\
import json, os, sys

arguments = sys.argv[1:]
installed = os.environ["STAND_IN_SDKS"].split()
sdks = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sdk folder")
if arguments == ["--list-sdks"]:
    print("\\n".join(version + " [" + sdks + "]" for version in installed))
    sys.exit(0)
if os.path.basename(arguments[0]) == "dotnet.dll":
    folder, selected = os.path.split(os.path.dirname(arguments.pop(0)))
    if folder != sdks:
        sys.exit("The application to execute does not exist.")
else:
    folder, selected = os.getcwd(), installed[-1]
    while True:
        if os.path.isfile(os.path.join(folder, "global.json")):
            with open(os.path.join(folder, "global.json"), encoding="utf-8") as stream:
                lines = [line for line in stream if not line.strip().startswith("//")]
            sdk = json.loads("".join(lines)).get("sdk", {})
            if "version" in sdk and sdk.get("rollForward") != "latestMajor":
                selected = sdk["version"]
            break
        if os.path.dirname(folder) == folder:
            break
        folder = os.path.dirname(folder)
if selected not in installed:
    print("A compatible .NET SDK was not found.", file=sys.stderr)
    sys.exit(155)
if arguments == ["--version"]:
    print(selected)
    sys.exit(0)
"""


def install_stand_in(tools: Path, commands: str) -> None:
    """Put a ``dotnet`` into the folder ``tools`` that selects an SDK and then runs ``commands``."""
    tools.mkdir()
    (tools / "stand_in.py").write_text(SELECTION + commands, encoding="utf-8")
    if os.name == "nt":
        (tools / "dotnet.cmd").write_text(f'@"{sys.executable}" "%~dp0stand_in.py" %*\n', encoding="utf-8")
    else:
        command = tools / "dotnet"
        command.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{tools}/stand_in.py" "$@"\n', encoding="utf-8")
        command.chmod(command.stat().st_mode | stat.S_IXUSR)
