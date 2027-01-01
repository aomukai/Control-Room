"""The isolated OpenCode profile one card's endpoint is launched with.

OpenCode reads the provider declaration from ``$HOME/.config/opencode/opencode.json``
(verified against 1.19.6: it resolves ``{env:NAME}`` references inside that file and
sends the resolved value as the bearer). The endpoint's key therefore travels in the
sandbox environment, never in the file the profile digest hashes.
"""
import json
from pathlib import Path

#: Where OpenCode looks for its config once ``HOME`` is the sandbox profile.
TARGET = "/profile/.config/opencode/opencode.json"
#: The AI SDK package a saved OpenAI-compatible endpoint is spoken through.
NPM = "@ai-sdk/openai-compatible"
#: The environment variable the profile's bearer reference resolves against.
KEY_VARIABLE = "CONTROL_ROOM_OPENCODE_KEY"


def provider_config(card, entry, key):
    """The single provider declaration a card's endpoint needs."""
    model = {"name": card["model"]}
    limit = {name: card[field] for name, field in
             (("context", "contextWindow"), ("output", "maxTokens")) if card.get(field)}
    if limit:
        limit.setdefault("context", 131072)
        limit.setdefault("output", min(8192, limit["context"]))
        model["limit"] = limit
    if card.get("vision"):
        model["attachment"] = True
        model["modalities"] = {"input": ["text", "image"], "output": ["text"]}
    options = {"baseURL": entry["baseUrl"]}
    if key:
        options["apiKey"] = "{env:%s}" % KEY_VARIABLE
    return {"model": entry["id"] + "/" + card["model"], "provider": {entry["id"]: {
        "npm": NPM,
        "name": entry.get("name") or entry["id"],
        "options": options,
        "models": {card["model"]: model},
    }}}


def profile(card, entry, key, directory):
    """Write the profile into ``directory``; return its settings and environment.

    ``settings`` maps the sandbox destination to the file the launcher stages
    there, ``env`` carries the bearer reference and keeps the profile offline and
    self-contained (an ephemeral profile must neither self-update nor fetch the
    model catalogue).
    """
    config = json.dumps(provider_config(card, entry, key))
    path = Path(directory) / "opencode.json"
    path.write_text(config, encoding="utf-8")
    env = {"OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1"}
    if key:
        env[KEY_VARIABLE] = key
    return {TARGET: str(path)}, env
