"""Helpers shared by the Qt window tests."""

import tempfile
from pathlib import Path

from compare_tool.config import SettingsStore


def temp_store(case):
    """A settings store in a temporary folder that goes with the test case, so
    nothing a test saves reaches the personal settings file."""
    folder = tempfile.TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    return SettingsStore(Path(folder.name) / 'settings.yaml')
