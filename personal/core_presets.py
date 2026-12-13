"""Local named execution presets and interactive task defaults.

A core card (preset) is now the clean three-axis model: an optional
OpenAI-compatible ``endpoint``, an optional ``model`` and an optional ``cli``
(an IDE/agent runtime id). Only ``name`` is required; every other axis may be
left blank and filled in later.
"""

from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from memories import InputError, checked_database, clean_name, clean_text, name_key

DIRECT_PLAN = "chatgpt-plan"
TASKS = ("conversation", "coding")
FIELDS = {"name", "endpoint", "model", "cli", "internet"}
ID = re.compile(r"[a-f0-9]{32}")
MODEL = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
MAX_PRESETS = 128

# The columns the pre-three-axis schema used. Their presence means the table
# still needs the versioned migration below.
_LEGACY_COLUMNS = {"runtime", "provider", "model", "effort"}

_NEW_TABLE = """
    CREATE TABLE IF NOT EXISTS presets(
        id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
        endpoint TEXT, model TEXT, cli TEXT, internet INTEGER NOT NULL DEFAULT 1
    );
"""


def identity_anchor(identity):
    if identity is None:
        return None
    if (
        not isinstance(identity, dict) or not isinstance(identity.get("id"), str)
        or not ID.fullmatch(identity["id"]) or not isinstance(identity.get("name"), str)
    ):
        raise InputError("Choose a valid mind identity.")
    name = clean_name(identity["name"])
    return (
        f"You are {name}.\n\n"
        "Your experiences accumulate across sessions and remain available to you even when your "
        "current context is cleared. You can recall your previous experiences, discoveries, "
        "decisions and conversations whenever you find them useful.\n\n"
        "Your memories are part of your history, but they are not necessarily correct or current. "
        "You can reconsider them in light of new evidence."
    )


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
            """)
            self._ensure_internet_column(db)
            with db:
                yield db

    @staticmethod
    def _ensure_internet_column(db):
        """Add the ``internet`` column to a table created before it existed.

        Idempotent: a fresh table already carries the column, and a concurrent
        connection that wins the ALTER causes a harmless ``OperationalError`` on
        the loser, which we swallow. Existing rows default to 1 (internet on).
        """
        if "internet" in {row[0] for row in db.execute("PRAGMA table_info(presets)")}:
            return
        try:
            db.execute("ALTER TABLE presets ADD COLUMN internet INTEGER NOT NULL DEFAULT 1")
            db.commit()
        except sqlite3.OperationalError:  # another connection added it first
            pass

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
            id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
            endpoint TEXT, model TEXT, cli TEXT
        )""")
        for row in db.execute("SELECT * FROM presets").fetchall():
            endpoint, model, cli = self._mapped(dict(row))
            db.execute(
                "INSERT INTO presets_new(id,name,name_key,endpoint,model,cli) VALUES (?,?,?,?,?,?)",
                (row["id"], row["name"], row["name_key"], endpoint, model, cli),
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

    @staticmethod
    def _preset(row):
        if row is None:
            raise KeyError("Unknown core preset.")
        endpoint, model, cli = row["endpoint"], row["model"], row["cli"]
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
            "endpoint": endpoint, "model": model, "cli": cli,
            "internet": bool(row["internet"]),
            "runtimeId": runtime_id, "provider": provider, "effort": None,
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
        name = clean_text(settings.get("name"), label="Preset name", max_bytes=120)
        if any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise InputError("The preset name cannot contain control characters.")
        endpoint = self._optional(settings.get("endpoint"), "endpoint")
        model = self._optional(settings.get("model"), "model")
        cli = self._optional(settings.get("cli"), "CLI")
        if model is not None and MODEL.fullmatch(model) is None:
            raise InputError("Enter a valid model ID, for example deepseek/deepseek-v4.1-flash.")
        if old and old.get("runtimeId") == "chatgpt-plan-omp" and "endpoint" not in row and cli == "oh-my-pi":
            endpoint = DIRECT_PLAN
        if endpoint == DIRECT_PLAN:
            if cli != "oh-my-pi" or not model:
                raise InputError("Choose a subscription model and Oh My Pi.")
        elif endpoint is not None and not self._known_endpoint(endpoint):
            raise InputError("Choose a saved OpenAI-compatible endpoint.")
        if cli is not None and not self._known_cli(cli):
            raise InputError("Choose an available CLI runtime.")
        internet = settings.get("internet")
        if internet is None:
            internet = True
        if not isinstance(internet, bool):
            raise InputError("Internet access must be on or off.")
        return name, name_key(name), endpoint, model, cli, internet

    def list(self):
        with self._db() as db:
            rows = db.execute("SELECT * FROM presets ORDER BY name_key, id")
            return [self._preset(row) for row in rows]

    def get(self, preset_id):
        with self._db() as db:
            return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (self._key(preset_id),)).fetchone())

    def create(self, row):
        settings = self._validate(row)
        preset_id = uuid4().hex
        try:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT COUNT(*) FROM presets").fetchone()[0] >= MAX_PRESETS:
                    raise InputError("Control Room already has the maximum number of core presets.")
                db.execute("INSERT INTO presets VALUES (?,?,?,?,?,?,?)", (preset_id, *settings))
                return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())
        except sqlite3.IntegrityError:
            raise InputError("A core preset with that name already exists.") from None

    def update(self, preset_id, row):
        preset_id = self._key(preset_id)
        prior = self.get(preset_id)
        settings = self._validate(row, prior)
        try:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                current = self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())
                if prior != current:
                    raise InputError("The preset changed. Reload it before editing.")
                if settings[4] is None and db.execute(
                    "SELECT 1 FROM assignments WHERE task='coding' AND preset=?", (preset_id,),
                ).fetchone():
                    raise InputError("The coding assignment requires a card with a CLI runtime.")
                db.execute(
                    "UPDATE presets SET name=?,name_key=?,endpoint=?,model=?,cli=?,internet=? WHERE id=?",
                    (*settings, preset_id),
                )
                return self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())
        except sqlite3.IntegrityError:
            raise InputError("A core preset with that name already exists.") from None

    def delete(self, preset_id):
        preset_id = self._key(preset_id)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            preset = self._preset(db.execute("SELECT * FROM presets WHERE id=?", (preset_id,)).fetchone())
            db.execute("DELETE FROM presets WHERE id=?", (preset_id,))
            return preset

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
                    "SELECT * FROM presets WHERE id=?", (self._key(preset_id),),
                ).fetchone())
                if task == "coding" and preset["cli"] is None:
                    raise InputError("The coding assignment requires a card with a CLI runtime.")
                db.execute(
                    "INSERT INTO assignments VALUES (?,?) ON CONFLICT(task) DO UPDATE SET preset=excluded.preset",
                    (task, preset_id),
                )
            return self._assignments(db)
