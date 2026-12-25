"""What the parts that build .NET projects share: how a configured value becomes a literal MSBuild property, which
project files they build, and how they start ``dotnet``."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ENVIRONMENT = {"DOTNET_NOLOGO": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}
PROPERTY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
# Escape MSBuild syntax, property separators, quotes and whitespace before the SDK parses the argument.
PROPERTY_ESCAPES = {code: f"%{code:02X}" for code in (*range(33), 127, *map(ord, "%$@();?*,=\"'\\"))}


def run(dotnet: str, arguments: list[str], directory: Path, **environment: str) -> int:
    print("+ dotnet " + " ".join(arguments), flush=True)
    return subprocess.run([dotnet, *arguments], cwd=directory, env={**os.environ, **ENVIRONMENT, **environment}, check=False).returncode


def is_repository_file(root: Path, project: str) -> bool:
    path = (root / project).resolve()
    return path.is_file() and path.is_relative_to(root)


def property_options(properties: object, configuration: str) -> list[str]:
    """One literal MSBuild property argument per property of an item, whose ``configuration`` is given apart."""
    if not isinstance(properties, dict) or any(not PROPERTY_NAME.fullmatch(name) or not isinstance(value, str) for name, value in properties.items()):
        raise ValueError("msbuild-properties must be a JSON object with valid MSBuild property names and string values")
    names = {name.lower() for name in properties}
    if len(names) != len(properties):
        raise ValueError("msbuild-properties sets a property twice (names are case-insensitive)")
    if configuration and "configuration" in names:
        raise ValueError("the Configuration property cannot be set with configuration")
    return [f"--property:{name}={value.translate(PROPERTY_ESCAPES)}" for name, value in properties.items()]
