import json
import os
import re
import threading
from datetime import datetime
from typing import Any, Dict, Optional

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_AUDIT_LOG_PATH = os.path.join(PROJECT_ROOT, "logs", "app_launch_audit.jsonl")

_AUDIT_LOCK = threading.Lock()

# Patterns for secrets/credentials that must never appear in local audit logs.
_SECRET_PATTERNS = [
    (
        re.compile(
            r"\b(password|passwd|pwd|passphrase|pin\s*code|pin|secret|token|api[_\-\s]?key|access[_\-\s]?key|auth[_\-\s]?token|client[_\-\s]?secret)\b"
            r"(\s*(?:is|=|:|to)\s*|\s+)(\"[^\"]*\"|'[^']*'|\S+)",
            re.IGNORECASE,
        ),
        r"\1 [REDACTED]",
    ),
    (
        re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
        "Bearer [REDACTED]",
    ),
    (
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|sk|xoxb|xoxp|AIza)[A-Za-z0-9_\-]{12,}\b"),
        "[REDACTED_TOKEN]",
    ),
]

# Patterns for message contents sent to or received from other people.
_MESSAGE_CONTENT_PATTERNS = [
    (
        re.compile(
            r"\b(saying|that\s+says|with\s+(?:the\s+)?message|message\s+body|texting\s+them|reply\s+saying)\b\s*[:\-]?\s*.+$",
            re.IGNORECASE,
        ),
        r"\1 [REDACTED_MESSAGE]",
    ),
    (
        re.compile(
            r"\b((?:send|message|dm|text|whatsapp|discord|email)\b[^:\n]{0,60}:\s*).+$",
            re.IGNORECASE,
        ),
        r"\1[REDACTED_MESSAGE]",
    ),
    (
        re.compile(
            r"\b(message|dm|text|whatsapp|discord|email)\b([^\"'\n]{0,40})([\"']).+?\3",
            re.IGNORECASE,
        ),
        r"\1\2[REDACTED_MESSAGE]",
    ),
]


def sanitize_audit_text(text: Optional[str], max_len: int = 200) -> str:
    """
    Sanitizes raw trigger/transcript text before writing to the local audit log.
    Strips passwords, tokens, secrets, and other people's message contents.
    """
    if not text:
        return ""
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text)).strip()
    for pat, repl in _SECRET_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    for pat, repl in _MESSAGE_CONTENT_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def get_audit_log_path(override_path: Optional[str] = None) -> str:
    """Resolves the local audit log path, respecting explicit override and LIBRA_APP_AUDIT_LOG."""
    if override_path:
        return os.path.abspath(override_path)
    env_path = os.environ.get("LIBRA_APP_AUDIT_LOG")
    if env_path and env_path.strip():
        return os.path.abspath(env_path.strip())
    return DEFAULT_AUDIT_LOG_PATH


def record_app_audit_event(
    *,
    event: str,
    outcome: str,
    raw_trigger: str = "",
    route: str = "dispatcher.direct",
    requested_target: str = "",
    resolved_app: Optional[str] = None,
    resolved_target: Optional[str] = None,
    match_type: str = "none",
    fuzzy_score: float = 0.0,
    is_game: bool = False,
    dry_run: bool = False,
    detail: str = "",
    audit_log_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Appends a structured JSONL audit record for every app launch, close,
    confirmation prompt, or blocked launch/close attempt.
    """
    safe_target = None
    if resolved_target:
        # Keep only executable basename or safe URI scheme/identifier without query secrets
        t_str = str(resolved_target).strip()
        if "://" in t_str:
            safe_target = t_str.split("?", 1)[0][:120]
        elif t_str.lower().startswith("shell:appsfolder"):
            safe_target = t_str[:120]
        else:
            safe_target = os.path.basename(t_str) or t_str[:120]

    record: Dict[str, Any] = {
        "timestamp": datetime.now().astimezone().isoformat(),
        "event": str(event or "unknown"),
        "outcome": str(outcome or "unknown"),
        "raw_trigger": sanitize_audit_text(raw_trigger),
        "route": str(route or "dispatcher.direct"),
        "requested_target": sanitize_audit_text(requested_target, max_len=100),
        "resolved_app": str(resolved_app) if resolved_app else None,
        "resolved_target": safe_target,
        "match_type": str(match_type or "none"),
        "fuzzy_score": round(float(fuzzy_score or 0.0), 4),
        "is_game": bool(is_game),
        "dry_run": bool(dry_run),
        "detail": sanitize_audit_text(detail, max_len=160),
    }

    log_path = get_audit_log_path(audit_log_path)
    try:
        parent = os.path.dirname(log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with _AUDIT_LOCK:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        # Audit logging must never break runtime dispatch
        pass

    return record
