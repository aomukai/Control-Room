"""Recovery entry points for an interrupted store migration.

Call only inside `Library.operation`. Resuming finishes a migration whose
manifest or catalog switch was already published; discarding clears a
copy-phase attempt and its staging directory, leaving the retired source, the
catalog registration and the retirement evidence alone. A live or completed
operation is never touched, and no path here creates a store (audit MA-2, MA-3).
"""
from contextlib import closing
import json
import re
import shutil

from memories import ID, InputError
from storage_migration import migrate, require


def recover(lib, scope, *, action=None):
    """Finish or discard one interrupted migration.

    A published manifest or a switched catalog carries the evidence needed to
    resume; a copy-phase or invalid attempt is still disposable, so it may be
    abandoned. Anything else is refused, naming the evidence that is missing.
    """
    require(isinstance(scope, str) and ID.fullmatch(scope), "Choose a mind to recover.")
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
