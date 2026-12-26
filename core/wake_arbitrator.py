"""
Project Libra — Local Desktop vs. Pi 4 Wake-Word Arbitration Lock.

Prevents duplicate responses when both the Windows Main PC microphone and the
Raspberry Pi 4 hear "Hey Libra" in the same room:
  - `ui/gui.py` calls `mark_local_wake(active=True)` when the Windows desktop mic
    wakes up, starts recording, or starts speaking, and `mark_local_idle()` when
    finished.
  - `web/server.py` checks `should_suppress_remote_pi(cooldown_sec=5.0)` on
    incoming `X-Libra-Client: pi_node` `/api/voice` requests and immediately
    returns `{"status": "ignored_duplicate", "reply_text": "", "audio_base64": ""}`
    when the PC is actively handling or just handled a local wake turn.
"""

from __future__ import annotations

import threading
import time
from typing import Dict

_LOCK = threading.Lock()
_ACTIVE: bool = False
_LAST_LOCAL_WAKE_TS: float = 0.0


def mark_local_wake(*, active: bool = True, now_ts: float | None = None) -> float:
    """Marks the Windows desktop voice pipeline as woken/recording/speaking."""
    global _ACTIVE, _LAST_LOCAL_WAKE_TS
    ts = time.time() if now_ts is None else float(now_ts)
    with _LOCK:
        _ACTIVE = bool(active)
        _LAST_LOCAL_WAKE_TS = ts
        return _LAST_LOCAL_WAKE_TS


def mark_local_idle(*, now_ts: float | None = None) -> float:
    """Marks the Windows desktop voice pipeline idle while refreshing the cooldown timestamp."""
    global _ACTIVE, _LAST_LOCAL_WAKE_TS
    ts = time.time() if now_ts is None else float(now_ts)
    with _LOCK:
        _ACTIVE = False
        _LAST_LOCAL_WAKE_TS = ts
        return _LAST_LOCAL_WAKE_TS


def should_suppress_remote_pi(cooldown_sec: float = 5.0, *, now_ts: float | None = None) -> bool:
    """Returns True if the Windows desktop mic is active or within `cooldown_sec` of its last wake/activity."""
    ts = time.time() if now_ts is None else float(now_ts)
    with _LOCK:
        if _ACTIVE:
            return True
        if _LAST_LOCAL_WAKE_TS > 0.0 and (ts - _LAST_LOCAL_WAKE_TS) < float(cooldown_sec):
            return True
        return False


def is_local_wake_recent(window_sec: float = 2.0, *, now_ts: float | None = None) -> bool:
    """Returns True if `mark_local_wake()` fired within the last `window_sec` seconds."""
    ts = time.time() if now_ts is None else float(now_ts)
    with _LOCK:
        if _LAST_LOCAL_WAKE_TS > 0.0 and (ts - _LAST_LOCAL_WAKE_TS) <= float(window_sec):
            return True
        return False


def get_arbitration_state() -> Dict[str, object]:
    with _LOCK:
        return {
            "active": _ACTIVE,
            "last_local_wake_ts": _LAST_LOCAL_WAKE_TS,
        }


def reset_arbitration_state() -> None:
    """Resets arbitration state (primarily for unit tests)."""
    global _ACTIVE, _LAST_LOCAL_WAKE_TS
    with _LOCK:
        _ACTIVE = False
        _LAST_LOCAL_WAKE_TS = 0.0
