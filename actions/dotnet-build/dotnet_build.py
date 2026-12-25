#!/usr/bin/env python3
"""Build .NET projects or solutions, each with an SDK that matches one version, in the job that installed that SDK.

    python3 dotnet_build.py --sdk-version VERSION --projects JSON [--root DIR] [--disposable-checkout]

``--projects`` is a JSON list of objects with ``project``, a path relative to ``--root``, the repository root by default,
and optionally ``configuration`` and ``msbuild-properties``. The script runs ``dotnet build`` for each of them, with the
``dotnet`` on PATH, without its logo and without telemetry. It runs no test and no program. A project that fails stops no
other, and every failed project is named.

``dotnet`` selects its SDK from the nearest ``global.json`` at or above its working directory, and otherwise takes the
newest one installed, which can be newer than ``--sdk-version``. The script starts it in the project's folder. When the
SDK selected there does not match and no ``global.json`` of the repository states an SDK version, the script starts
``dotnet`` in a temporary folder whose ``global.json`` names the newest installed SDK that does. A project whose own
``global.json`` selects another SDK is not built and fails.

With ``--disposable-checkout`` the script returns the checkout to its commit before each build but the first, so that no
build sees what an earlier one left. This DELETES every untracked and ignored file under ``--root`` and every uncommitted
change of its repository. Without it, the script removes nothing, and later builds find the output of earlier ones.

The exit code is 0 when every project was built, 1 when one was not, and 2 when an argument is invalid or ``dotnet`` is
not on PATH.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dotnet-test"))
from msbuild import NotBuilt, Sdk, ask, is_repository_file, matching_sdk, property_options, run  # noqa: E402


@dataclass(frozen=True)
class Project:
    path: str
    options: list[str]

    @property
    def label(self) -> str:
        """The project with the values that tell it from another item of the same project."""
        values = ", ".join(option.removeprefix("--property:") for option in self.options)
        return f"{self.path} ({values})" if values else self.path


def error(message: str) -> None:
    print(f"::error title=dotnet-build::{message}", file=sys.stderr, flush=True)


def read_projects(raw: str) -> list[Project]:
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as problem:
        raise ValueError("projects must be a JSON list of objects") from problem
    if not isinstance(items, list) or not items or not all(isinstance(item, dict) and isinstance(item.get("project"), str) for item in items):
        raise ValueError("projects must be a JSON list of objects that each name a project")
    return [Project(item["project"], property_options(item.get("msbuild-properties", {}), item.get("configuration", ""))) for item in items]


@contextmanager
def sdk_directory(folder: Path, sdk: Sdk) -> Iterator[Path]:
    """A directory in which ``dotnet`` runs ``sdk`` for a project in ``folder``."""
    if sdk.selected:
        yield folder
        return
    with tempfile.TemporaryDirectory(prefix="dotnet-build-sdk-", dir=os.environ.get("RUNNER_TEMP") or None, ignore_cleanup_errors=True) as directory:
        pin = {"sdk": {"version": sdk.version, "rollForward": "disable"}}
        (Path(directory) / "global.json").write_text(json.dumps(pin), encoding="utf-8")
        yield Path(directory)


def restore_checkout(root: Path) -> None:
    for arguments in (["reset", "--hard", "--quiet"], ["clean", "-ffdx", "--quiet"]):
        if subprocess.run(["git", "-C", str(root), *arguments], check=False).returncode != 0:
            raise NotBuilt("the checkout could not be returned to its commit after an earlier build")


def build(dotnet: str, root: Path, project: Project, sdk_version: str) -> str | None:
    """Build one project; returns why it failed, or None when it passed."""
    if not is_repository_file(root, project.path):
        return f"the project {project.path} is no file of the repository"
    file = root / project.path
    with sdk_directory(file.parent, matching_sdk(dotnet, root, file.parent, sdk_version)) as directory:
        print(f"Building {project.label} with the .NET SDK {ask(dotnet, '--version', directory)}.", flush=True)
        # A worker process of MSBuild that outlives its build keeps files of the checkout open on Windows.
        code = run(dotnet, ["build", str(file), *project.options], directory, MSBUILDDISABLENODEREUSE="1")
    return None if code == 0 else f"the build of {project.label} failed"


def build_projects(root: Path, projects: list[Project], sdk_version: str, disposable_checkout: bool) -> int:
    dotnet = shutil.which("dotnet")
    if dotnet is None:
        error("dotnet is not on PATH")
        return 2
    failed = 0
    for index, project in enumerate(projects):
        try:
            if disposable_checkout and index:
                restore_checkout(root)
            failure = build(dotnet, root, project, sdk_version)
        except NotBuilt as problem:
            failure = f"the project {project.label} was not built: {problem}"
        if failure is not None:
            error(failure)
            failed += 1
    print(f"{len(projects) - failed} of {len(projects)} projects built.", flush=True)
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    """The command line of this script; the part's tests parse the step's invocation with it."""
    parser = argparse.ArgumentParser(description="Build .NET projects or solutions, each with an SDK that matches one version.")
    parser.add_argument("--sdk-version", required=True, help="the SDK version that builds the projects, such as 10.0.403, 10.0.4xx, 10.0.x or 10.x")
    parser.add_argument("--projects", required=True, help="the projects, as a JSON list of objects with project, configuration and msbuild-properties")
    parser.add_argument("--root", type=Path, default=Path("."), help="the repository's checkout")
    parser.add_argument("--disposable-checkout", action="store_true",
                        help="return the checkout to its commit between two builds; deletes every untracked and ignored file and every uncommitted change")
    return parser


def main(argv: list[str] | None = None) -> int:
    options = build_parser().parse_args(argv)
    try:
        projects = read_projects(options.projects)
    except ValueError as problem:
        error(str(problem))
        return 2
    return build_projects(options.root.resolve(), projects, options.sdk_version, options.disposable_checkout)


if __name__ == "__main__":
    sys.exit(main())
