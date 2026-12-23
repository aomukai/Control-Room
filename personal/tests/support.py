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


def own_data_root(root):
    """Enrol a synthetic data root in the live storage registry.

    ``agent_sandbox.reserve_mounts`` (used by ``sandbox_command`` and the native
    launchers) verifies the mount owner through the host registry and refuses an
    unregistered root (audit A1). A test that fabricates a ``data_root`` without
    opening a Library must enrol it first, exactly as the host process does; the
    returned owner is held by the caller for the test's lifetime.
    """
    from storage_authority import acquire
    return acquire(Path(root).resolve())


def legacy_schema(library, db):
    """Minimum readable schema for catalog and routing fixtures without a native writer."""
    library.base_reader = library.cell_reader = "fixture"
    db.execute("""CREATE TABLE memories(id PRIMARY KEY,reader,weights,weight_hash,payload_hash,
               length,cluster,event_time,added_time,source)""")
    db.execute("CREATE TABLE links(src,dst,relation)")
