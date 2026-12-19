from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import unittest
import zipfile
from collections import namedtuple
from pathlib import Path
from unittest import mock

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

RESOURCES = REPOSITORY_ROOT / "actions" / "repository-hygiene"

sys.path.insert(0, str(RESOURCES))
import install_tools  # noqa: E402
from tests import temporary_support

VERSION_INFO = namedtuple("version_info", "major minor micro releaselevel serial")



class InstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = temporary_support.Directory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.releases = self.root / "releases"
        self.installer = install_tools

    def _release(self, repository: str, version: str, asset: str, members: dict[str, bytes], *, tag_prefix: str = "v") -> str:
        directory = self.releases / repository / "releases" / "download" / f"{tag_prefix}{version}"
        directory.mkdir(parents=True, exist_ok=True)
        buffer = io.BytesIO()
        if asset.endswith(".zip"):
            with zipfile.ZipFile(buffer, "w") as bundle:
                for name, content in members.items():
                    bundle.writestr(name, content)
        else:
            with tarfile.open(fileobj=buffer, mode="w:xz" if asset.endswith(".xz") else "w:gz") as bundle:
                for name, content in members.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(content)
                    info.mode = 0o755
                    bundle.addfile(info, io.BytesIO(content))
        (directory / asset).write_bytes(buffer.getvalue())
        return hashlib.sha256(buffer.getvalue()).hexdigest()

    def _pins(self, sha_a: str, sha_b: str) -> dict:
        return {
            "node": {"version": "24.22.0"},
            "tools": {
                "alpha": {"repository": "fixture/alpha", "version": "1.2.3", "checksums": "alpha_{version}_checksums.txt",
                          "platforms": {"test-x64": {"asset": "alpha_{version}_test.tar.gz", "binary": "alpha", "sha256": sha_a}}},
                "beta": {"repository": "fixture/beta", "version": "2.0.0", "checksums": None,
                         "platforms": {"test-x64": {"asset": "beta-v{version}.tar.xz", "binary": "beta-v{version}/beta", "sha256": sha_b}}},
            },
        }

    def test_matching_checksums_install_every_tool_as_an_executable(self) -> None:
        sha_a = self._release("fixture/alpha", "1.2.3", "alpha_1.2.3_test.tar.gz", {"alpha": b"#!/bin/sh\necho alpha\n", "README": b"x"})
        sha_b = self._release("fixture/beta", "2.0.0", "beta-v2.0.0.tar.xz", {"beta-v2.0.0/beta": b"#!/bin/sh\necho beta\n"})
        destination = self.root / "tools"
        installed = self.installer.install(self._pins(sha_a, sha_b), "test-x64", destination, base_url=self.releases.as_uri())
        self.assertEqual([destination / "alpha", destination / "beta"], installed)
        self.assertEqual(b"#!/bin/sh\necho beta\n", (destination / "beta").read_bytes())
        if os.name != "nt":
            self.assertTrue(os.access(destination / "beta", os.X_OK))

    def test_installs_a_release_with_an_unprefixed_two_part_tag(self) -> None:
        content = b"#!/bin/sh\necho compiler\n"
        digest = self._release("fixture/compiler", "0.749", "compiler.zip", {"compiler": content}, tag_prefix="")
        pins = self._pins("0" * 64, "0" * 64)
        pins["tools"]["compiler"] = {
            "repository": "fixture/compiler", "version": "0.749", "tag-prefix": "", "checksums": None,
            "platforms": {"test-x64": {"asset": "compiler.zip", "binary": "compiler", "sha256": digest}},
        }
        pins_path = self.root / "pins.json"
        pins_path.write_text(json.dumps(pins), encoding="utf-8")
        destination = self.root / "tools"
        result = subprocess.run(
            [sys.executable, str(RESOURCES / "install_tools.py"), "--pins", str(pins_path), "--platform", "test-x64",
             "--destination", str(destination), "--release-base-url", self.releases.as_uri(), "--tool", "compiler"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(content, (destination / "compiler").read_bytes())

    def test_a_checksum_mismatch_installs_nothing(self) -> None:
        sha_a = self._release("fixture/alpha", "1.2.3", "alpha_1.2.3_test.tar.gz", {"alpha": b"alpha"})
        self._release("fixture/beta", "2.0.0", "beta-v2.0.0.tar.xz", {"unrelated": b"beta"})
        destination = self.root / "tools"
        pins_path = self.root / "pins.json"
        pins = self._pins(sha_a, "0" * 64)
        pins["tools"]["beta"]["platforms"]["test-x64"]["binary-sha256"] = hashlib.sha256(b"beta").hexdigest()
        pins_path.write_text(json.dumps(pins), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(RESOURCES / "install_tools.py"), "--pins", str(pins_path), "--platform", "test-x64", "--destination", str(destination), "--release-base-url", self.releases.as_uri()],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("beta 2.0.0: beta-v2.0.0.tar.xz has sha256", result.stderr)
        self.assertIn("nothing was installed", result.stderr)
        self.assertFalse(destination.exists())

    def test_a_missing_platform_entry_or_tool_is_an_error(self) -> None:
        sha_a = self._release("fixture/alpha", "1.2.3", "alpha_1.2.3_test.tar.gz", {"alpha": b"alpha"})
        pins = self._pins(sha_a, "0" * 64)
        with self.assertRaisesRegex(self.installer.InstallError, "no other-x64 entry for alpha"):
            self.installer.install(pins, "other-x64", self.root / "tools", ["alpha"], base_url=self.releases.as_uri())
        with self.assertRaisesRegex(self.installer.InstallError, "no tool gamma"):
            self.installer.install(pins, "test-x64", self.root / "tools", ["gamma"], base_url=self.releases.as_uri())

    def test_without_a_platform_the_installer_takes_that_of_the_machine(self) -> None:
        for system, processor, expected in (("Linux", "x86_64", "linux-x64"), ("Windows", "AMD64", "windows-x64"), ("Linux", "aarch64", "linux-arm64"),
                                            ("Windows", "ARM64", "windows-arm64"), ("Darwin", "arm64", "macos-arm64"), ("FreeBSD", "riscv64", "freebsd-riscv64")):
            with self.subTest(system=system, processor=processor):
                self.assertEqual(expected, self.installer.machine_platform(system, processor))
        own = self.installer.machine_platform()
        sha_a = self._release("fixture/alpha", "1.2.3", "alpha_1.2.3_test.tar.gz", {"alpha": b"alpha"})
        pins = self._pins(sha_a, "0" * 64)
        pins["tools"]["alpha"]["platforms"] = {own: pins["tools"]["alpha"]["platforms"]["test-x64"]}
        pins_path = self.root / "pins.json"
        pins_path.write_text(json.dumps(pins), encoding="utf-8")
        script = [sys.executable, str(RESOURCES / "install_tools.py"), "--pins", str(pins_path), "--release-base-url", self.releases.as_uri()]
        installed = subprocess.run([*script, "--destination", str(self.root / "tools"), "--tool", "alpha"], capture_output=True, text=True)
        self.assertEqual(0, installed.returncode, installed.stderr)
        self.assertEqual(b"alpha", (self.root / "tools" / "alpha").read_bytes())
        missing = subprocess.run([*script, "--destination", str(self.root / "other"), "--tool", "beta"], capture_output=True, text=True)
        self.assertEqual(1, missing.returncode)
        self.assertIn(f"the pins file holds no {own} entry for beta 2.0.0", missing.stderr, "the error names the tool and the platform")
        self.assertFalse((self.root / "other").exists(), "nothing is installed for a platform without an asset")

    def test_only_selected_tools_are_installed(self) -> None:
        sha_a = self._release("fixture/alpha", "1.2.3", "alpha_1.2.3_test.tar.gz", {"alpha": b"alpha"})
        destination = self.root / "tools"
        installed = self.installer.install(self._pins(sha_a, "0" * 64), "test-x64", destination, ["alpha"], base_url=self.releases.as_uri())
        self.assertEqual([destination / "alpha"], installed)

    def test_cache_key_changes_with_pin_platform_and_tool_selection(self) -> None:
        sha_a = self._release("fixture/alpha", "1.2.3", "alpha_1.2.3_test.tar.gz", {"alpha": b"alpha"})
        sha_b = self._release("fixture/beta", "2.0.0", "beta-v2.0.0.tar.xz", {"beta-v2.0.0/beta": b"beta"})
        pins = self._pins(sha_a, sha_b)
        key_ab = self.installer.cache_key(pins, "test-x64", ["alpha", "beta"])
        self.assertEqual(key_ab, self.installer.cache_key(pins, "test-x64", ["beta", "alpha"]), "tool order does not alter the key")
        self.assertNotEqual(key_ab, self.installer.cache_key(pins, "test-x64", ["alpha"]))
        changed = self._pins(sha_a, "1" * 64)
        self.assertNotEqual(key_ab, self.installer.cache_key(changed, "test-x64", ["alpha", "beta"]))
        self.assertEqual(self.installer.cache_key(pins, "test-x64", ["alpha"]), self.installer.cache_key(changed, "test-x64", ["alpha"]),
                         "an unselected tool pin does not alter the key")
        changed["tools"]["alpha"]["tag-prefix"] = ""
        self.assertNotEqual(self.installer.cache_key(pins, "test-x64", ["alpha"]), self.installer.cache_key(changed, "test-x64", ["alpha"]))
        pins_path = self.root / "pins.json"
        pins_path.write_text(json.dumps(pins), encoding="utf-8")
        cli = subprocess.run([sys.executable, str(RESOURCES / "install_tools.py"), "--pins", str(pins_path), "--platform", "test-x64",
                              "--print-cache-key", "--tool", "alpha", "--tool", "beta"], capture_output=True, text=True, check=False)
        self.assertEqual(0, cli.returncode, cli.stderr)
        self.assertEqual(key_ab, cli.stdout.strip())

    def test_release_only_cache_key_does_not_depend_on_python_interpreter(self) -> None:
        sha_a = self._release("fixture/alpha", "1.2.3", "alpha_1.2.3_test.tar.gz", {"alpha": b"alpha"})
        sha_b = self._release("fixture/beta", "2.0.0", "beta-v2.0.0.tar.xz", {"beta-v2.0.0/beta": b"beta"})
        pins = self._pins(sha_a, sha_b)
        with mock.patch.object(sys, "version_info", VERSION_INFO(3, 14, 10, "final", 0)), mock.patch.object(sys, "executable", str(self.root / "py-a" / "python")):
            key_a = self.installer.cache_key(pins, "test-x64", ["alpha", "beta"])
        with mock.patch.object(sys, "version_info", VERSION_INFO(3, 14, 11, "beta", 2)), mock.patch.object(sys, "executable", str(self.root / "py-b" / "python")):
            key_b = self.installer.cache_key(pins, "test-x64", ["alpha", "beta"])
        self.assertEqual(key_a, key_b)

    def test_cached_release_tools_with_matching_pin_skip_downloading(self) -> None:
        sha_a = self._release("fixture/alpha", "1.2.3", "alpha_1.2.3_test.tar.gz", {"alpha": b"alpha"})
        destination = self.root / "tools"
        pins = self._pins(sha_a, "0" * 64)
        self.installer.install(pins, "test-x64", destination, ["alpha"], base_url=self.releases.as_uri())
        downloads: list[str] = []

        def fail_download(url: str) -> bytes:
            downloads.append(url)
            raise AssertionError(f"unexpected download {url}")

        installed = self.installer.install(pins, "test-x64", destination, ["alpha"], base_url=self.releases.as_uri(), fetch=fail_download)
        self.assertEqual([destination / "alpha"], installed)
        self.assertEqual([], downloads)

    def test_cached_release_tool_reinstalls_when_pin_changes(self) -> None:
        sha_v1 = self._release("fixture/alpha", "1.2.3", "alpha_1.2.3_test.tar.gz", {"alpha": b"v1"})
        sha_v2 = self._release("fixture/alpha", "1.2.4", "alpha_1.2.4_test.tar.gz", {"alpha": b"v2"})
        destination = self.root / "tools"
        self.installer.install(self._pins(sha_v1, "0" * 64), "test-x64", destination, ["alpha"], base_url=self.releases.as_uri())
        pins_v2 = self._pins(sha_v2, "0" * 64)
        pins_v2["tools"]["alpha"]["version"] = "1.2.4"
        self.installer.install(pins_v2, "test-x64", destination, ["alpha"], base_url=self.releases.as_uri())
        self.assertEqual(b"v2", (destination / "alpha").read_bytes())


def wheel(directory: Path, name: str, version: str, module: str, entry_point: bool) -> str:
    """A pure-Python wheel of ``module``, with a console script named ``name`` when ``entry_point`` is set."""
    info = f"{name}-{version}.dist-info"
    files = {
        f"{name}/__init__.py": module,
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    if entry_point:
        files[f"{info}/entry_points.txt"] = f"[console_scripts]\n{name} = {name}:main\n"
    files[f"{info}/RECORD"] = "".join(f"{path},,\n" for path in files) + f"{info}/RECORD,,\n"
    path = directory / f"{name}-{version}-py3-none-any.whl"
    directory.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as bundle:
        for member, content in files.items():
            bundle.writestr(member, content)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PythonToolInstallerTests(unittest.TestCase):
    """A Python tool installs from its hash lock into a virtual environment of the running interpreter."""

    def setUp(self) -> None:
        self.temporary = temporary_support.Directory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.index = self.root / "index"
        self.tool_sha = wheel(self.index, "alpha", "1.0.0", "def main():\n    import backend\n    print('alpha ran with', backend.NAME)\n", True)
        self.sibling_sha = wheel(self.index, "beta", "1.0.0", "def main():\n    import backend\n    print('beta ran with', backend.NAME)\n", True)
        self.backend_sha = wheel(self.index, "backend", "2.0.0", "NAME = 'backend'\n", False)

    def pins(self, tool_sha: str, *, include_sibling: bool = False) -> dict:
        python_tools = {
            "alpha": {
                "requirement": "alpha", "version": "1.0.0", "build": ["backend"],
                "packages": {"alpha": {"version": "1.0.0", "sha256": [tool_sha]}, "backend": {"version": "2.0.0", "sha256": ["0" * 64, self.backend_sha]}},
            },
        }
        if include_sibling:
            python_tools["beta"] = {
                "requirement": "beta", "version": "1.0.0", "build": ["backend"],
                "packages": {"beta": {"version": "1.0.0", "sha256": [self.sibling_sha]}, "backend": {"version": "2.0.0", "sha256": [self.backend_sha]}},
            }
        return {"node": {"version": "24.22.0"}, "tools": {}, "python": python_tools}

    def test_a_locked_python_tool_runs_from_the_tools_directory(self) -> None:
        destination = self.root / "tools"
        installed = install_tools.install(self.pins(self.tool_sha), "test-x64", destination, ["alpha"], python_find_links=self.index)
        executable = destination / ("alpha.exe" if os.name == "nt" else "alpha")
        self.assertEqual([executable], installed)
        result = subprocess.run([str(executable)], capture_output=True, text=True, check=False)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual("alpha ran with backend", result.stdout.strip())

    def test_a_sha256_outside_the_lock_installs_nothing(self) -> None:
        destination = self.root / "tools"
        with self.assertRaisesRegex(install_tools.InstallError, "alpha 1.0.0: pip refused the locked packages"):
            install_tools.install(self.pins("1" * 64), "test-x64", destination, ["alpha"], python_find_links=self.index)
        self.assertEqual([], [path.name for path in destination.iterdir()] if destination.exists() else [])

    def test_a_cached_python_tool_with_matching_pin_skips_rebuilding_the_venv(self) -> None:
        destination = self.root / "tools"
        pins = self.pins(self.tool_sha)
        install_tools.install(pins, "test-x64", destination, ["alpha"], python_find_links=self.index)
        # Passing a missing find_links directory proves pip is not invoked again when the pin matches.
        installed = install_tools.install(pins, "test-x64", destination, ["alpha"], python_find_links=self.root / "missing-index")
        executable = destination / ("alpha.exe" if os.name == "nt" else "alpha")
        self.assertEqual([executable], installed)
        result = subprocess.run([str(executable)], capture_output=True, text=True, check=False)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual("alpha ran with backend", result.stdout.strip())

    def _break_venv_interpreter(self, environment: Path) -> None:
        missing_dir = self.root / "missing-python"
        if os.name == "nt":
            config = environment / "pyvenv.cfg"
            lines = []
            for line in config.read_text(encoding="utf-8").splitlines():
                if line.startswith("home ="):
                    lines.append(f"home = {missing_dir}")
                elif line.startswith("executable ="):
                    lines.append(f"executable = {missing_dir / 'python.exe'}")
                else:
                    lines.append(line)
            config.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return
        python_link = environment / "bin" / "python"
        python_link.unlink()
        python_link.symlink_to(missing_dir / "bin" / "python3")

    def test_unstartable_cached_python_tool_rebuilds_only_itself_and_preserves_siblings_and_pip_cache(self) -> None:
        pins = self.pins(self.tool_sha, include_sibling=True)
        pip_cache = self.root / "pip-cache"
        pip_cache.mkdir()
        sentinel = pip_cache / "sentinel.bin"
        sentinel.write_bytes(b"keep-pip-download-cache")
        destination = self.root / "tools-rebuild"
        case_index = self.root / "index-rebuild"
        case_index.mkdir()
        for wheel_file in self.index.glob("*.whl"):
            (case_index / wheel_file.name).write_bytes(wheel_file.read_bytes())
        install_tools.install(pins, "test-x64", destination, ["alpha", "beta"], python_find_links=case_index)
        # Removing beta's wheel proves beta is reused from cache and never rebuilt when only alpha is broken.
        (case_index / "beta-1.0.0-py3-none-any.whl").unlink()
        alpha_exe = destination / ("alpha.exe" if os.name == "nt" else "alpha")
        beta_exe = destination / ("beta.exe" if os.name == "nt" else "beta")
        for mode in ("missing-base-interpreter", "corrupted-launcher"):
            with self.subTest(mode=mode):
                if mode == "missing-base-interpreter":
                    self._break_venv_interpreter(destination / "alpha-venv")
                else:
                    alpha_exe.write_bytes(b"not-a-runnable-launcher\n")
                with mock.patch.dict(os.environ, {"PIP_CACHE_DIR": str(pip_cache)}):
                    installed = install_tools.install(pins, "test-x64", destination, ["alpha", "beta"], python_find_links=case_index)
                self.assertEqual([alpha_exe, beta_exe], installed)
                alpha_run = subprocess.run([str(alpha_exe)], capture_output=True, text=True, check=False)
                self.assertEqual(0, alpha_run.returncode, alpha_run.stdout + alpha_run.stderr)
                self.assertEqual("alpha ran with backend", alpha_run.stdout.strip())
                beta_run = subprocess.run([str(beta_exe)], capture_output=True, text=True, check=False)
                self.assertEqual(0, beta_run.returncode, beta_run.stdout + beta_run.stderr)
                self.assertEqual("beta ran with backend", beta_run.stdout.strip())
                self.assertEqual(b"keep-pip-download-cache", sentinel.read_bytes())

    def test_unrecoverable_rebuild_or_unstartable_rebuilt_launcher_fails_with_install_error(self) -> None:
        dummy_tool = {"dummy": {"repository": "fixture/dummy", "version": "1.0.0", "checksums": None,
                                "platforms": {"test-x64": {"asset": "dummy.tar.gz", "binary": "dummy", "sha256": "0" * 64}}}}
        destination = self.root / "tools-broken"
        pins = self.pins(self.tool_sha)
        pins["tools"] = dummy_tool
        install_tools.install(pins, "test-x64", destination, ["alpha"], python_find_links=self.index)
        self._break_venv_interpreter(destination / "alpha-venv")
        pins_path = self.root / "pins-alpha.json"
        pins_path.write_text(json.dumps(pins), encoding="utf-8")
        failed_rebuild = subprocess.run(
            [sys.executable, str(RESOURCES / "install_tools.py"), "--pins", str(pins_path), "--platform", "test-x64",
             "--destination", str(destination), "--tool", "alpha", "--python-find-links", str(self.root / "missing-index")],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(1, failed_rebuild.returncode, failed_rebuild.stdout + failed_rebuild.stderr)
        self.assertIn("::error::", failed_rebuild.stderr)
        self.assertEqual([], [path.name for path in destination.iterdir()])

        broken_index = self.root / "broken-index"
        broken_sha = wheel(broken_index, "broken", "1.0.0", "import sys\ndef main():\n    sys.stderr.write('startup crash\\n')\n    raise SystemExit(1)\n", True)
        broken_pins = {"node": {"version": "24.22.0"}, "tools": {}, "python": {"broken": {
            "requirement": "broken", "version": "1.0.0", "build": [],
            "packages": {"broken": {"version": "1.0.0", "sha256": [broken_sha]}}}}}
        broken_dest = self.root / "tools-unstartable"
        with self.assertRaises(install_tools.InstallError):
            install_tools.install(broken_pins, "test-x64", broken_dest, ["broken"], python_find_links=broken_index)
        self.assertEqual([], [path.name for path in broken_dest.iterdir()])

    def test_python_tool_cache_key_changes_with_exact_version_and_resolved_path(self) -> None:
        pins = self.pins(self.tool_sha)
        py_a = self.root / "py-a" / "python"
        py_b = self.root / "py-b" / "python"
        py_a.parent.mkdir(parents=True, exist_ok=True)
        py_b.parent.mkdir(parents=True, exist_ok=True)
        py_a.write_text("", encoding="utf-8")
        py_b.write_text("", encoding="utf-8")

        def key_for(version: tuple, executable: Path) -> str:
            with mock.patch.object(sys, "version_info", VERSION_INFO(*version)), mock.patch.object(sys, "executable", str(executable)):
                return install_tools.cache_key(pins, "test-x64", ["alpha"])

        base = key_for((3, 14, 10, "final", 0), py_a)
        self.assertEqual(base, key_for((3, 14, 10, "final", 0), py_a))
        self.assertNotEqual(base, key_for((3, 14, 11, "final", 0), py_a), "patch version changes the key")
        beta_1 = key_for((3, 14, 10, "beta", 1), py_a)
        beta_2 = key_for((3, 14, 10, "beta", 2), py_a)
        self.assertNotEqual(base, beta_1, "prerelease level changes the key")
        self.assertNotEqual(beta_1, beta_2, "prerelease serial changes the key")
        self.assertNotEqual(base, key_for((3, 14, 10, "final", 0), py_b), "resolved interpreter path changes the key")
        if os.name != "nt":
            symlink = self.root / "py-link"
            symlink.symlink_to(py_a)
            self.assertEqual(base, key_for((3, 14, 10, "final", 0), symlink), "a symlink resolving to the same interpreter keeps the key")


if __name__ == "__main__":
    unittest.main()
