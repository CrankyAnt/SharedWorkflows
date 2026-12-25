"""What the parts that build .NET projects share: how a configured value becomes a literal MSBuild property, which
project files they build, which installed SDK builds a project, and how they start ``dotnet``."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ENVIRONMENT = {"DOTNET_NOLOGO": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}
PROPERTY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
# Escape MSBuild syntax, property separators, quotes and whitespace before the SDK parses the argument.
PROPERTY_ESCAPES = {code: f"%{code:02X}" for code in (*range(33), 127, *map(ord, "%$@();?*,=\"'\\"))}

# A string of a global.json, which is kept, or a comment, which is not: the file is JSON with comments.
JSON_STRING_OR_COMMENT = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)


class NotBuilt(Exception):
    """A project that a part cannot build; the message says why."""


@dataclass(frozen=True)
class Sdk:
    """An installed SDK that builds a project. ``selected`` says whether ``dotnet`` takes it by itself in the project's
    folder."""

    version: str
    selected: bool


def run(dotnet: str, arguments: list[str], directory: Path, **environment: str) -> int:
    print("+ dotnet " + " ".join(arguments), flush=True)
    return subprocess.run([dotnet, *arguments], cwd=directory, env={**os.environ, **ENVIRONMENT, **environment}, check=False).returncode


def is_repository_file(root: Path, project: str) -> bool:
    path = (root / project).resolve()
    return path.is_file() and path.is_relative_to(root)


def property_options(properties: object, configuration: str) -> list[str]:
    """One literal MSBuild property argument for the ``configuration`` of an item, when it has one, and per property."""
    if not isinstance(properties, dict) or any(not PROPERTY_NAME.fullmatch(name) or not isinstance(value, str) for name, value in properties.items()):
        raise ValueError("msbuild-properties must be a JSON object with valid MSBuild property names and string values")
    names = {name.lower() for name in properties}
    if len(names) != len(properties):
        raise ValueError("msbuild-properties sets a property twice (names are case-insensitive)")
    if configuration and "configuration" in names:
        raise ValueError("the Configuration property cannot be set with configuration")
    values = {"Configuration": configuration, **properties} if configuration else properties
    return [f"--property:{name}={value.translate(PROPERTY_ESCAPES)}" for name, value in values.items()]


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


def installed_sdks(dotnet: str, directory: Path) -> dict[str, str]:
    """The folder of each installed SDK version, such as ``/usr/share/dotnet/sdk``, which holds a folder per version."""
    lines = (ask(dotnet, "--list-sdks", directory) or "").splitlines()
    return {version: folder.strip()[1:-1] for version, _, folder in (line.partition(" ") for line in lines if line.strip())}


def matching_sdk(dotnet: str, root: Path, folder: Path, sdk_version: str) -> Sdk:
    """The SDK that builds a project in ``folder``: the one that ``dotnet`` selects there when it matches ``sdk_version``,
    and otherwise, unless a ``global.json`` of the repository states a version, the newest installed one that does."""
    pattern = sdk_pattern(sdk_version)
    selected = ask(dotnet, "--version", folder)
    if selected is not None and pattern.fullmatch(selected):
        return Sdk(selected, selected=True)
    stated = stated_sdk(root, folder)
    if stated is not None:
        name, version = stated
        choice = f"requires the .NET SDK {version}, which is not installed" if selected is None else f"selects the .NET SDK {selected}"
        raise NotBuilt(f"{name} {choice}, and sdk-version names {sdk_version}")
    installed = installed_sdks(dotnet, folder)
    matching = [version for version in installed if pattern.fullmatch(version)]
    if not matching:
        raise NotBuilt(f"no installed .NET SDK matches sdk-version {sdk_version} (installed: {', '.join(installed) or 'none'})")
    return Sdk(max(matching, key=sdk_order), selected=False)
