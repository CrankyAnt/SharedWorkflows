#!/usr/bin/env python3
"""Verify the declared files of a Farming Simulator 25 mod package."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

DESCRIPTOR = "modDesc.xml"
UNSAFE_PATH_CHARACTERS = re.compile(r"[\\:\x00-\x1f\x7f]")
BASE_GAME_ROOTS = ("$data", "$dataS")


class PackageError(Exception):
    """The package failed verification."""


def is_relative_path(path: str) -> bool:
    return not UNSAFE_PATH_CHARACTERS.search(path) and all(part not in ("", ".", "..") for part in path.split("/"))


def package_paths(root: Path, working_directory: str, names: object) -> dict[str, Path]:
    if working_directory != "." and not is_relative_path(working_directory):
        raise PackageError(f"unsafe working directory {working_directory!r}")
    prefix = "" if working_directory == "." else f"{working_directory}/"
    if not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names):
        raise PackageError("files must be a nonempty array of package entry paths")
    seen: set[str] = set()
    for name in names:
        if not is_relative_path(name):
            raise PackageError(f"unsafe package entry {name!r}")
        if name in seen:
            raise PackageError(f"duplicate package entry {name!r}")
        seen.add(name)
    if DESCRIPTOR not in seen:
        raise PackageError(f"the package must declare {DESCRIPTOR} at its root")

    index = subprocess.run(
        ["git", "ls-files", "--full-name", "--stage", "-z"], cwd=root, capture_output=True, check=False,
    )
    if index.returncode:
        raise PackageError(f"could not read the Git index: {index.stderr.decode(errors='replace').strip()!r}")
    tracked = set()
    for record in index.stdout.rstrip(b"\0").split(b"\0"):
        fields, _, name = record.partition(b"\t")
        if fields.startswith((b"100644 ", b"100755 ")) and fields.endswith(b" 0"):
            tracked.add(os.fsdecode(name))

    package = {}
    directory_names: dict[str, set[str]] = {}
    for name in names:
        checkout_name = prefix + name
        if checkout_name not in tracked:
            raise PackageError(f"{checkout_name!r} is absent from the Git index as a regular file with that spelling")
        path = root
        parts = checkout_name.split("/")
        for position, part in enumerate(parts):
            directory = str(path)
            if directory not in directory_names:
                directory_names[directory] = {entry.name for entry in path.iterdir()}
            if part not in directory_names[directory]:
                raise PackageError(f"{checkout_name!r} is missing from the checkout with that spelling")
            path = path / part
            info = path.lstat()
            check_type = stat.S_ISREG if position == len(parts) - 1 else stat.S_ISDIR
            if not check_type(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise PackageError(f"{checkout_name!r} must be a regular file without symbolic links in its path")
        package[name] = path
    return package


def base_game_reference(name: str) -> bool:
    root, _, asset = name.partition("/")
    return root in BASE_GAME_ROOTS and bool(asset)


def verify_icon(name: str, path: Path) -> None:
    if not name.lower().endswith(".dds"):
        raise PackageError(f"{DESCRIPTOR}: iconFilename {name!r} must name a DDS file")
    # DDS magic, the standard header and the optional DX10 extension.
    # https://learn.microsoft.com/en-us/windows/win32/direct3ddds/dx-graphics-dds-pguide
    with path.open("rb") as stream:
        header = stream.read(148)
    if len(header) < 128 or not header.startswith(b"DDS "):
        raise PackageError(f"{name!r}: invalid DDS header")
    size, _, height, width = struct.unpack_from("<4I", header, 4)
    format_size, format_flags, fourcc = struct.unpack_from("<II4s", header, 76)
    has_dx10_extension = format_flags & 0x4 and fourcc == b"DX10"
    if size != 124 or format_size != 32 or (has_dx10_extension and len(header) < 148):
        raise PackageError(f"{name!r}: invalid DDS header")
    if (width, height) != (512, 512):
        raise PackageError(f"{name!r}: DDS icon must be 512 by 512 pixels, found {width} by {height}")


def verify_descriptor(document: ET.Element, package: dict[str, Path]) -> None:
    icons = document.findall("iconFilename")
    if not icons:
        raise PackageError(f"{DESCRIPTOR}: missing iconFilename")
    for icon in icons:
        name = icon.text
        if not name or base_game_reference(name) or name not in package:
            raise PackageError(f"{DESCRIPTOR}: iconFilename {name!r} must name a packaged DDS file")
        verify_icon(name, package[name])

    for selector, attribute in (("extraSourceFiles/sourceFile", "filename"), ("storeItems/storeItem", "xmlFilename")):
        for node in document.findall(selector):
            name = node.get(attribute)
            if not name or (not base_game_reference(name) and name not in package):
                raise PackageError(f"{DESCRIPTOR}: {selector}@{attribute} target {name!r} is absent from the package")


def verify(root: Path, working_directory: str, names: object, luau: Path) -> None:
    if not luau.is_absolute():
        raise PackageError("the path to luau-compile must be absolute")
    package = package_paths(root, working_directory, names)
    for name, path in package.items():
        lowercase_name = name.lower()
        if lowercase_name.endswith((".xml", ".i3d")):
            try:
                document = ET.parse(path)
            except (ET.ParseError, LookupError, ValueError) as error:
                raise PackageError(f"{name!r}: malformed XML ({error})") from error
            if name == DESCRIPTOR:
                verify_descriptor(document.getroot(), package)
        elif lowercase_name.endswith(".lua"):
            result = subprocess.run(
                [str(luau), "--null", "--only-parse", str(path)], cwd=root / working_directory,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False,
            )
            if result.returncode:
                diagnostic = result.stderr.decode(errors="replace").strip()
                raise PackageError(f"{name!r}: Luau rejected the file (exit {result.returncode}): {diagnostic!r}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--working-directory", default=".", help="package directory relative to the checkout root")
    parser.add_argument("--files", required=True, help="JSON array of declared package files")
    parser.add_argument("--luau", type=Path, required=True, help="absolute path to the pinned luau-compile executable")
    args = parser.parse_args()
    try:
        verify(args.root.resolve(), args.working_directory, json.loads(args.files), args.luau)
    except (PackageError, OSError, ValueError) as error:
        print(f"fs25-verify: {error}", file=sys.stderr)
        return 1
    print("FS25 package verification passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
