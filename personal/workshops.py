"""Per-mind workshop directories inside this installation.

A workshop is an ordinary directory where one mind keeps the working artefacts
that must not be committed: scratch scripts, test data, temporary databases and
backups, logs and build output. It is housekeeping storage, not a sandbox — it
grants no access and withholds none, and the mind's execution is unrestricted
either way.

Control Room owns the location: one directory per Mycelium, under the running
installation root and named from the mind's own display name, so two minds never
share one. Each workshop carries a ``HOUSEHOLD.md`` log recording what is in it
and whether it can still be removed; the log assists manual housekeeping and is
neither watched nor enforced.
"""

from hashlib import sha256
from pathlib import Path
import re

from memories import InputError

# The running installation: the checkout this host serves from, which is where
# the operator's workshops belong. Never the memory data root.
INSTALL_ROOT = Path(__file__).resolve().parent.parent
DIRECTORY = "workshops"
LOG = "HOUSEHOLD.md"
MAX_SLUG = 64
_SLUG = re.compile(r"[^a-z0-9]+")

HOUSEHOLD = """# {name}'s household log

This directory is {name}'s workshop: scratch scripts, test data, temporary
databases and backups, logs and build output that must not be committed to a
project repository. It is ordinary storage, not a sandbox: the mind may create
any subdirectory here and remove anything it no longer needs.

Record an artefact below when you create it, and update or remove the entry when
you remove it. One entry per generated directory is enough; do not enumerate
every file inside it. Keep it terse:

- `path/to/thing` — what it is for; still needed | can be removed.

This log assists housekeeping; it is not an inventory. When asked to tidy the
workshop, read the log and then inspect the directory itself.
"""


def slug(name):
    """One mind's directory name: its display name, lowercased and reduced."""
    if not isinstance(name, str) or not name.strip():
        raise InputError("Choose a valid mind identity.")
    name = name.strip()
    reduced = _SLUG.sub("-", name.lower()).strip("-")[:MAX_SLUG].strip("-")
    if reduced:
        return reduced
    # A name that is not Latin script at all still needs its own stable
    # directory; hash the name rather than let two minds share one.
    return "mind-" + sha256(name.encode("utf-8")).hexdigest()[:16]


def path_for(name):
    """Where one mind's workshop belongs, whether or not it exists yet."""
    return INSTALL_ROOT / DIRECTORY / slug(name)


def ensure(name):
    """Create the workshop and its household log if absent; return the directory."""
    path = path_for(name)
    path.mkdir(parents=True, exist_ok=True)
    log = path / LOG
    if not log.exists():
        try:
            # Exclusive create: a log an operator already wrote, or a parallel
            # turn just made, is never overwritten.
            with open(log, "x", encoding="utf-8") as file:
                file.write(HOUSEHOLD.format(name=name.strip()))
        except FileExistsError:
            pass
    return path


def instruction(path):
    """The bootstrap note naming one workshop and how to keep its log."""
    return (
        f"Your workshop is {path}. Keep working files that do not belong in a project repository "
        "there — scratch scripts, test data, temporary databases and backups, logs and build "
        "output — and create subdirectories as you like. Maintain " + LOG + " beside them: record "
        "each artefact's relative path, its purpose and whether it can still be removed, when you "
        "create it or remove it; one entry per generated directory is enough."
    )
