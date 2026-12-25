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
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dotnet-test"))
from msbuild import ENVIRONMENT, is_repository_file, property_options, run  # noqa: E402

# A string of a global.json, which is kept, or a comment, which is not: the file is JSON with comments.
JSON_STRING_OR_COMMENT = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)


class NotBuilt(Exception):
    """A project that the script cannot build; the message says why."""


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
    projects = []
    for item in items:
        configuration = item.get("configuration", "")
        properties = property_options(item.get("msbuild-properties", {}), configuration)
        projects.append(Project(item["project"], [*(property_options({"Configuration": configuration}, "") if configuration else []), *properties]))
    return projects


def sdk_pattern(sdk_version: str) -> re.Pattern[str]:
    """The SDK versions that ``sdk-version`` names; a version with a wildcard names previews too, as its installer does."""
    if "x" not in sdk_version:
        return re.compile(re.escape(sdk_version))
    band = sdk_version.removesuffix("xx")
    if band != sdk_version:
        return re.compile(re.escape(band) + r"\d\d(-.+)?")
    major_or_minor = re.escape(sdk_version.removesuffix("x"))
    return re.compile(major_or_minor + (r"\d+(-.+)?" if sdk_version.count(".") == 2 else r"\d+\.\d+(-.+)?"))


def sdk_order(version: str) -> tuple[list[int], bool, list[tuple[int, str]]]:
    """Sorts SDK versions: a preview before its release, and the numbers of a preview as numbers."""
    release, _, preview = version.partition("-")
    return [int(number) for number in release.split(".")], not preview, [(int(item), "") if item.isdigit() else (sys.maxsize, item) for item in preview.split(".")]


def ask(dotnet: str, option: str, directory: Path) -> str | None:
    """What ``dotnet`` prints for an option about its SDKs, or None when it fails, as it does when the SDK that a
    ``global.json`` requires is not installed."""
    completed = subprocess.run([dotnet, option], cwd=directory, env={**os.environ, **ENVIRONMENT}, capture_output=True, text=True, check=False)
    return completed.stdout.strip() if completed.returncode == 0 else None


def stated_sdk(root: Path, folder: Path) -> tuple[str, str] | None:
    """The nearest ``global.json`` from ``folder`` up to the root with the SDK version it states, or None when that file
    states none or there is no such file."""
    for directory in (folder, *folder.parents):
        file = directory / "global.json"
        if file.is_file():
            name = file.relative_to(root).as_posix()
            try:
                document = json.loads(JSON_STRING_OR_COMMENT.sub(lambda match: match[1] or "", file.read_text(encoding="utf-8-sig")))
            except ValueError as problem:
                raise NotBuilt(f"{name} cannot be read: {problem}") from problem
            sdk = document.get("sdk") if isinstance(document, dict) else None
            version = sdk.get("version") if isinstance(sdk, dict) else None
            return (name, version) if isinstance(version, str) else None
        if directory == root:
            break
    return None


@contextmanager
def sdk_directory(dotnet: str, root: Path, folder: Path, sdk_version: str) -> Iterator[Path]:
    """A directory in which ``dotnet`` runs an SDK that matches ``sdk_version`` for a project in ``folder``."""
    pattern = sdk_pattern(sdk_version)
    selected = ask(dotnet, "--version", folder)
    if selected is not None and pattern.fullmatch(selected):
        yield folder
        return
    stated = stated_sdk(root, folder)
    if stated is not None:
        name, version = stated
        choice = f"requires the .NET SDK {version}, which is not installed" if selected is None else f"selects the .NET SDK {selected}"
        raise NotBuilt(f"{name} {choice}, and sdk-version names {sdk_version}")
    with tempfile.TemporaryDirectory(prefix="dotnet-build-sdk-", dir=os.environ.get("RUNNER_TEMP") or None, ignore_cleanup_errors=True) as directory:
        installed = [line.split()[0] for line in (ask(dotnet, "--list-sdks", Path(directory)) or "").splitlines() if line.strip()]
        matching = [version for version in installed if pattern.fullmatch(version)]
        if not matching:
            raise NotBuilt(f"no installed .NET SDK matches sdk-version {sdk_version} (installed: {', '.join(installed) or 'none'})")
        pin = {"sdk": {"version": max(matching, key=sdk_order), "rollForward": "disable"}}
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
    with sdk_directory(dotnet, root, file.parent, sdk_version) as directory:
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
