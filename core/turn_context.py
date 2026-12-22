"""
Project Libra — Request-Scoped TurnContext (`core/turn_context.py`, Day 6 S8)

Replaces shared mutable `supervisor.llm.active_user_email` / `active_user_role`
attributes with a thread- and async-safe `contextvars.ContextVar` so concurrent
Web, WebSocket, and Desktop turns never bleed user identity, role, or session state.
"""

from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional


@dataclass(frozen=True)
class TurnContext:
    user_email: str = ""
    user_role: str = "guest"
    session_id: str = "default"
    client_scope: str = "remote_web"


_CURRENT_TURN_CONTEXT: contextvars.ContextVar[Optional[TurnContext]] = contextvars.ContextVar(
    "libra_turn_context",
    default=None,
)


def get_turn_context() -> Optional[TurnContext]:
    """Returns the active request-scoped `TurnContext`, or None if outside a turn."""
    return _CURRENT_TURN_CONTEXT.get()


@contextlib.contextmanager
def use_turn_context(
    *,
    user_email: str = "",
    user_role: str = "guest",
    session_id: str = "default",
    client_scope: str = "remote_web",
) -> Iterator[TurnContext]:
    """Binds a request-scoped `TurnContext` for the duration of the block and restores on exit."""
    ctx = TurnContext(
        user_email=str(user_email or "").strip().lower(),
        user_role=str(user_role or "guest").strip().lower(),
        session_id=str(session_id or "default").strip() or "default",
        client_scope=str(client_scope or "remote_web").strip() or "remote_web",
    )
    token = _CURRENT_TURN_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _CURRENT_TURN_CONTEXT.reset(token)


def run_in_turn_context(ctx: TurnContext, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Executes `fn(*args, **kwargs)` inside `ctx` (safe to pass to `asyncio.to_thread`)."""
    token = _CURRENT_TURN_CONTEXT.set(ctx)
    try:
        return fn(*args, **kwargs)
    finally:
        _CURRENT_TURN_CONTEXT.reset(token)
