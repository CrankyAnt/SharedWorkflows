"""Verify FS25 packages through the checker command on fixture Git checkouts."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from tests import temporary_support

CHECKER = Path(__file__).resolve().parents[1] / "actions" / "fs25-verify" / "verify.py"
FIXTURE = Path(__file__).with_name("fixtures") / "fs25_verify"
FILES = ("modDesc.xml", "icon.dds", "scripts/main.lua", "items/item.xml", "items/item.i3d")
INVALID_LUA = b"local =\n"
NESTED_DIRECTORY = "Mods/My mod"


class PackageTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = temporary_support.Directory()
        self.addCleanup(directory.cleanup)
        work = Path(directory.name).resolve()
        self.root = work / "checkout"
        shutil.copytree(FIXTURE, self.root)
        self.git("init", "--quiet")
        self.git("add", "--all")
        self.luau = os.environ.get("FS25_TEST_LUAU") or self.make_compiler_stand_in(work)

    def make_compiler_stand_in(self, work: Path) -> str:
        script = work / "compiler.py"
        script.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "flags, filename = sys.argv[1:-1], sys.argv[-1]\n"
            'if flags != ["--null", "--only-parse"] or not Path(filename).is_file():\n'
            "    sys.exit(2)\n"
            f"if Path(filename).read_bytes() == {INVALID_LUA!r}:\n"
            '    print("Syntax error", file=sys.stderr)\n'
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            launcher = work / "luau-compile.cmd"
            launcher.write_text(f'@"{sys.executable}" "%~dp0compiler.py" %*\n', encoding="utf-8")
        else:
            launcher = work / "luau-compile"
            launcher.write_text(
                f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n', encoding="utf-8"
            )
            launcher.chmod(0o700)
        return str(launcher)

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "core.autocrlf=false", "-C", str(self.root), *args], check=True, capture_output=True)

    def verify(self, files: object = FILES, *, working_directory: str | None = None) -> subprocess.CompletedProcess[str]:
        directory_option = [] if working_directory is None else [f"--working-directory={working_directory}"]
        return subprocess.run(
            [sys.executable, str(CHECKER), "--root", str(self.root), "--files", json.dumps(files), "--luau", self.luau,
             *directory_option],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )

    def create_nested_package(self) -> Path:
        package = self.root / NESTED_DIRECTORY
        shutil.copytree(FIXTURE, package)
        self.git("add", NESTED_DIRECTORY)
        return package

    def assert_rejected(self, result: subprocess.CompletedProcess[str], *, named_file: str | None = None) -> None:
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        if named_file is not None:
            self.assertIn(named_file, result.stderr)

    def test_passes_a_package_with_an_older_descriptor_and_no_submission_languages(self) -> None:
        result = self.verify()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_selects_the_nested_package_or_explicit_checkout_root(self) -> None:
        self.create_nested_package()
        for directory in (".", NESTED_DIRECTORY):
            with self.subTest(directory=directory):
                result = self.verify(working_directory=directory)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assert_rejected(self.verify([f"{NESTED_DIRECTORY}/{name}" for name in FILES], working_directory=NESTED_DIRECTORY))

    def test_checks_nested_package_contents_and_references(self) -> None:
        package = self.create_nested_package()
        for name, invalid in (("items/item.i3d", b"<i3D>"), ("scripts/main.lua", INVALID_LUA)):
            with self.subTest(name=name):
                path = package / name
                original = path.read_bytes()
                path.write_bytes(invalid)
                self.assert_rejected(self.verify(working_directory=NESTED_DIRECTORY), named_file=name)
                path.write_bytes(original)
        without_item = [name for name in FILES if name != "items/item.xml"]
        self.assert_rejected(self.verify(without_item, working_directory=NESTED_DIRECTORY), named_file="items/item.xml")

    def test_requires_an_exact_case_tracked_file_in_the_nested_package_and_recovers(self) -> None:
        package = self.create_nested_package()
        entry = "items/item.xml"
        checkout_name = f"{NESTED_DIRECTORY}/{entry}"
        self.git("rm", "--cached", checkout_name)
        self.assert_rejected(self.verify(working_directory=NESTED_DIRECTORY), named_file=checkout_name)
        self.git("add", checkout_name)
        for directory in ("Mods/Absent", "Mods/my mod"):
            with self.subTest(directory=directory):
                self.assert_rejected(self.verify(working_directory=directory), named_file=directory)
        script_directory = package / "scripts"
        script_directory.rename(package / "other")
        self.assert_rejected(self.verify(working_directory=NESTED_DIRECTORY), named_file="scripts/main.lua")
        (package / "other").rename(package / "Scripts")
        self.assert_rejected(self.verify(working_directory=NESTED_DIRECTORY), named_file="scripts/main.lua")
        (package / "Scripts").rename(package / "other")
        (package / "other").rename(script_directory)
        result = self.verify(working_directory=NESTED_DIRECTORY)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    @unittest.skipIf(os.name == "nt", "creating symlinks may require Windows privileges")
    def test_rejects_symlinks_in_the_package_directory_or_entry_path(self) -> None:
        package = self.create_nested_package()
        for path in (package.parent, package, package / "scripts", package / "modDesc.xml"):
            with self.subTest(path=path):
                target = path.rename(path.with_name("actual"))
                path.symlink_to(target.name, target_is_directory=target.is_dir())
                result = self.verify(working_directory=NESTED_DIRECTORY)
                self.assert_rejected(result)
                self.assertIn("symbolic links", result.stderr)
                path.unlink()
                target.rename(path)

    def test_rejects_an_invalid_file_list(self) -> None:
        for files in ([], {"modDesc.xml": "icon.dds"}, [None]):
            with self.subTest(files=files):
                self.assert_rejected(self.verify(files))

    def test_rejects_unsafe_and_duplicate_entry_paths(self) -> None:
        invalid = (
            "", "./modDesc.xml", "items/../icon.dds", "items//item.xml", "items/item.xml/",
            "/modDesc.xml", "C:/modDesc.xml", "items\\item.xml", "null\0name", "tab\tname", "del\x7fname",
            "icon.dds",
        )
        for entry in invalid:
            with self.subTest(entry=entry):
                self.assert_rejected(self.verify([*FILES, entry]))

    def test_requires_the_descriptor_at_the_root_of_the_declared_package(self) -> None:
        nested_descriptor = self.root / "items" / "modDesc.xml"
        shutil.copyfile(self.root / "modDesc.xml", nested_descriptor)
        self.git("add", "items/modDesc.xml")
        for descriptor in ("items/modDesc.xml", "moddesc.xml"):
            with self.subTest(descriptor=descriptor):
                self.assert_rejected(self.verify([descriptor, *FILES[1:]]))

    def test_rejects_files_absent_from_the_checkout_or_the_git_index(self) -> None:
        (self.root / "untracked.txt").touch()
        (self.root / "items" / "item.xml").unlink()
        for files, name in (
            (FILES, "items/item.xml"),
            ([name for name in FILES if name != "items/item.xml"] + ["untracked.txt"], "untracked.txt"),
        ):
            with self.subTest(name=name):
                self.assert_rejected(self.verify(files))

    def test_requires_matching_case_in_both_the_index_and_the_checkout(self) -> None:
        self.assert_rejected(self.verify([*FILES, "Items/item.i3d"]))
        (self.root / "items" / "item.i3d").rename(self.root / "other.i3d")
        (self.root / "other.i3d").rename(self.root / "items" / "Item.i3d")
        self.assert_rejected(self.verify())

    @unittest.skipIf(os.name == "nt", "creating symlinks may require Windows privileges")
    def test_rejects_a_symlinked_descriptor_or_a_file_beneath_a_symlink(self) -> None:
        (self.root / "modDesc.xml").rename(self.root / "actual.xml")
        (self.root / "modDesc.xml").symlink_to("actual.xml")
        self.assert_rejected(self.verify())
        self.git("add", "modDesc.xml")
        (self.root / "modDesc.xml").unlink()
        (self.root / "actual.xml").rename(self.root / "modDesc.xml")
        self.assert_rejected(self.verify())
        self.git("add", "modDesc.xml")
        (self.root / "items").rename(self.root / "other")
        (self.root / "items").symlink_to("other", target_is_directory=True)
        self.assert_rejected(self.verify())

    def test_rejects_a_directory_at_the_descriptor_path(self) -> None:
        (self.root / "modDesc.xml").unlink()
        (self.root / "modDesc.xml").mkdir()
        self.assert_rejected(self.verify())

    def test_names_a_malformed_xml_or_i3d_file(self) -> None:
        for name, content in (
            ("modDesc.xml", b"<modDesc>"),
            ("items/item.xml", b'<?xml version="1.0" encoding="unknown"?><placeable/>'),
            ("items/item.i3d", b"<i3D><Shapes></i3D>"),
        ):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_bytes()
                path.write_bytes(content)
                try:
                    self.assert_rejected(self.verify(), named_file=name)
                finally:
                    path.write_bytes(original)

    def test_names_a_packaged_lua_file_rejected_by_the_compiler(self) -> None:
        for name in ("scripts/unreferenced.LUA", "scripts/.lua"):
            with self.subTest(name=name):
                (self.root / name).write_bytes(INVALID_LUA)
                self.git("add", name)
                self.assert_rejected(self.verify([*FILES, name]), named_file=name)

    def test_requires_local_reference_targets_in_the_declared_package(self) -> None:
        for name in ("icon.dds", "scripts/main.lua", "items/item.xml"):
            with self.subTest(name=name):
                self.assert_rejected(self.verify([entry for entry in FILES if entry != name]))

    def test_requires_exact_reference_spelling_and_leaves_only_documented_aliases_to_the_game(self) -> None:
        descriptor = self.root / "modDesc.xml"
        original = descriptor.read_bytes()
        for expected, reference in (
            (b"icon.dds", b"Icon.dds"),
            (b"scripts/main.lua", b"scripts/Main.lua"),
            (b"items/item.xml", b"items/Item.xml"),
            (b"$data/example.xml", b"$unknown/example.xml"),
        ):
            with self.subTest(reference=reference):
                descriptor.write_bytes(original.replace(expected, reference))
                self.assert_rejected(self.verify())

    def test_requires_filenames_on_source_and_store_item_entries(self) -> None:
        descriptor = self.root / "modDesc.xml"
        original = descriptor.read_bytes()
        for attribute, entry in (
            (b' filename="scripts/main.lua"', "sourceFile"),
            (b' xmlFilename="items/item.xml"', "storeItem"),
        ):
            with self.subTest(entry=entry):
                descriptor.write_bytes(original.replace(attribute, b""))
                self.assert_rejected(self.verify())

    def test_requires_the_descriptor_to_name_a_packaged_dds_icon(self) -> None:
        descriptor = self.root / "modDesc.xml"
        original = descriptor.read_bytes()
        other_icon = "icon.png"
        shutil.copyfile(self.root / "icon.dds", self.root / other_icon)
        self.git("add", other_icon)
        for text in (
            b"",
            b"<iconFilename/>",
            b"<iconFilename>$data/example.dds</iconFilename>",
            b"<iconFilename>icon.png</iconFilename>",
        ):
            with self.subTest(icon=text):
                descriptor.write_bytes(original.replace(b"<iconFilename>icon.dds</iconFilename>", text))
                self.assert_rejected(self.verify([*FILES, other_icon]))

    def test_rejects_invalid_dds_headers_and_incorrect_icon_dimensions(self) -> None:
        icon = self.root / "icon.dds"
        original = icon.read_bytes()
        for case, content in (
            ("truncated", original[:20]),
            ("wrong magic", b"JPEG" + original[4:]),
            ("wrong header size", original[:4] + bytes(4) + original[8:]),
            ("wrong pixel format structure size", original[:76] + bytes(4) + original[80:]),
            ("missing DX10 extension", original[:84] + b"DX10" + original[88:128]),
            ("incorrect height", original[:12] + (513).to_bytes(4, "little") + original[16:]),
            ("incorrect width", original[:16] + (511).to_bytes(4, "little") + original[20:]),
        ):
            with self.subTest(case=case):
                icon.write_bytes(content)
                self.assert_rejected(self.verify())


if __name__ == "__main__":
    unittest.main()
