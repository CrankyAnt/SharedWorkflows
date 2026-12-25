from __future__ import annotations

import unittest
from pathlib import Path

from tests import temporary_support
from tests.hygiene_fixtures import fixture_repository, git
from tests.hygiene_process import hygiene


class ReuseSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = temporary_support.Directory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def repository(self, name: str, files: dict[str, str]) -> str:
        self.repo = fixture_repository(self.root / name, files)
        return git(self.repo, "rev-parse", "HEAD")

    def commit(self, files: dict[str, str | None]) -> str:
        for relative, content in files.items():
            path = self.repo / relative
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "feat: change")
        return git(self.repo, "rev-parse", "HEAD")

    def reuse(self, base: str, head: str, *arguments: str) -> tuple[str, str, str]:
        output, summary = self.root / "output.txt", self.root / "summary.md"
        output.write_text("", encoding="utf-8")
        summary.write_text("", encoding="utf-8")
        result = hygiene("changes", self.repo, "--base", base, "--head", head, "--compare", "direct", "--github-output", str(output),
                         "--summary", str(summary), *arguments)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        decisions = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
        return decisions["reuse"], result.stdout, summary.read_text(encoding="utf-8")

    def licensed(self) -> str:
        return self.repository("licensed", {"REUSE.toml": "version = 1\n", "LICENSES/MIT.txt": "MIT\n", "src/app.py": "print(1)\n"})

    def test_an_added_renamed_or_removed_file_selects_reuse(self) -> None:
        base = self.licensed()
        added = self.commit({"src/new.py": "print(2)\n"})
        decision, stdout, summary = self.reuse(base, added)
        self.assertEqual("true", decision, stdout)
        self.assertIn("`src/new.py` was added, renamed or removed", stdout)
        self.assertIn("| REUSE | yes |", summary)
        git(self.repo, "mv", "src/new.py", "src/moved.py")
        git(self.repo, "commit", "-q", "-m", "chore: rename")
        renamed = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual("true", self.reuse(added, renamed)[0])
        removed = self.commit({"src/moved.py": None})
        self.assertEqual("true", self.reuse(renamed, removed)[0])

    def test_a_change_to_reuse_toml_or_a_licence_text_selects_reuse(self) -> None:
        base = self.licensed()
        for relative, content in (("REUSE.toml", "version = 1\n# changed\n"), ("LICENSES/MIT.txt", "MIT licence\n")):
            with self.subTest(changed=relative):
                head = self.commit({relative: content})
                decision, stdout, _ = self.reuse(base, head)
                self.assertEqual("true", decision, stdout)
                self.assertIn(f"`{relative}` is the REUSE assignment or a licence text", stdout)
                base = head

    def test_a_change_to_a_nested_reuse_toml_or_a_dot_license_file_selects_reuse(self) -> None:
        spdx = "SPDX"
        base = self.repository("nested", {"sub/REUSE.toml": "version = 1\n", "src/data.bin": "x\n", "src/data.bin.license": f"{spdx}-License-Identifier: MIT\n"})
        for relative, content in (("sub/REUSE.toml", "version = 1\n# updated\n"), ("src/data.bin.license", f"{spdx}-License-Identifier: Apache-2.0\n")):
            with self.subTest(changed=relative):
                head = self.commit({relative: content})
                decision, stdout, _ = self.reuse(base, head)
                self.assertEqual("true", decision, stdout)
                base = head

    def test_a_change_to_an_spdx_or_reuse_tag_in_an_existing_file_selects_reuse(self) -> None:
        spdx, reuse = "SPDX", "REUSE"
        initial = f"# {spdx}-FileCopyrightText: 2025 Fixture\n# {spdx}-License-Identifier: MIT\nprint(1)\n"
        base = self.repository("tags", {"REUSE.toml": "version = 1\n", "src/app.py": initial})
        code_only = self.commit({"src/app.py": initial.replace("print(1)", "print(2)")})
        self.assertEqual("false", self.reuse(base, code_only)[0], "untouched SPDX header with code-only edit does not select REUSE")
        for label, updated in (
            ("copyright", initial.replace("2025", "2026")),
            ("license", initial.replace("MIT", "Apache-2.0")),
            ("ignore", initial + f"# {reuse}-IgnoreStart\n# ignored\n# {reuse}-IgnoreEnd\n"),
            ("snippet", initial + f"# {spdx}-SnippetBegin\n# {spdx}-SnippetEnd\n"),
        ):
            with self.subTest(tag=label):
                head = self.commit({"src/app.py": updated})
                decision, stdout, _ = self.reuse(code_only, head)
                self.assertEqual("true", decision, stdout)
                self.assertIn("`src/app.py` changed an SPDX or REUSE tag", stdout)
                git(self.repo, "reset", "--quiet", "--hard", code_only)

    def test_a_content_change_to_an_existing_file_does_not_select_reuse(self) -> None:
        base = self.licensed()
        head = self.commit({"src/app.py": "print(3)\n"})
        decision, stdout, summary = self.reuse(base, head)
        self.assertEqual("false", decision, stdout)
        self.assertIn("no file was added, renamed or removed, and neither REUSE.toml nor LICENSES/ changed", stdout)
        self.assertIn("| REUSE | no |", summary)
        self.assertEqual("true", self.reuse("0" * 40, head)[0], "an unreadable range runs every check")

    def test_without_reuse_toml_no_change_selects_reuse(self) -> None:
        base = self.repository("unlicensed", {"src/app.py": "print(1)\n"})
        added = self.commit({"src/new.py": "print(2)\n", "LICENSES/MIT.txt": "MIT\n"})
        git(self.repo, "mv", "src/new.py", "src/moved.py")
        git(self.repo, "commit", "-q", "-m", "chore: rename")
        renamed = git(self.repo, "rev-parse", "HEAD")
        removed = self.commit({"src/moved.py": None})
        for start, end, arguments in ((base, added, ()), (added, renamed, ()), (renamed, removed, ()), ("0" * 40, removed, ()),
                                      (base, removed, ("--definition", "src/*"))):
            with self.subTest(start=start, end=end, arguments=arguments):
                decision, stdout, _ = self.reuse(start, end, *arguments)
                self.assertEqual("false", decision, stdout)
                self.assertIn("the repository has no REUSE.toml", stdout)


if __name__ == "__main__":
    unittest.main()
