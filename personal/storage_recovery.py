"""Recovery entry points for an interrupted store migration or relocation.

Call only inside `Library.operation`. Resuming finishes a migration whose
manifest or catalog switch was already published; discarding clears a
copy-phase attempt and its staging directory, leaving the retired source, the
catalog registration and the retirement evidence alone. A relocation is only
ever copied, never resumed in place, so an interrupted one is discarded. A live
or completed operation is never touched, and no path here creates a store
(audit MA-2, MA-3).
"""
from contextlib import closing
import json
from pathlib import Path
import re
import shutil

from memories import ID, InputError
from storage_migration import migrate, require


def recover(lib, scope, *, action=None):
    """Finish or discard one interrupted storage operation for a mind.

    A relocation is checked first: it switches the settings root and every
    binding in a single later transaction, so an interrupted one has nothing to
    resume and is discarded. Only when no relocation is outstanding does an
    interrupted migration apply.

    A published manifest or a switched catalog carries the evidence needed to
    resume a migration; a copy-phase or invalid attempt is still disposable, so
    it may be abandoned. Anything else is refused, naming the evidence that is
    missing.
    """
    require(isinstance(scope, str) and ID.fullmatch(scope), "Choose a mind to recover.")
    relocation = lib._journal_row(scope, "relocate")
    if relocation is not None and relocation["state"] != "done":
        return discard_relocation(lib, scope, relocation, action)
    journal = lib._journal_row(scope, "migrate")
    require(journal, "No interrupted migration to recover.")
    state = journal["state"]
    if state == "done":
        raise InputError("The migration is already complete. Nothing to recover.")
    if action not in (None, "resume", "abandon"):
        raise InputError("Choose 'resume' or 'abandon' for the interrupted migration.")
    if state in ("manifest", "switched"):
        if action == "abandon":
            raise InputError("The migration has already switched to the destination; the copy-phase "
                             "rollback evidence is gone. Resume the migration instead.")
        return {**migrate(lib, scope), "action": "resumed"}
    if state in ("copy", "invalid"):
        if action == "resume":
            return {**migrate(lib, scope), "action": "resumed"}
        return discard(lib, scope, journal)
    raise InputError(f"The migration journal is in state {state!r}, which has no recovery evidence. "
                     "Manual reconciliation is required.")


def discard(lib, scope, journal):
    """Clear a copy-phase journal and its disposable staging directory.

    Only a `copy` or `invalid` attempt may be discarded: the legacy source is
    still in place and no switch has been published."""
    detail = journal.get("detail") or {}
    with closing(lib._catalog_db()) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state,detail FROM storage_journal WHERE id=?", ("migrate:" + scope,)).fetchone()
        require(row == (journal["state"], json.dumps(detail, sort_keys=True)),
                "The migration journal changed. Retry the recovery.")
        require(row[0] in ("copy", "invalid"), "Only a copy-phase migration can be discarded.")
        db.execute("DELETE FROM storage_journal WHERE id=?", ("migrate:" + scope,))
    attempt = detail.get("attempt")
    if isinstance(attempt, str) and re.fullmatch("[0-9a-f]{32}", attempt):
        stage = lib.mycelium_root / (".migration-" + attempt)
        if stage.is_dir():
            shutil.rmtree(stage, ignore_errors=True)
            lib._fsync_directory(lib.mycelium_root)
    return {"scope": scope, "action": "abandoned", "state": journal["state"],
            "layout": lib.layout(scope), "journal": lib._journal_row(scope, "migrate")}


def discard_relocation(lib, scope, journal, action):
    """Clear an interrupted relocation journal and its disposable copy.

    A relocation copies into the new root and switches the settings root and all
    bindings only in the final transaction, so before that commit every mind
    still resolves at the old root: the attempt is discarded, never resumed. The
    staged copy and the not-yet-switched directory under the new root are the
    only things removed; the source directory is left exactly where it is."""
    if action not in (None, "abandon"):
        raise InputError("An interrupted relocation is discarded, not resumed. "
                         "Abandon it, then retry the relocation from Settings.")
    detail = journal.get("detail") or {}
    # A journal still present with the destination already configured means the
    # switch committed but the row was not cleared; deleting the live directory
    # would destroy the mind, so refuse and leave it for manual reconciliation.
    require(isinstance(detail.get("target"), str) and str(lib.mycelium_root) != detail["target"],
            "The Mycelium root already moved. Manual reconciliation is required.")
    attempt, slug = detail.get("attempt"), detail.get("slug")
    require(isinstance(attempt, str) and re.fullmatch("[0-9a-f]{32}", attempt)
            and isinstance(slug, str) and re.fullmatch("[a-z0-9-]+", slug),
            "Inconsistent relocation evidence. Manual recovery required.")
    with closing(lib._catalog_db()) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state,detail FROM storage_journal WHERE id=?", ("relocate:" + scope,)).fetchone()
        require(row == (journal["state"], json.dumps(detail, sort_keys=True)),
                "The relocation journal changed. Retry the recovery.")
        require(row[0] in ("copy", "ready", "published", "invalid"),
                "Only an interrupted relocation can be discarded.")
        db.execute("DELETE FROM storage_journal WHERE id=?", ("relocate:" + scope,))
    target = Path(detail["target"])
    for path in (target / (".relocation-" + attempt), target / slug):
        if not path.is_symlink() and path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
    if target.is_dir():
        lib._fsync_directory(target)
    return {"scope": scope, "action": "abandoned", "state": journal["state"],
            "layout": lib.layout(scope), "journal": lib._journal_row(scope, "relocate")}
