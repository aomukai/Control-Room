"""Provider templates.

Shipped templates are simple data in ``provider-templates.json`` beside this
module. Anyone can add an OpenAI-compatible endpoint by editing that file.
Users can also save private local templates in their data root; neither kind
stores API keys (credentials stay on saved connections in
``openai-compatible.json``).
"""

import json
import os
from pathlib import Path
import re
import secrets
import stat
from tempfile import mkstemp
from threading import RLock

from memories import InputError
from openai_provider import OpenAICompatible

BUILTIN_PATH = Path(__file__).resolve().with_name("provider-templates.json")
MAX_FILE = 64_000
MAX_FILE_ENV = "CONTROL_ROOM_PROVIDER_TEMPLATE_FILE_MAX"
MAX_TEMPLATES = 64
MAX_TEMPLATES_ENV = "CONTROL_ROOM_PROVIDER_TEMPLATES_MAX"
ID = re.compile(r"[a-f0-9]{32}")


def _cap(env, default):
    """A positive integer cap from ``env``, else ``default``. Malformed values fall back."""
    try:
        value = int(os.environ.get(env, ""))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def max_file():
    """The saved-template file byte cap: ``CONTROL_ROOM_PROVIDER_TEMPLATE_FILE_MAX``."""
    return _cap(MAX_FILE_ENV, MAX_FILE)


def max_templates():
    """The template-count cap: ``CONTROL_ROOM_PROVIDER_TEMPLATES_MAX`` or the default."""
    return _cap(MAX_TEMPLATES_ENV, MAX_TEMPLATES)


class ProviderTemplates:
    """Built-in plus locally saved provider endpoint templates."""

    def __init__(self, data_root, builtin_path=None):
        self.path = Path(data_root) / "provider-templates.local.json"
        self.builtin_path = Path(builtin_path) if builtin_path is not None else BUILTIN_PATH
        self._lock = RLock()
        self._builtin = self._load_builtin()
        self._data = self._load()

    def _load_builtin(self):
        try:
            document = json.loads(self.builtin_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
            raise InputError("Could not read the shipped provider template file.") from None
        if not isinstance(document, dict) or document.get("version") != 1:
            raise InputError("Unsupported shipped provider template file.")
        rows = document.get("templates")
        if not isinstance(rows, list) or len(rows) > max_templates():
            raise InputError("Unsupported shipped provider template file.")
        templates = []
        for row in rows:
            if not isinstance(row, dict) or row.keys() - {"name", "baseUrl", "note"}:
                raise InputError("Unsupported shipped provider template file.")
            if "name" not in row or "baseUrl" not in row:
                raise InputError("Unsupported shipped provider template file.")
            name = OpenAICompatible.check_name(row["name"])
            base_url = OpenAICompatible.check_url(row["baseUrl"])
            entry = {"name": name, "base_url": base_url}
            if "note" in row:
                if not isinstance(row["note"], str) or len(row["note"]) > 500:
                    raise InputError("Unsupported shipped provider template file.")
                entry["note"] = row["note"].strip()
            templates.append(entry)
        return templates

    def _load(self):
        try:
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(self.path, flags), "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("The template file is not private.")
                raw = file.read(max_file() + 1)
                if len(raw) > max_file():
                    raise ValueError("The template file is too large.")
                document = json.loads(raw)
                if not self._valid_document(document):
                    raise ValueError("Unsupported template file.")
                return document
        except FileNotFoundError:
            return {"version": 1, "templates": {}}
        except (OSError, ValueError, RecursionError):
            raise InputError("Could not read the provider template file.") from None

    @staticmethod
    def _valid_document(document):
        if not isinstance(document, dict) or document.get("version") != 1:
            return False
        templates = document.get("templates")
        if not isinstance(templates, dict) or len(templates) > max_templates():
            return False
        for template_id, entry in templates.items():
            if not isinstance(template_id, str) or ID.fullmatch(template_id) is None:
                return False
            if not isinstance(entry, dict) or set(entry) != {"name", "base_url"}:
                return False
            if not all(isinstance(entry.get(field), str) for field in ("name", "base_url")):
                return False
        return True

    def _save(self, data):
        file_path = None
        with self._lock:
            try:
                fd, file_path = mkstemp(prefix=".provider-templates-", dir=self.path.parent)
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    json.dump(data, file, ensure_ascii=True, separators=(",", ":"))
                    file.flush()
                    os.fsync(file.fileno())
                os.chmod(file_path, 0o600)
                os.replace(file_path, self.path)
            except (OSError, ValueError):
                raise InputError("Could not save the provider template file.") from None
            finally:
                if file_path is not None:
                    Path(file_path).unlink(missing_ok=True)
            self._data = data

    @staticmethod
    def _public(template_id, entry, builtin=False):
        result = {"id": template_id, "name": entry["name"], "baseUrl": entry["base_url"],
                  "builtin": builtin}
        if entry.get("note"):
            result["note"] = entry["note"]
        return result

    def list(self):
        output = [self._public(f"builtin:{index}", entry, builtin=True)
                  for index, entry in enumerate(self._builtin)]
        with self._lock:
            templates = self._data["templates"]
            output.extend(self._public(template_id, entry) for template_id, entry in sorted(
                templates.items(), key=lambda item: (item[1]["name"].casefold(), item[0])))
        return output

    def status(self):
        return {"templates": self.list()}

    def create(self, body):
        if not isinstance(body, dict) or body.keys() - {"name", "baseUrl"}:
            raise InputError("Provide a template name and base URL.")
        if "name" not in body or "baseUrl" not in body:
            raise InputError("Provide a template name and base URL.")
        name = OpenAICompatible.check_name(body["name"])
        base_url = OpenAICompatible.check_url(body["baseUrl"])
        with self._lock:
            templates = dict(self._data["templates"])
            if len(templates) >= max_templates():
                raise InputError(f"Control Room already has the maximum of {max_templates()} provider templates.")
            if any(entry["name"].casefold() == name.casefold()
                   for entry in [*self._builtin, *templates.values()]):
                raise InputError("A provider template with that name already exists.")
            template_id = secrets.token_hex(16)
            while template_id in templates:
                template_id = secrets.token_hex(16)
            templates[template_id] = {"name": name, "base_url": base_url}
            self._save({"version": 1, "templates": templates})
        return self._public(template_id, templates[template_id])

    def remove(self, template_id):
        if not isinstance(template_id, str) or ID.fullmatch(template_id) is None:
            raise InputError("Choose a saved provider template.")
        with self._lock:
            templates = dict(self._data["templates"])
            if template_id not in templates:
                raise InputError("Choose a saved provider template.")
            del templates[template_id]
            self._save({"version": 1, "templates": templates})
        return self.status()
