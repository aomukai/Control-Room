"""Isolated endpoint profiles for the two additional ACP harnesses."""
import json
import shutil
from pathlib import Path
from runtime_discovery import discovered


def pi_profile(adapter, card, entry, key, directory):
    binary = Path(adapter["command"])
    if not binary.is_absolute():
        binary = Path(shutil.which(str(binary)) or str(binary))
    node = binary.with_name("node")
    pi = binary.with_name("pi")
    if not all(p.is_file() for p in (node, pi, binary)):
        raise ValueError("Install pi and pi-acp alongside Node.")
    adapter_root = binary.resolve().parents[1]
    pi_root = pi.resolve().parents[2]
    if adapter_root.name != "pi-acp" or pi_root.name != "pi-coding-agent":
        raise ValueError("Expected npm installations of pi-acp and pi-coding-agent.")
    model = {"id": card["model"], "name": card["model"]}
    for field in ("contextWindow", "maxTokens"):
        if card.get(field):
            model[field] = card[field]
    if card.get("vision"):
        model["input"] = ["text", "image"]
    provider = {"api": "openai-completions", "baseUrl": entry["baseUrl"],
                "apiKey": "CONTROL_ROOM_PI_KEY", "models": [model]}
    settings = {}
    for file, data in {
        "models.json": {"providers": {entry["id"]: provider}},
        "settings.json": {"defaultProvider": entry["id"], "defaultModel": card["model"],
                          "compaction": {"enabled": False}, "quietStartup": True},
    }.items():
        path = directory / file
        path.write_text(json.dumps(data))
        settings["/profile/.pi/agent/" + file] = str(path)
    env = {"CONTROL_ROOM_PI_KEY": key or "local", "PI_OFFLINE": "1",
           "PI_ACP_PI_COMMAND": str(pi.resolve()), "PATH": str(node.parent) + ":/usr/bin:/bin"}
    mounts = [(node, str(node)), (adapter_root, str(adapter_root)),
              (pi_root, str(pi_root))]
    return str(node), [str(binary.resolve())], settings, env, mounts


def profile(registry, card, directory):
    entry, key = registry.omp_catalog.providers.agent_snapshot(card["endpoint"])
    harness = card.get("harness") or card["cli"]
    if harness == "vanilla-pi":
        adapter = registry.custom.rows.get(harness)
        if not adapter or Path(adapter["command"]).name != "pi-acp":
            raise ValueError("Register vanilla-pi with the installed pi-acp executable.")
        launch = pi_profile(adapter, card, entry, key, directory)
    else:
        from opencode_profile import profile as opencode_profile
        adapter = next((row for name, _, row in discovered() if name == "opencode"), None)
        if not adapter:
            raise ValueError("Install OpenCode.")
        settings, env = opencode_profile(card, entry, key, directory)
        launch = adapter["command"], adapter["args"], settings, env, []
    command, args, settings, env, mounts = launch
    selector = entry["id"] + "/" + card["model"]
    row = dict(name=card["name"], command=command, args=args, settings=settings,
               modelBinding=[selector, entry["baseUrl"]])
    return row, dict(family=harness, model=card["model"], endpoint=entry["baseUrl"],
                     cardId=card["id"], modelProvider=entry["name"], env=env,
                     contextWindow=card.get("contextWindow"), mounts=mounts)
