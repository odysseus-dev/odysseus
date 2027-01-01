"""Other accounts on the same computer must not read keys and mail in the data folder."""
import os
import stat

import pytest

from core import platform_compat

pytestmark = pytest.mark.skipif(platform_compat.IS_WINDOWS, reason="POSIX permissions")


@pytest.mark.parametrize("before, after", [(0o755, 0o700), (0o775, 0o700), (0o750, 0o750), (0o777, 0o777), (0o700, 0o700)])
def test_only_default_modes_are_tightened(tmp_path, before, after):
    folder = tmp_path / "data"
    folder.mkdir()
    os.chmod(folder, before)
    platform_compat.lock_private_folder(folder)
    assert stat.S_IMODE(folder.stat().st_mode) == after


def test_a_missing_folder_is_ignored(tmp_path):
    platform_compat.lock_private_folder(tmp_path / "gone")
