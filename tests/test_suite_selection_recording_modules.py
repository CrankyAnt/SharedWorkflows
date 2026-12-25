"""The shared CI modules that the recording step's commands load on Linux, against the digest of that platform."""

from __future__ import annotations

import unittest

from tests.recording_fixtures import requires_linux
from tests.recording_setups_support import LoadedModulesCases


@requires_linux
class LinuxLoadedModulesTests(LoadedModulesCases, unittest.TestCase):
    PLATFORM = "linux"


if __name__ == "__main__":
    unittest.main()
