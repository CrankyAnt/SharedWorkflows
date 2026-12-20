#!/usr/bin/env python3
"""Verify .NET formatting with CSharpier restored from ``<working-directory>/.config/dotnet-tools.json``.

    python3 dotnet_verify.py [--working-directory DIR] [--root DIR]

``--working-directory`` is the directory relative to ``--root``, the repository root by default, that holds
``.config/dotnet-tools.json`` and is checked by ``dotnet csharpier check .``. Before running ``dotnet``, the script
checks that the working directory lies inside ``--root`` and that ``<working-directory>/.config/dotnet-tools.json``
exists, is readable valid JSON, and declares a tool providing the ``csharpier`` command. It then runs
``dotnet tool restore --tool-manifest .config/dotnet-tools.json`` and ``dotnet csharpier check .`` from the working
directory with ``dotnet`` on PATH, without its logo and without telemetry.

The exit code is 0 when both commands pass, 1 when tool restoration or CSharpier fails, and 2 when the working
directory or manifest is invalid or ``dotnet`` is not on PATH.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ENVIRONMENT = {"DOTNET_NOLOGO": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}
MANIFEST_RELATIVE = ".config/dotnet-tools.json"
UNSAFE_PATH_CHARACTERS = re.compile(r"[\\:\x00-\x1f\x7f]")


def error(message: str) -> None:
    print(f"::error title=dotnet-verify::{message}", file=sys.stderr, flush=True)


def run(dotnet: str, arguments: list[str], cwd: Path) -> int:
    print("+ dotnet " + " ".join(arguments), flush=True)
    return subprocess.run([dotnet, *arguments], cwd=cwd, env={**os.environ, **ENVIRONMENT}, check=False).returncode


def resolve_working_directory(root: Path, working_directory: str) -> tuple[Path, str]:
    """Validate and resolve ``working_directory`` relative to ``root``."""
    if (not working_directory
            or working_directory.startswith(("/", "-"))
            or UNSAFE_PATH_CHARACTERS.search(working_directory)
            or any(segment == ".." for segment in working_directory.split("/"))):
        raise ValueError(f"unsafe working-directory {working_directory!r}")
    segments = [segment for segment in working_directory.split("/") if segment and segment != "."]
    label = "/".join(segments) if segments else "."
    try:
        directory = root if label == "." else (root / label).resolve()
        is_dir = directory.is_dir()
    except (OSError, RuntimeError) as problem:
        raise ValueError(f"the working-directory {working_directory} cannot be resolved: {problem}") from problem
    if not is_dir or not directory.is_relative_to(root):
        raise ValueError(f"the working-directory {working_directory} is no directory of the repository")
    return directory, label


def manifest_display_path(working_label: str) -> str:
    return MANIFEST_RELATIVE if working_label == "." else f"{working_label}/{MANIFEST_RELATIVE}"


def check_manifest(root: Path, work_dir: Path, working_label: str) -> None:
    """Verify that ``<working-directory>/.config/dotnet-tools.json`` exists, parses as JSON, and provides csharpier."""
    display = manifest_display_path(working_label)
    manifest = work_dir / ".config" / "dotnet-tools.json"
    try:
        resolved = manifest.resolve()
        is_file = manifest.is_file()
    except (OSError, RuntimeError) as problem:
        raise ValueError(f"the tool manifest {display} cannot be read: {problem}") from problem
    if not is_file or not resolved.is_relative_to(root):
        raise ValueError(f"the tool manifest {display} does not exist in the repository")
    try:
        raw = manifest.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as problem:
        raise ValueError(f"the tool manifest {display} cannot be read: {problem}") from problem
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as problem:
        raise ValueError(f"the tool manifest {display} is not valid JSON: {problem}") from problem
    tools = document.get("tools") if isinstance(document, dict) else None
    if not isinstance(tools, dict):
        raise ValueError(f"the tool manifest {display} declares no tools mapping")
    provides_csharpier = any(
        isinstance(entry, dict)
        and isinstance(entry.get("commands"), list)
        and any(isinstance(command, str) and command.lower() == "csharpier" for command in entry["commands"])
        for entry in tools.values()
    )
    if not provides_csharpier:
        raise ValueError(f"the tool manifest {display} declares no tool providing the csharpier command")


def verify(root: Path, working_directory: str) -> int:
    try:
        work_dir, working_label = resolve_working_directory(root, working_directory)
        check_manifest(root, work_dir, working_label)
    except ValueError as problem:
        error(str(problem))
        return 2
    dotnet = shutil.which("dotnet")
    if dotnet is None:
        error("dotnet is not on PATH")
        return 2
    display = manifest_display_path(working_label)
    restore_code = run(dotnet, ["tool", "restore", "--tool-manifest", MANIFEST_RELATIVE], work_dir)
    if restore_code != 0:
        error(f"restoring local .NET tools from {display} failed (exit code {restore_code})")
        return 1
    check_code = run(dotnet, ["csharpier", "check", "."], work_dir)
    if check_code != 0:
        error(f"CSharpier formatting check failed in {working_label} (exit code {check_code})")
        return 1
    print("CSharpier formatting check passed.", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The command line of this script; the part's tests parse the step's invocation with it."""
    parser = argparse.ArgumentParser(description="Restore CSharpier from .config/dotnet-tools.json and verify .NET formatting.")
    parser.add_argument("--working-directory", default=".", help="directory holding .config/dotnet-tools.json, relative to --root")
    parser.add_argument("--root", type=Path, default=Path("."), help="the repository's checkout")
    return parser


def main(argv: list[str] | None = None) -> int:
    options = build_parser().parse_args(argv)
    return verify(options.root.resolve(), options.working_directory)


if __name__ == "__main__":
    sys.exit(main())
