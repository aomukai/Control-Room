"""Host policy shared with the card editor.

Control Room is the authoritative configuration source: the operator pins a
reasoning effort on a core card and the host applies it. A level whose mapping to
the provider's final request this host has not proven is still stored and still
sent — an unverified setting is not an error, and it is never silently replaced
by a default. The lists below are choices the editor offers, not gates: where
discovery offers nothing the editor accepts a typed level, and the host checks
only that it is a level token.
"""

import re

OPENAI = "https://api.openai.com/v1"
OPENROUTER = "https://openrouter.ai/api/v1"
# The documented API subset the editor offers as choices for these two hosts.
_API_MODELS = ("o3", "o4-mini", "gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-5.1", "gpt-5.2", "gpt-5.4")
_API_LEVELS = ("low", "medium", "high")
PLAN_LEVELS = {
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh"),
    "oh-my-pi": ("minimal", "low", "medium", "high", "xhigh"),
}
# The agent runtimes' own vocabulary: Oh My Pi's thinking levels and Codex's
# ``model_reasoning_effort``. Offered for every CLI/IDE card, and the shape a
# stored level must match. A provider that does not honour a level either ignores
# it (unsupported) or reports its own error; neither is a reason to refuse the
# operator's choice.
RUNTIME_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
# Oh My Pi's models.yml ``thinking.efforts`` schema, which its catalog loader
# enforces: it has no ``"none"``, so listing one rejects the whole models.yml and
# the runtime then reports no model selected. A generated profile therefore writes
# this set, never the editor's wider RUNTIME_LEVELS verbatim. ``"max"`` is accepted
# by the schema even though the plan proxy offers only up to ``"xhigh"``.
OMP_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
LEVEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
API_LEVELS = {
    OPENAI: {model: _API_LEVELS for model in _API_MODELS},
    OPENROUTER: {"openai/" + model: _API_LEVELS for model in _API_MODELS},
}
POLICY = {"plan": PLAN_LEVELS, "api": API_LEVELS, "runtime": list(RUNTIME_LEVELS)}


def level(value, label="reasoning effort"):
    """Validate one effort token, whatever route it was chosen for.

    Only the shape is checked: a short identifier the runtime can carry. Whether
    the route or the provider honours it is not decided here.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not LEVEL.fullmatch(value):
        raise ValueError(f"Enter a {label} the runtime accepts.")
    return value


def chat_parameters(base_url, model, effort):
    """The request body additions for a direct OpenAI-compatible chat turn.

    The level is sent as chosen. An endpoint outside the documented subsets still
    receives ``reasoning_effort``; whether it honours the field is the provider's
    business, and its refusal is reported rather than swallowed.
    """
    if effort is None:
        return {}
    if base_url.rstrip("/") == OPENROUTER:
        return {"reasoning": {"effort": effort}, "provider": {"require_parameters": True}}
    return {"reasoning_effort": effort}
