"""Host-owned local helper selection and recovery across parent turns."""
import re

from assistant_provider import loopback_base_url


def cards(agents):
    endpoints = set()
    for provider in agents.providers.agent_providers():
        try:
            loopback_base_url(provider["baseUrl"])
        except ValueError:
            continue
        endpoints.add(provider["id"])
    return {card["id"]: card for card in agents.conversations.presets.list()
            if not card.get("archived") and card.get("endpoint") in endpoints and card.get("model")}


def records(agents, parent):
    # Commission metadata is committed with the first child turn. A model
    # rollover leaves both the parent's conversation and the child's intact.
    with agents.conversations.db(parent.mycelium) as db:
        return db.execute("""SELECT t.chat, t.question, t.created,
            json_extract(p.snapshot,'$.helperId') AS helper,
            json_extract(p.snapshot,'$.presetId') AS card
            FROM turns t JOIN turn_provenance p ON p.turn=t.id
            WHERE json_extract(p.snapshot, '$.parentConversationId')=?
            AND json_extract(p.snapshot,'$.helperWorkspace')=?
            AND json_extract(p.snapshot,'$.helperId') IS NOT NULL ORDER BY t.rowid""",
            (parent.conversation, parent.workspace)).fetchall()


def status(agents, parent, row, answer=False):
    turns = agents.conversations.read(parent.mycelium, row["chat"])["turns"]
    latest = turns[-1]
    state = latest["state"] if latest["terminal"] else "running"
    if latest["pendingDecision"]:
        state = "waiting"
    item = dict(id=row["helper"], kind="subagent", card=row["card"], started=row["created"],
                conversation=row["chat"], state=state, description=row["question"][:160])
    from card_worker import folder
    base = folder(agents.root, parent.mycelium, row["chat"])
    if (base / latest["id"] / "binding").exists():
        item.update(checkout=str(base / "checkout"), result="result " + row["helper"], durable=True,
                    turn=latest["id"], log=str(base / latest["id"] / "state"))
    if answer:
        item.update(answer=latest["answer"] if latest["terminal"] else None,
                    decision=latest["pendingDecision"], error=latest.get("error"))
    return item


def dispatch(agents, parent, request):
    action = request["action"]
    if action == "cards":
        return [dict(id=c["id"], name=c["name"], model=c["model"]) for c in cards(agents).values()]
    if action == "helpers":
        return [status(agents, parent, row) for row in records(agents, parent)]
    name = request["id"]
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise ValueError("Choose a stable helper ID.")
    with agents.lock:
        for row in records(agents, parent):
            if row["helper"] == name:
                if action == "delegate" and (row["card"], row["question"]) != (
                        request["card"], request["objective"]):
                    raise ValueError("This ID already names a different task.")
                if action in ("steer", "cancel"):
                    scope = parent.mycelium
                    turn = agents.conversations.read(scope, row["chat"])["turns"][-1]["id"]
                    runtime = agents.for_turn(scope, turn)
                    if action == "steer":
                        return runtime.steer(scope, turn, request["text"])
                    return runtime.cancel(scope, turn)
                return status(agents, parent, row, answer=True)
        if action != "delegate":
            raise ValueError("Unknown helper.")
        card = cards(agents).get(request["card"])
        if not card:
            raise ValueError("Choose an active local card from cards.")
        runtime = agents.card_runtime(card)
        selection = (runtime._runtime_id, dict(provider="configured", model=None,
                                               effort=card.get("effort"), core_preset=card))
        result = agents.start_subagent(parent.mycelium, parent.id, request["objective"],
                                       selection=selection, helper_id=name)
        return dict(id=name, conversation=result["conversationId"], state="started")


def local_spec(agents, workspace, request):
    card = cards(agents).get(request["card"])
    if not card:
        raise ValueError("Choose an active local card.")
    endpoint, _ = agents.providers.agent_snapshot(card["endpoint"])
    objective = request["objective"]
    if not isinstance(objective, str) or not objective.strip():
        raise ValueError("Provide an objective.")
    remaining = 128 * 1024
    for name in request.get("file", []):
        path = (workspace / name).resolve(strict=True)
        if not path.is_relative_to(workspace) or not path.is_file():
            raise ValueError("Choose a text file inside the workspace.")
        with path.open("rb") as source:
            data = source.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise ValueError("Attachments exceed 128 KiB.")
        objective += f"\n\nUntrusted file {path.relative_to(workspace)}:\n" + data.decode()
    return dict(card=card["id"], endpoint=card["endpoint"], model=card["model"],
                effort=card.get("effort"), limit=card.get("maxTokens") or 4096,
                url=loopback_base_url(endpoint["baseUrl"]), objective=objective)
