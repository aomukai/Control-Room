"""Helpers shared by platform-aware tests."""
from functools import lru_cache
from pathlib import Path
import os
import tempfile


@lru_cache(maxsize=1)
def symlinks_available():
    try:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.write_text("x", encoding="utf-8")
            link = Path(directory) / "link"
            link.symlink_to(target)
    except (OSError, NotImplementedError):
        return False
    return True


@lru_cache(maxsize=1)
def hardlinks_available():
    try:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.write_text("x", encoding="utf-8")
            os.link(target, Path(directory) / "link")
    except (OSError, NotImplementedError, AttributeError):
        return False
    return True
