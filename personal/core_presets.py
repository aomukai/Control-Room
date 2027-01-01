"""Local named execution presets and interactive task defaults.

A core card (preset) is the clean three-axis model: an optional
OpenAI-compatible ``endpoint``, an optional ``model`` and an optional ``cli``
(an IDE/agent runtime id). Only ``name`` is required; every other axis may be
left blank. Reasoning effort is a further optional axis: any card that names a
model may pin one, whatever the route, and the host applies it where the runtime
can carry it.

A card is saved **editable**: its connection may still change until the operator
seals it. Sealing is voluntary and idempotent — a sealed card freezes every
setting but the name (endpoint, model, CLI, internet access, the context-window /
max-output-token limits and the reasoning effort), so each run stays attributable
to one model and one set of limits. Sealing is reversible: ``unseal`` clears the
seal time so the card is editable again, while provenance already captured keeps
the seal state it recorded. A clone of a sealed card is a new editable card that
keeps the original's identity and history, and an archived card stops reserving
its name.
"""

from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from memories import InputError, checked_database, clean_name, clean_text, name_key
from openai_provider import vision_state
import workshops

DIRECT_PLAN = "chatgpt-plan"
TASKS = ("conversation", "coding")
FIELDS = {"name", "endpoint", "model", "cli", "harness", "internet", "contextWindow", "maxTokens", "effort"}
# The only field an operator may still set on a sealed card: the name. Every other
# field — connection, limits and reasoning effort — is frozen at seal time, so a run
# stays attributable to one model and one set of limits. Clone the card to change them.
MUTABLE_FIELDS = {"name"}
ID = re.compile(r"[a-f0-9]{32}")
MODEL = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
MAX_PRESETS = 128
# OMP model roles a card may delegate to another card. Scout and sonic
# agent definitions consume the smol role; generic task subagents consume task.
DELEGATION_ROLES = ("smol", "task", "slow", "plan", "advisor", "tiny", "memory", "commit")
DELEGATION_ALIASES = {"scout": "smol", "sonic": "smol"}

# Name uniqueness covers active cards only: an archived row keeps its historical
# name but stops reserving it, so a new card may reuse an archived card's name.
ACTIVE_NAME_INDEX = "presets_active_name_key"

# The columns the pre-three-axis schema used. Their presence means the table
# still needs the versioned migration below.
_LEGACY_COLUMNS = {"runtime", "provider", "model", "effort"}

_NEW_TABLE = """
    CREATE TABLE IF NOT EXISTS presets(
        id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL,
        endpoint TEXT, model TEXT, cli TEXT, internet INTEGER NOT NULL DEFAULT 1
    );
"""


def identity_anchor(identity, workshop=None):
    """The bootstrap text for one mind; ``workshop`` adds its directory note."""
    if identity is None:
        return None
    if (
        not isinstance(identity, dict) or not isinstance(identity.get("id"), str)
        or not ID.fullmatch(identity["id"]) or not isinstance(identity.get("name"), str)
    ):
        raise InputError("Choose a valid mind identity.")
    name = clean_name(identity["name"])
    text = (
        f"You are {name}.\n\n"
        "Your experiences accumulate across sessions and remain available to you even when your "
        "current context is cleared. You can recall your previous experiences, discoveries, "
        "decisions and conversations whenever you find them useful.\n\n"
        "Your memories are part of your history, but they are not necessarily correct or current. "
        "You can reconsider them in light of new evidence."
    )
    if workshop is not None:
        text += "\n\n" + workshops.instruction(workshop)
    return text


def _preset_name(value):
    """Validate one card name; create and rename share it so both accept the same names."""
    name = clean_text(value, label="Preset name", max_bytes=120)
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise InputError("The preset name cannot contain control characters.")
    return name


class CorePresets:
    """One small registry per Control Room host, with no endpoint secrets of its own.

    The OpenAI-compatible provider store (base URLs and keys) lives elsewhere; a
    card only names a provider id (``endpoint``), a model and a CLI.
    """

    def __init__(self, data_root, agents, plan, providers=None):
        self._path = Path(data_root) / "core-presets.sqlite3"
        self.agents = agents
        self.plan = plan
        self.providers = providers

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(checked_database(self._path), timeout=5)) as db:
            db.row_factory = sqlite3.Row
            self._migrate(db)
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(_NEW_TABLE + """
                CREATE TABLE IF NOT EXISTS assignments(
                    task TEXT PRIMARY KEY, preset TEXT NOT NULL REFERENCES presets(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS core_delegations(
                    card TEXT NOT NULL REFERENCES presets(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    delegate TEXT NOT NULL REFERENCES presets(id) ON DELETE CASCADE,
                    PRIMARY KEY (card, role)
                );
            """)
            self._seal_schema(db)
            self._limits_schema(db)
            self._scope_names(db)
            if not db.execute("SELECT 1 FROM pragma_table_info('presets') WHERE name='effort'").fetchone():
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM pragma_table_info('presets') WHERE name='effort'").fetchone():
                    db.execute("ALTER TABLE presets ADD COLUMN effort TEXT")
                db.commit()
            self._harness_schema(db)
            with db:
                yield db

    @staticmethod
    def _seal_schema(db):
        def columns():
            return {row['name'] for row in db.execute('PRAGMA table_info(presets)')}

        if 'sealed_at' in columns():
            return
        with db:
            db.execute('BEGIN IMMEDIATE')
            existing = columns()
            if 'sealed_at' in existing:
                return
            if 'internet' not in existing:
                db.execute('ALTER TABLE presets ADD COLUMN internet INTEGER NOT NULL DEFAULT 1')
            db.execute('ALTER TABLE presets ADD COLUMN parent_id TEXT REFERENCES presets(id)')
            db.execute('ALTER TABLE presets ADD COLUMN archived INTEGER NOT NULL DEFAULT 0')
            db.execute('ALTER TABLE presets ADD COLUMN migrated INTEGER NOT NULL DEFAULT 0')
            db.execute('ALTER TABLE presets ADD COLUMN sealed_at TEXT')
            db.execute('UPDATE presets SET migrated=1, sealed_at=CURRENT_TIMESTAMP')

    @staticmethod
    def _limits_schema(db):
        """Add the per-card context-window and max-output-token columns in place.

        Both are optional: NULL means "use the runtime default", so a card saved
        before these limits existed keeps the built-in fallback until an operator
        sets an explicit value."""
        def columns():
            return {row['name'] for row in db.execute('PRAGMA table_info(presets)')}

        if {'context_window', 'max_tokens'} <= columns():
            return
        with db:
            db.execute('BEGIN IMMEDIATE')
            existing = columns()
            if 'context_window' not in existing:
                db.execute('ALTER TABLE presets ADD COLUMN context_window INTEGER')
            if 'max_tokens' not in existing:
                db.execute('ALTER TABLE presets ADD COLUMN max_tokens INTEGER')

    @staticmethod
    def _harness_schema(db):
        """Add the per-card harness column in place.

        A card's harness is the runtime that executes it, independent of the
        endpoint and model. NULL means the field is not yet first-class on this
        row: it reads through to the legacy ``cli`` (see ``_preset``), so every
        card saved before this column existed keeps resolving exactly as it did.
        """
        if db.execute("SELECT 1 FROM pragma_table_info('presets') WHERE name='harness'").fetchone():
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM pragma_table_info('presets') WHERE name='harness'").fetchone():
                db.execute("ALTER TABLE presets ADD COLUMN harness TEXT")

    @staticmethod
    def _scope_names(db):
        """Scope name uniqueness to active-card names only.

        An archived row keeps its historical name but no longer reserves it, so a
        new card may reuse an archived card's name while active cards still cannot
        duplicate each other. Stores created before this change carry a column-level
        UNIQUE on name_key; rebuilding the table drops it in favour of a partial
        unique index over non-archived rows. Ids, sealed columns and assignments
        survive untouched.
        """
        scoped = ("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (ACTIVE_NAME_INDEX,))
        if db.execute(*scoped).fetchone():
            return
        sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='presets'"
        ).fetchone()[0] or ""
        if "UNIQUE" in sql.upper():
            # Legacy column-level uniqueness: rebuild under a write lock. Foreign keys
            # go off so dropping the parent table cannot cascade-delete assignments.
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            if db.execute(*scoped).fetchone():
                db.commit()  # A concurrent opener finished the rebuild first.
            else:
                db.execute("""CREATE TABLE presets_new(
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL,
                    endpoint TEXT, model TEXT, cli TEXT, internet INTEGER NOT NULL DEFAULT 1,
                    context_window INTEGER, max_tokens INTEGER,
                    parent_id TEXT REFERENCES presets_new(id), archived INTEGER NOT NULL DEFAULT 0,
                    migrated INTEGER NOT NULL DEFAULT 0, sealed_at TEXT
                )""")
                db.execute("""INSERT INTO presets_new
                    SELECT id,name,name_key,endpoint,model,cli,internet,context_window,
                           max_tokens,parent_id,archived,migrated,sealed_at FROM presets""")
                db.execute("DROP TABLE presets")
                db.execute("ALTER TABLE presets_new RENAME TO presets")
                db.execute(f"CREATE UNIQUE INDEX {ACTIVE_NAME_INDEX}"
                           f" ON presets(name_key) WHERE archived=0")
                db.commit()
            db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {ACTIVE_NAME_INDEX}"
                   f" ON presets(name_key) WHERE archived=0")

    @staticmethod
    def _mapped(row):
        """Map one legacy preset row to (endpoint, model, cli)."""
        provider = row.get("provider")
        runtime = row.get("runtime")
        model = row.get("model")
        if provider == "openai-compatible":
            return runtime, model, "oh-my-pi"
        if provider == "configured":
            return None, None, runtime
        if provider == "chatgpt-plan":
            return None, model, "codex"
        return runtime, model, None

    def _migrate(self, db):
        """Rebuild a legacy presets table in place. Safe to run repeatedly.

        Serialized with a write lock so concurrent connections cannot both
        rebuild: the loser blocks, then re-reads the (now current) schema and
        returns without touching the already-migrated rows.
        """
        if "runtime" not in {row["name"] for row in db.execute("PRAGMA table_info(presets)")}:
            return
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        # Re-check under the write lock: a concurrent connection may have just finished.
        columns = {row["name"] for row in db.execute("PRAGMA table_info(presets)")}
        if "runtime" not in columns:
            db.commit()
            return
        db.execute("""CREATE TABLE presets_new(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL,
            endpoint TEXT, model TEXT, cli TEXT, effort TEXT
        )""")
        for row in db.execute("SELECT * FROM presets").fetchall():
            endpoint, model, cli = self._mapped(dict(row))
            db.execute(
                "INSERT INTO presets_new(id,name,name_key,endpoint,model,cli,effort) VALUES (?,?,?,?,?,?,?)",
                (row["id"], row["name"], row["name_key"], endpoint, model, cli, dict(row).get("effort")),
            )
        # Rebuild assignments against the new table so no stale FK survives the swap.
        db.execute("""CREATE TABLE assignments_new(
            task TEXT PRIMARY KEY, preset TEXT NOT NULL REFERENCES presets_new(id) ON DELETE CASCADE
        )""")
        db.execute("INSERT INTO assignments_new SELECT task, preset FROM assignments")
        db.execute("DROP TABLE assignments")
        db.execute("DROP TABLE presets")
        db.execute("ALTER TABLE presets_new RENAME TO presets")
        db.execute("ALTER TABLE assignments_new RENAME TO assignments")
        db.commit()

    def _vision(self, endpoint, model):
        """Whether the card's model reads images, or None when it is undecided.

        The composer warns on an explicit False: a card with a stored endpoint and
        model reports the provider store's decision — True, False, or None when the
        model's image support is not yet known, so an undecided model is tried rather
        than warned about. A CLI-only, ChatGPT-plan, or unnamed-endpoint card leaves
        it undecided too, for a route the store does not own.
        """
        if self.providers is None or not endpoint or not model:
            return None
        try:
            entry = self.providers.get(endpoint)
        except InputError:
            return None
        return vision_state(entry, model)

    def models_for_endpoint(self, provider_id):
        """Sorted unique models the active cards name for one OpenAI-compatible endpoint.

        A card's model is a conversation model, not necessarily one the provider declares
        as an agent runtime, so the provider Settings picker lists these alongside the
        declared models.
        """
        with self._db() as db:
            rows = db.execute("SELECT DISTINCT model FROM presets WHERE archived=0 AND endpoint=?",
                              (provider_id,))
            return sorted({row["model"] for row in rows if row["model"]})

    def _preset(self, row):
        if row is None:
            raise KeyError("Unknown core preset.")
        endpoint, model, cli = row["endpoint"], row["model"], row["cli"]
        # The runtime that executes the card. A row saved before the field was
        # first-class (harness NULL) reads through to its legacy CLI, so every
        # existing card keeps resolving to exactly the runtime it named.
        harness = (row["harness"] if "harness" in row.keys() else None) or cli
        vision = self._vision(endpoint, model)
        # Compatibility projection for the chat/IDE surfaces that still route by
        # a (runtimeId, provider) pair. Derived, never stored.
        if endpoint == DIRECT_PLAN and cli == "oh-my-pi" and model:
            endpoint, runtime_id, provider = None, "chatgpt-plan-omp", DIRECT_PLAN
        elif endpoint:
            runtime_id, provider = endpoint, "openai-compatible"
        elif cli == "codex" and model:
            runtime_id, provider = "chatgpt-plan", "chatgpt-plan"
        elif cli:
            runtime_id, provider = cli, "configured"
        else:
            runtime_id, provider = None, None
        return {
            "id": row["id"], "name": row["name"],
            "endpoint": endpoint, "model": model, "cli": cli, "harness": harness,
            "internet": bool(row["internet"]),
            "contextWindow": row["context_window"], "maxTokens": row["max_tokens"],
            "parentId": row["parent_id"], "archived": bool(row["archived"]),
            "sealedAt": row["sealed_at"],
            "sealOrigin": ("migration" if row["migrated"] else "seal") if row["sealed_at"] else None,
            "runtimeId": runtime_id, "provider": provider, "effort": row["effort"], "vision": vision,
        }

    @staticmethod
    def _key(value):
        if not isinstance(value, str) or not ID.fullmatch(value):
            raise InputError("Choose a saved core preset.")
        return value

    @staticmethod
    def _optional(value, label):
        if value is None:
            return None
        if not isinstance(value, str):
            raise InputError(f"Enter a valid {label}.")
        value = value.strip()
        return value or None

    @staticmethod
    def _limit(value, label):
        """Parse one optional numeric limit: blank clears it, a positive integer is kept.

        No upper bound is imposed: the operator knows their model, and an
        out-of-range value is the provider's to refuse, not this store's to clamp.
        """
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise InputError(f"Enter a positive whole number for the {label}, or leave it blank.")
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if not text.isdigit():
                raise InputError(f"Enter a positive whole number for the {label}, or leave it blank.")
            value = int(text)
        if value < 1:
            raise InputError(f"Enter a positive whole number for the {label}, or leave it blank.")
        return value

    def _known_endpoint(self, endpoint):
        if self.providers is None:
            return bool(endpoint)
        try:
            self.providers.get(endpoint)
            return True
        except InputError:
            return False

    def _known_cli(self, cli):
        if self.agents is None:
            return bool(cli)
        try:
            choices = self.agents.choices()
        except ValueError:
            return False
        return any(choice.get("id") == cli for choice in choices)

    def _validate(self, row, old=None):
        if not isinstance(row, dict) or row.keys() - FIELDS:
            raise InputError("A preset needs a name; endpoint, model and CLI are optional.")
        settings = {**(old or {}), **row}
        # The browser submits cli alone. A saved harness must not override a new selection.
        if "cli" in row and "harness" not in row:
            settings["harness"] = row["cli"]
        name = _preset_name(settings.get("name"))
        endpoint = self._optional(settings.get("endpoint"), "endpoint")
        model = self._optional(settings.get("model"), "model")
        cli = self._optional(settings.get("cli"), "CLI")
        harness = self._optional(settings.get("harness"), "harness")
        # ``harness`` is the first-class runtime field; ``cli`` is its legacy
        # spelling. A caller may name either: an explicit harness is canonical and
        # mirrors onto the CLI so every legacy reader keeps working, while an old
        # caller's CLI fills the harness, and a card that names neither leaves both
        # unset. The two never disagree once a card is saved.
        if harness is not None:
            cli = harness
        else:
            harness = cli
        if model is not None and MODEL.fullmatch(model) is None:
            raise InputError("Enter a valid model ID, for example deepseek/deepseek-v4.1-flash.")
        if old and old.get("runtimeId") == "chatgpt-plan-omp" and "endpoint" not in row and cli == "oh-my-pi":
            endpoint = DIRECT_PLAN
        if endpoint == DIRECT_PLAN:
            if cli != "oh-my-pi" or not model:
                raise InputError("Choose a subscription model and Oh My Pi.")
        elif endpoint is not None and not self._known_endpoint(endpoint):
            raise InputError("Choose a saved OpenAI-compatible endpoint.")
        if harness is not None and not self._known_cli(harness):
            raise InputError("Choose an available CLI runtime.")
        internet = settings.get("internet")
        if internet is None:
            internet = True
        if not isinstance(internet, bool):
            raise InputError("Internet access must be on or off.")
        effort = settings.get("effort")
        if effort is not None:
            # The operator's choice is stored for every route that names a model.
            # Only its shape is checked here: whether the runtime, the CLI or the
            # provider honours the level is not decided at configuration time, and
            # a route this host cannot verify is not a reason to refuse it.
            from reasoning_effort import level
            if not model:
                raise InputError("Choose a model before pinning a reasoning effort.")
            try:
                effort = level(effort)
            except ValueError as error:
                raise InputError(str(error)) from error
        context_window = self._limit(settings.get("contextWindow"), "context window")
        max_tokens = self._limit(settings.get("maxTokens"), "maximum output tokens")
        return (name, name_key(name), endpoint, model, cli, harness, internet,
                context_window, max_tokens, effort)

    def list(self):
        with self._db() as db:
            rows = db.execute("SELECT * FROM presets WHERE archived=0 ORDER BY name_key, id")
            return [self._preset(row) for row in rows]

    def get(self, preset_id):
        preset = self.lookup(preset_id)
        if preset['archived']:
            raise InputError('This core is archived. Select an active card.')
        return preset

    def lookup(self, preset_id):
        with self._db() as db:
            return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (self._key(preset_id),)).fetchone())

    def create(self, row):
        parent = None
        if isinstance(row, dict) and 'parentId' in row:
            row = row.copy()
            parent = self.lookup(row.pop('parentId'))
        settings = self._validate(row, parent)
        preset_id = uuid4().hex
        try:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT COUNT(*) FROM presets WHERE archived=0").fetchone()[0] >= MAX_PRESETS:
                    raise InputError("Control Room already has the maximum number of core presets.")
                # A new card is editable: sealed_at stays NULL until the operator
                # seals it (see seal()). A clone of a sealed card is likewise a new
                # editable card, so the original's history stays attributable.
                db.execute("""INSERT INTO presets
                    (id,name,name_key,endpoint,model,cli,harness,internet,context_window,max_tokens,
                     effort,parent_id)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (preset_id, *settings, parent and parent['id']))
                return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())
        except sqlite3.IntegrityError:
            raise InputError("A core preset with that name already exists.") from None

    def archive(self, preset_id):
        preset_id = self._key(preset_id)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE presets SET archived=1 WHERE id=?", (preset_id,))
            db.execute("DELETE FROM assignments WHERE preset=?", (preset_id,))
            return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())

    def rename(self, preset_id, name):
        """Rename a card in place. Only the name changes; the connection is untouched."""
        preset_id = self._key(preset_id)
        clean = _preset_name(name)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM presets WHERE id=?", (preset_id,)).fetchone() is None:
                raise KeyError("Unknown core preset.")
            try:
                db.execute("UPDATE presets SET name=?, name_key=? WHERE id=?",
                           (clean, name_key(clean), preset_id))
            except sqlite3.IntegrityError:
                raise InputError("A core preset with that name already exists.") from None
            return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())

    def configure(self, preset_id, row):
        """Set a card's fields in place.

        An editable (unsealed) card accepts any card field, validated exactly as
        ``create`` validates it, so its connection can still change. A sealed card
        is frozen except for its name: a body naming any other field — connection or
        limit — is refused with the message the API has always given. Only the
        fields present in ``row`` change, so an omitted limit keeps its stored value
        and an explicit ``None`` clears it back to the runtime default.
        """
        preset_id = self._key(preset_id)
        if not isinstance(row, dict) or not row or row.keys() - FIELDS:
            raise InputError("A preset needs a name; endpoint, model and CLI are optional.")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone()
            if current is None:
                raise KeyError("Unknown core preset.")
            if current["sealed_at"]:
                if row.keys() - MUTABLE_FIELDS:
                    raise InputError("Saved cores are sealed. Clone this card to change its settings.")
                name = _preset_name(row["name"]) if "name" in row else current["name"]
                sql = "UPDATE presets SET name=?, name_key=? WHERE id=?"
                values = (name, name_key(name), preset_id)
            else:
                (name, key, endpoint, model, cli, harness, internet, context_window, max_tokens,
                 effort) = self._validate(row, self._preset(current))
                sql = ("UPDATE presets SET name=?, name_key=?, endpoint=?, model=?, cli=?, harness=?,"
                       " internet=?, context_window=?, max_tokens=?, effort=? WHERE id=?")
                values = (name, key, endpoint, model, cli, harness, internet, context_window,
                          max_tokens, effort, preset_id)
            try:
                db.execute(sql, values)
            except sqlite3.IntegrityError:
                raise InputError("A core preset with that name already exists.") from None
            return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())

    def seal(self, preset_id):
        """Seal a card, freezing its connection.

        Idempotent: sealing an already-sealed card keeps its original seal time, so
        a retried request (a second click, another tab) is safe. Sealing is
        reversible — ``unseal`` clears the seal time; clone the card instead for an
        independent editable copy that keeps its own history.
        """
        preset_id = self._key(preset_id)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM presets WHERE id=?", (preset_id,)).fetchone() is None:
                raise KeyError("Unknown core preset.")
            db.execute("UPDATE presets SET sealed_at=COALESCE(sealed_at, CURRENT_TIMESTAMP) WHERE id=?",
                       (preset_id,))
            return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())

    def unseal(self, preset_id):
        """Reopen a sealed card so its settings are editable again.

        Idempotent: an unsealed card is returned unchanged. Clearing ``sealed_at``
        only changes the card's future — provenance already captured keeps the seal
        state it recorded, so an earlier run is never re-described as unsealed, and
        a later re-seal takes a fresh seal time.
        """
        preset_id = self._key(preset_id)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM presets WHERE id=?", (preset_id,)).fetchone() is None:
                raise KeyError("Unknown core preset.")
            db.execute("UPDATE presets SET sealed_at=NULL WHERE id=?", (preset_id,))
            return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())

    @staticmethod
    def _assignments(db):
        return dict.fromkeys(TASKS) | dict(db.execute("SELECT task,preset FROM assignments"))

    def assignments(self):
        with self._db() as db:
            return self._assignments(db)

    def assign(self, task, preset_id):
        if task not in TASKS:
            raise InputError("Choose a supported Control Room task.")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if preset_id is None:
                db.execute("DELETE FROM assignments WHERE task=?", (task,))
            else:
                preset = self._preset(db.execute(
                    "SELECT * FROM presets WHERE id=? AND archived=0", (self._key(preset_id),),
                ).fetchone())
                if task == "coding" and preset["cli"] is None:
                    raise InputError("The coding assignment requires a card with a CLI runtime.")
                db.execute(
                    "INSERT INTO assignments VALUES (?,?) ON CONFLICT(task) DO UPDATE SET preset=excluded.preset",
                    (task, preset_id),
                )
            return self._assignments(db)

    # ---- OMP delegation bindings ------------------------------------------------

    @staticmethod
    def _delegation_role(value):
        if not isinstance(value, str):
            raise InputError("Choose an Oh My Pi role to delegate.")
        role = DELEGATION_ALIASES.get(value.strip().lower(), value.strip().lower())
        if role not in DELEGATION_ROLES:
            raise InputError("Choose an Oh My Pi role to delegate: " + ", ".join(DELEGATION_ROLES) + ".")
        return role

    def delegations(self, preset_id):
        """The card's delegation binding rows: [{role, delegate: card projection}]."""
        card = self._key(preset_id)
        with self._db() as db:
            card_row = db.execute("SELECT 1 FROM presets WHERE id=?", (card,)).fetchone()
            if card_row is None:
                raise KeyError("Unknown core preset.")
            rows = db.execute(
                "SELECT p.*, d.role AS delegation_role FROM core_delegations d JOIN presets p ON p.id=d.delegate "
                "WHERE d.card=? ORDER BY d.role", (card,)).fetchall()
        return [{"role": row["delegation_role"], "delegate": self._preset(row)} for row in rows]

    def set_delegations(self, preset_id, bindings):
        """Replace a card's delegation bindings: {role: card id | null}."""
        card = self._key(preset_id)
        if not isinstance(bindings, dict):
            raise InputError("Provide delegation bindings by role.")
        cleaned = {}
        for raw_role, delegate in bindings.items():
            role = self._delegation_role(raw_role)
            if delegate is None:
                cleaned[role] = None
                continue
            delegate_id = self._key(delegate)
            if delegate_id == card:
                raise InputError("A card cannot delegate to itself.")
            target = self.lookup(delegate_id)
            if target.get("archived"):
                raise InputError("Choose an active card to delegate to.")
            if not target.get("endpoint") or not target.get("model"):
                raise InputError("Delegated cards need a saved endpoint and model.")
            if self.providers is not None and not self._known_endpoint(target["endpoint"]):
                raise InputError("Choose a saved OpenAI-compatible endpoint.")
            cleaned[role] = delegate_id
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT archived FROM presets WHERE id=?", (card,)).fetchone()
            if row is None or row["archived"]:
                raise InputError("Choose an active core preset.")
            # Bindings are their own rows, not card fields, so a sealed card may
            # still point a role at any active delegate that carries an endpoint
            # and model. The delegate's seal state travels with the binding (see
            # delegation_bindings), keeping a run attributable either way.
            for role, delegate in cleaned.items():
                if delegate is None:
                    db.execute("DELETE FROM core_delegations WHERE card=? AND role=?", (card, role))
                else:
                    db.execute(
                        "INSERT INTO core_delegations(card,role,delegate) VALUES (?,?,?) "
                        "ON CONFLICT(card,role) DO UPDATE SET delegate=excluded.delegate",
                        (card, role, delegate),
                    )
        return self.delegations(card)

    def delegation_bindings(self, preset_id):
        """role -> {endpoint, model, contextWindow, maxTokens, effort, delegateId,
        delegateName, sealedAt, sealOrigin} for ACTIVE delegates only.

        OMP profile generation consumes this; an archived delegate card is skipped
        so the role falls back to the card's own model. The delegate's seal state
        travels with the binding so a delegated execution can be attributed to the
        card and its sealing recorded at execution time."""
        try:
            rows = self.delegations(preset_id)
        except (KeyError, InputError):
            return {}
        if self.lookup(preset_id).get("archived"):
            return {}
        out = {}
        for row in rows:
            delegate = row["delegate"]
            if delegate.get("archived") or not delegate.get("endpoint") or not delegate.get("model"):
                continue
            out[row["role"]] = {"endpoint": delegate["endpoint"], "model": delegate["model"],
                                "contextWindow": delegate["contextWindow"],
                                "maxTokens": delegate["maxTokens"],
                                "effort": delegate.get("effort"),
                                "delegateId": delegate["id"], "delegateName": delegate["name"],
                                "sealedAt": delegate.get("sealedAt"),
                                "sealOrigin": delegate.get("sealOrigin")}
        return out
