"""The suite never reaches the owner's real data."""

from __future__ import annotations

from pathlib import Path

from rendiciones.automation.browser import profile_dir
from rendiciones.config import Settings


def test_default_folders_are_temporary(tmp_path: Path) -> None:
    """A test that forgets to choose its folders gets temporary ones, not the project's."""
    folders = [Settings.from_env().data_dir, profile_dir()]

    assert all(folder.is_relative_to(tmp_path.resolve()) for folder in folders)
