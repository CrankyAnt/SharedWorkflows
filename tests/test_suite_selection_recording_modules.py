"""The shared CI modules that the recording step's commands load, against the set that ``recording_modules.py`` names."""

from __future__ import annotations

import json
import sys
import unittest

from tests.recording_fixtures import RECORDING, RecordingFixture, load_recording, requires_linux, suite

MODULE_PROBE = """\
import json
import runpy
import sys
from pathlib import Path

script, report, *arguments = sys.argv[1:]
sys.argv = [script, *arguments]
code = 0
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as stopped:
    code = stopped.code if isinstance(stopped.code, int) else (0 if stopped.code is None else 1)
shared = Path(script).resolve().parents[1]
files = {Path(module.__file__).resolve() for module in list(sys.modules.values()) if getattr(module, "__file__", None)}
Path(report).write_text(json.dumps(sorted(path.as_posix() for path in files if path.is_relative_to(shared))), encoding="utf-8")
sys.exit(code)
"""


class RecordingModulesTests(unittest.TestCase):
    """The modules of the shared CI that the recording step's commands load stay inside the set that the selection rule
    and the shared digest name (``recording_modules.py``), so that a later import on a recording path cannot leave it."""

    def setUp(self) -> None:
        class ProbedRecording(RecordingFixture):
            def command(probed, *arguments: str) -> list[str]:
                return [sys.executable, "-c", MODULE_PROBE, str(RECORDING), str(probed.base / "loaded.json"), *arguments]

            def loaded(probed) -> set[str]:
                return set(json.loads((probed.base / "loaded.json").read_text(encoding="utf-8")))

        self.allowed = {path.resolve().as_posix() for path in load_recording().loaded_modules(RECORDING.resolve())}
        self.fixture = ProbedRecording(self.addCleanup, {"tests/a.py": "print('a')\n"}, [suite("a", ["tests/a.py"], paths=["tests/a.py"])])

    def assertLoadsOnlyTheSet(self, ran) -> None:
        self.assertEqual(0, ran.returncode, ran.stdout + ran.stderr)
        loaded = self.fixture.loaded()
        self.assertIn(next(path for path in self.allowed if path.endswith("/suite_list.py")), loaded)
        self.assertLessEqual(loaded, self.allowed, "a module outside the set that recording_modules.py names")

    def test_the_set_holds_the_modules_that_recording_py_loads_and_not_those_that_only_select_imports(self) -> None:
        names = {path.rsplit("/", 1)[-1] for path in self.allowed}
        self.assertLessEqual({"recording.py", "suite_list.py", "recording_modules.py"}, names)
        self.assertFalse({"suite_selection.py", "ci_definition.py", "revisions.py", "reuse.py", "unrecorded.py"} & names,
                         "selection code is not loaded by the recording step")

    def test_digest_loads_only_the_set(self) -> None:
        self.assertLoadsOnlyTheSet(self.fixture.run("digest"))

    @requires_linux
    def test_start_exec_check_and_apply_load_only_the_set(self) -> None:
        self.assertLoadsOnlyTheSet(self.fixture.start())
        self.assertLoadsOnlyTheSet(self.fixture.exec_entry("tests/a.py"))
        self.assertLoadsOnlyTheSet(self.fixture.check())
        self.assertLoadsOnlyTheSet(self.fixture.apply())


if __name__ == "__main__":
    unittest.main()
