"""Trace privacy: decides whether a LangSmith trace may show its content (prompts, answers, CVs).

A trace has two parts. Its structure (which node ran, in what order, how long it took, the model,
tokens, errors, scores and yes/no decisions) is what most debugging needs and holds nothing
personal. Its content (prompts with the CV and the brief, the candidate's answers, Claude's
replies) is personal. So:

- your own sessions (an admin account) are traced in full, as before;
- everyone else's are traced with every text replaced by "[hidden: N chars]"; numbers,
  true/false values and a few technical fields (model, stop_reason, role...) stay visible;
- a user can tick "Share this session with the developer" (sessions.share_for_debugging, set by
  PUT /sessions/{id}/sharing): from then on that session is traced in full. Earlier turns stay
  masked; scripts/replay_session.py can re-run a step of a shared session with full tracing.

How: LangSmith sends traces through a Client. The routes wrap their work in

    with tracing.private_unless(tracing.may_show(user, session)):
        ...  # graph.invoke, the voice turn, the CV check

which, when content must be hidden, sets a second Client, built with hide_inputs / hide_outputs
functions (mask() below), as the current one with langsmith.tracing_context(client=...). Both
LangGraph's tracer and the Anthropic wrapper (app/llm.py) take their client from that context,
so every run of the request goes through the masking client. It is a ContextVar, like
usage.attribute(), so it reaches the graph's threads. Code outside any route (scripts, evals,
LangGraph Studio) keeps the normal client and full traces.

Nothing changes when LANGSMITH_TRACING is off: no trace is sent at all.
"""

from contextlib import contextmanager
from functools import lru_cache

import langsmith

# Short technical fields whose text is never personal, kept visible for debugging.
VISIBLE_KEYS = {
    "model", "stop_reason", "stop_sequence", "role", "type", "status", "mode", "language", "kind",
    "criterion", "service_tier", "mime_type", "session_id", "thread_id", "langgraph_node", "effort",
    "doc_type", "action",
}


def mask(value, key: str | None = None):
    """A copy of `value` with every text hidden, keeping its shape, numbers and booleans.

    {"prompt": "Anna's CV...", "max_tokens": 4000} -> {"prompt": "[hidden: 12 chars]", "max_tokens": 4000}
    """
    if isinstance(value, dict):
        return {k: mask(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask(v, key) for v in value]
    if isinstance(value, str):
        if key in VISIBLE_KEYS and len(value) <= 100:
            return value
        return f"[hidden: {len(value)} chars]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if hasattr(value, "model_dump"):  # a Pydantic object, e.g. AnswerEvaluation
        return mask(value.model_dump(), key)
    return f"[hidden: {type(value).__name__}]"  # anything else: say what it was, not what it holds


@lru_cache
def masking_client() -> langsmith.Client:
    """The LangSmith client for traces whose content must stay hidden (created once)."""
    return langsmith.Client(hide_inputs=mask, hide_outputs=mask)


def may_show(user, session=None) -> bool:
    """True when this request's traces may show their content: an admin's own work, or a session
    its owner chose to share."""
    return bool(getattr(user, "is_admin", False) or (session is not None and session.share_for_debugging))


@contextmanager
def private_unless(show: bool):
    """Inside this block, traces are full when `show` is true, else masked."""
    if show:
        yield
        return
    with langsmith.tracing_context(client=masking_client()):
        yield
