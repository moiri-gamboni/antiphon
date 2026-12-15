import shutil
import tempfile
from pathlib import Path

import pytest


@pytest.fixture
def short_tmp():
    """A temporary directory with a short path: Unix socket paths are limited to ~100 bytes,
    and pytest's `tmp_path` exceeds that on macOS, or on Linux once a socket directory is added.
    Resolved, because /tmp is a symlink on macOS and a process reports its real directory."""
    path = Path(tempfile.mkdtemp(prefix="ap-", dir="/tmp")).resolve()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
