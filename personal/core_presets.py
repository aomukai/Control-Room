"""Local named execution presets and interactive task defaults."""

from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from memories import InputError, checked_database, clean_name, clean_text, name_key

DIRECT_PLAN = "chatgpt-plan"
TASKS = ("conversation", "coding")
FIELDS = {"name", "runtimeId", "provider", "model", "effort"}
ID = re.compile(r"[a-f0-9]{32}")
MAX_PRESETS = 128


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
    """One small registry per Control Room host, with no endpoint or secrets."""

    def __init__(self, data_root, agents, plan):
        self._path = Path(data_root) / "core-presets.sqlite3"
        self.agents = agents
        self.plan = plan

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(checked_database(self._path), timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS presets(
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
                    runtime TEXT NOT NULL, provider TEXT NOT NULL, model TEXT, effort TEXT
                );
                CREATE TABLE IF NOT EXISTS assignments(
                    task TEXT PRIMARY KEY, preset TEXT NOT NULL REFERENCES presets(id) ON DELETE CASCADE
                );
            """)
            with db:
                yield db

    @staticmethod
    def _preset(row):
        if row is None:
            raise KeyError("Unknown core preset.")
        return {
            "id": row["id"], "name": row["name"], "runtimeId": row["runtime"],
            "provider": row["provider"], "model": row["model"], "effort": row["effort"],
        }

    @staticmethod
    def _key(value):
        if not isinstance(value, str) or not ID.fullmatch(value):
            raise InputError("Choose a saved core preset.")
        return value

    def _validate(self, row, old=None):
        if not isinstance(row, dict) or row.keys() - FIELDS:
            raise InputError("A preset needs a name and supported runtime settings.")
        settings = {**(old or {}), **row}
        name = clean_text(settings.get("name"), label="Preset name", max_bytes=120)
        if any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise InputError("The preset name cannot contain control characters.")
        runtime = settings.get("runtimeId")
        provider = settings.get("provider")
        if old and (provider, runtime) != (old["provider"], old["runtimeId"]):
            for field in ("model", "effort"):
                if field not in row:
                    settings[field] = None
        model = settings.get("model")
        effort = settings.get("effort")
        if not isinstance(runtime, str) or provider not in ("configured", "chatgpt-plan", "openai-compatible"):
            raise InputError("Choose a runtime and supported provider.")
        if old and all(settings.get(field) == old[field] for field in FIELDS - {"name"}):
            return name, name_key(name), runtime, provider, model, effort
        if provider == "openai-compatible":
            if not isinstance(model, str) or not model.strip() or effort is not None:
                raise InputError("Choose a model for the OpenAI-compatible core.")
            if re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", runtime) is None:
                raise InputError("Choose a configured OpenAI-compatible provider.")
            return name, name_key(name), runtime, provider, model, effort
        choices = {choice["id"]: choice for choice in self.agents.choices()}
        choice = choices.get(runtime)
        if runtime != DIRECT_PLAN and (choice is None or not choice["available"]):
            raise InputError("Choose an installed runtime.")
        if runtime == DIRECT_PLAN and provider != "chatgpt-plan":
            raise InputError("ChatGPT plan chat requires the ChatGPT plan provider.")
        if provider == "configured":
            if model is not None or effort is not None:
                raise InputError("Configured CLI presets use that runtime's own model settings.")
        else:
            if runtime != DIRECT_PLAN and not choice.get("planSupported", runtime == "codex"):
                raise InputError("This runtime cannot use the ChatGPT plan provider.")
            if not isinstance(model, str):
                raise InputError("Choose a ChatGPT plan model.")
            selected = next((option for option in self.plan.models() if option["id"] == model), None)
            if selected is None:
                raise InputError("Choose a model from your ChatGPT plan catalog.")
            if effort is not None and (
                runtime == DIRECT_PLAN or not choice.get("supportsReasoningEffort", runtime == "codex")
                or not isinstance(effort, str) or effort not in selected.get("reasoningEfforts", ())
            ):
                raise InputError("Choose a reasoning effort advertised by the selected Codex model.")
        return name, name_key(name), runtime, provider, model, effort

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
                if settings[2] == DIRECT_PLAN and db.execute(
                    "SELECT 1 FROM assignments WHERE task='coding' AND preset=?", (preset_id,),
                ).fetchone():
                    raise InputError("The coding assignment requires a native runtime.")
                db.execute(
                    "UPDATE presets SET name=?,name_key=?,runtime=?,provider=?,model=?,effort=? WHERE id=?",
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
                if task == "coding" and preset["runtimeId"] == DIRECT_PLAN:
                    raise InputError("The coding assignment requires a native runtime.")
                db.execute(
                    "INSERT INTO assignments VALUES (?,?) ON CONFLICT(task) DO UPDATE SET preset=excluded.preset",
                    (task, preset_id),
                )
            return self._assignments(db)
