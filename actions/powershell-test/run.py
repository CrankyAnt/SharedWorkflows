#!/usr/bin/env python3
"""Run the plan's selected PowerShell scripts in order, from the consumer checkout."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def script_file(root: Path, script: str) -> Path:
    if (not script.endswith(".ps1") or script.startswith("-")
            or any(character in "\\:" or ord(character) < 32 for character in script)
            or any(segment in ("", ".", "..") for segment in script.split("/"))):
        raise ValueError("expected a repository-relative .ps1 path")
    path = (root / script).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("expected a file in the checkout")
    return path


def run_scripts(root: Path, scripts: list[str]) -> int:
    failed = False
    for script in scripts:
        try:
            path = script_file(root, script)
        except (OSError, RuntimeError, ValueError):
            print(f"PowerShell script {script!r} is not a script file in the checkout.", file=sys.stderr, flush=True)
            failed = True
            continue

        print(f"Running PowerShell script {script!r}.", flush=True)
        try:
            completed = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", str(path)], cwd=root, check=False)
        except OSError as error:
            print(f"Could not start PowerShell for {script!r}. {error}", file=sys.stderr, flush=True)
            failed = True
            continue
        if completed.returncode:
            print(f"PowerShell script {script!r} failed with exit code {completed.returncode}.", file=sys.stderr, flush=True)
            failed = True
    return int(failed)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="the consumer checkout")
    parser.add_argument("--scripts", type=json.loads, required=True, help="JSON array of selected script paths")
    return parser


def main() -> int:
    parser = build_parser()
    options = parser.parse_args()
    if not isinstance(options.scripts, list) or not options.scripts or not all(isinstance(path, str) for path in options.scripts):
        parser.error("--scripts must be a nonempty JSON array of strings")

    return run_scripts(options.root.resolve(), options.scripts)


if __name__ == "__main__":
    sys.exit(main())
