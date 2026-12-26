"""
Project Libra — Weekly Gemini Coach Audit CLI (`scripts/weekly_coach_audit.py`)

Reads `logs/ubuntu_agent_audit.jsonl` over a configurable lookback window (default 7 days),
filters failed / looped / timed-out / unverified runs, groups recurring failure patterns,
sanitizes secrets, raw x,y coordinates, and CAPTCHA traces, optionally consults Gemini via
`core/cloud_coach.py` (`CloudCoach`), and writes a structured Markdown audit report
(`logs/weekly_audit_report_<YYYY-MM-DD>.md`).

Guardrails:
  1. Local-First & Graceful Fallback: `--offline`, disabled `CloudCoach`, missing credentials,
     missing log file, or Gemini quota/network errors degrade cleanly to a local-only report
     and exit 0.
  2. Dry-Run Default: Without `--apply`, never modifies `assets/LESSONS.md`.
  3. Report-Only Playbooks: Proposed semantic playbooks are included ONLY inside the Markdown
     report and NEVER auto-written to `assets/vault/ubuntu_skills/`.
  4. Strict Sanitization: Redacts tokens/secrets, strips raw x,y pixel coordinates, and
     excludes CAPTCHA / anti-bot traces before sending to Gemini or writing outputs.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.cloud_coach import (  # noqa: E402
    CloudCoach,
    contains_captcha_content,
    resolve_gemini_api_key,
    sanitize_semantic_text,
)

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 7
DEFAULT_LOG_PATH = os.path.join(PROJECT_ROOT, "logs", "ubuntu_agent_audit.jsonl")
DEFAULT_LESSONS_PATH = os.path.join(PROJECT_ROOT, "assets", "LESSONS.md")
DEFAULT_OUTPUT_DIR = os.path.join(PROJECT_ROOT, "logs")

FAILURE_EVENTS = frozenset(
    {
        "loop_warning",
        "needs_help",
        "repeat_after_success_blocked",
        "emergency_stop",
    }
)
FAILURE_STATUSES = frozenset({"error", "no_change"})
FAILURE_VERIFICATIONS = frozenset({"error", "no_change", "unverified"})

_COORD_ARG_KEYS = frozenset(
    {
        "x",
        "y",
        "x1",
        "y1",
        "x2",
        "y2",
        "resolved_x",
        "resolved_y",
        "node_cursor",
        "coord_x",
        "coord_y",
        "cursor_x",
        "cursor_y",
    }
)

_SENSITIVE_ARG_KEYS = frozenset(
    {
        "text",
        "message",
        "password",
        "passcode",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "auth_token",
        "access_token",
        "refresh_token",
        "client_secret",
        "cookie",
        "credentials",
    }
)

_SECRET_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{8,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:gh[pousr]|github_pat)_[0-9A-Za-z_]{6,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bsk-[0-9A-Za-z\-_]{8,}\b"), "[REDACTED_KEY]"),
    (
        re.compile(
            r'(["\']?\b(?:password|passcode|passwd|token|secret|api_key|apikey|'
            r'access_token|refresh_token|auth_token|client_secret)\b["\']?\s*[:=]\s*)'
            r'(?:"[^"]*"|\'[^\']*\'|[^\s,;}\]]+)',
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
)

_EXTRA_COORD_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"@\s*\(\s*\d{1,5}\s*,\s*\d{1,5}\s*\)"),
    re.compile(r"\(\s*\d{1,5}\s*,\s*\d{1,5}\s*\)"),
    re.compile(
        r"\b(?:at|coords?|coordinates?|pos|position|point)\s+\d{1,5}\s*,\s*\d{1,5}\b",
        re.IGNORECASE,
    ),
)

_LESSON_CORE_RE = re.compile(
    r"^-?\s*\*\*Trigger\*\*\s*:\s*(.*?)\s*\|\s*\*\*Avoid\*\*\s*:\s*(.*?)\s*\|\s*\*\*Corrected Action\*\*\s*:\s*(.*?)\s*$",
    re.IGNORECASE,
)
_LESSON_TIMESTAMP_SUFFIX_RE = re.compile(r"\s*\(\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?\)\s*$")


@dataclass
class FailurePattern:
    goal: str
    failure_kind: str
    action: str
    count: int = 0
    job_ids: List[str] = field(default_factory=list)
    sample_detail: str = ""
    sample_traces: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class ProposedLessonRule:
    trigger: str
    avoid: str
    corrected_action: str

    def core_line(self) -> str:
        return (
            f"- **Trigger**: `{self.trigger}` | "
            f"**Avoid**: `{self.avoid}` | "
            f"**Corrected Action**: `{self.corrected_action}`"
        )

    def format_line(self, timestamp_str: str) -> str:
        return f"{self.core_line()} ({timestamp_str})"


@dataclass
class ProposedPlaybook:
    title: str
    goal: str
    steps: List[str] = field(default_factory=list)


@dataclass
class AuditReportResult:
    report_path: str
    report_markdown: str
    total_lines: int
    malformed_lines: int
    window_events: int
    total_jobs: int
    failed_jobs: int
    failure_events: int
    captcha_excluded: int
    patterns: List[FailurePattern]
    mode: str
    fallback_reason: str
    apply: bool
    proposed_rules: List[ProposedLessonRule]
    proposed_playbooks: List[ProposedPlaybook]
    applied_rules_count: int
    skipped_duplicate_count: int
    lessons_path: str
    log_missing: bool = False


def parse_utc_timestamp(raw: Any) -> Optional[datetime]:
    """Parses an ISO-8601 timestamp string into a UTC-aware datetime, or None if invalid."""
    if not isinstance(raw, str):
        return None
    txt = raw.strip()
    if not txt:
        return None
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def redact_secrets(text: Any) -> str:
    """Redacts Bearer tokens, API keys, GitHub/OpenAI tokens, and key-value secrets."""
    s = str(text or "")
    if not s:
        return ""
    for pat, repl in _SECRET_PATTERNS:
        s = pat.sub(repl, s)
    return s


def sanitize_text(text: Any) -> str:
    """Redacts secrets and strips raw x,y pixel coordinates."""
    s = redact_secrets(text)
    if not s:
        return ""
    s = sanitize_semantic_text(s)
    for pat in _EXTRA_COORD_PATTERNS:
        s = pat.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" ,;:-")
    return s


def _collect_text_blobs(entry: Dict[str, Any], goal: str = "") -> List[str]:
    blobs: List[str] = [str(goal or "")]
    for key in (
        "goal",
        "summary",
        "reason",
        "plan_failure_reason",
        "retry_reason",
        "thought",
        "target_label",
        "action",
        "handoff_note",
        "instruction",
        "loop_kind",
    ):
        val = entry.get(key)
        if val:
            blobs.append(str(val))
    args = entry.get("args")
    if isinstance(args, dict):
        for k, v in args.items():
            if v is not None:
                blobs.append(f"{k}: {v}")
    recent_actions = entry.get("recent_actions")
    if recent_actions:
        blobs.append(str(recent_actions))
    return blobs


def _entry_contains_captcha(entry: Dict[str, Any], goal: str = "") -> bool:
    return any(contains_captcha_content(blob) for blob in _collect_text_blobs(entry, goal=goal))


def _sanitize_args(raw_args: Any) -> Dict[str, Any]:
    if not isinstance(raw_args, dict):
        return {}
    safe: Dict[str, Any] = {}
    for k, v in raw_args.items():
        k_low = str(k).strip().lower()
        if k_low in _COORD_ARG_KEYS:
            continue
        if k_low in _SENSITIVE_ARG_KEYS:
            safe[k] = "[REDACTED]"
            continue
        if isinstance(v, str):
            cleaned = sanitize_text(v)
            if cleaned:
                safe[k] = cleaned
        elif isinstance(v, (list, tuple)):
            safe_items = []
            for item in v:
                if isinstance(item, str):
                    safe_items.append(sanitize_text(item))
                elif isinstance(item, dict):
                    safe_items.append(_sanitize_args(item))
                else:
                    safe_items.append(item)
            safe[k] = safe_items
        elif isinstance(v, dict):
            safe[k] = _sanitize_args(v)
        else:
            safe[k] = v
    return safe


def sanitize_trace_entry(entry: Dict[str, Any], goal: str = "") -> Dict[str, Any]:
    """Produces a coordinate-free, secret-free dictionary representation of an audit entry."""
    out: Dict[str, Any] = {}
    for key in (
        "timestamp",
        "event",
        "job_id",
        "step",
        "action",
        "status",
        "verification",
        "loop_kind",
    ):
        val = entry.get(key)
        if val is not None and val != "":
            out[key] = sanitize_text(val) if isinstance(val, str) else val

    if goal:
        out["goal"] = sanitize_text(goal)

    for text_key in ("plan_failure_reason", "retry_reason", "target_label", "summary", "thought", "reason"):
        val = entry.get(text_key)
        if val:
            cleaned = sanitize_text(val)
            if cleaned:
                out[text_key] = cleaned[:200]

    if isinstance(entry.get("args"), dict):
        safe_args = _sanitize_args(entry["args"])
        if safe_args:
            out["args"] = safe_args

    if isinstance(entry.get("recent_actions"), list):
        safe_recent: List[Any] = []
        for item in entry["recent_actions"][-6:]:
            if isinstance(item, (list, tuple)):
                safe_recent.append([sanitize_text(x) for x in item])
            else:
                safe_recent.append(sanitize_text(item))
        if safe_recent:
            out["recent_actions"] = safe_recent

    return out


def is_failure_entry(entry: Dict[str, Any]) -> Tuple[bool, str]:
    """
    Returns `(True, failure_kind)` if the audit entry represents a failed, looped,
    timed-out, blocked, or unverified run/step; otherwise `(False, "")`.
    """
    event = str(entry.get("event") or "").strip().lower()
    plan_failure_reason = str(entry.get("plan_failure_reason") or "").strip()
    status = str(entry.get("status") or "").strip().lower()
    verification = str(entry.get("verification") or "").strip().lower()

    if plan_failure_reason:
        return True, plan_failure_reason
    if event in FAILURE_EVENTS:
        return True, event
    if event == "goal_completed" and entry.get("verified") is False:
        return True, "unverified_completion"
    if status in FAILURE_STATUSES:
        return True, status
    if verification in FAILURE_VERIFICATIONS:
        return True, verification
    return False, ""


def parse_audit_jsonl(log_path: str) -> Tuple[List[Dict[str, Any]], int, int, bool]:
    """
    Reads JSONL line-by-line, skipping blank and malformed lines gracefully.
    Returns `(records, total_nonblank_lines, malformed_lines, log_missing)`.
    """
    if not os.path.isfile(log_path):
        return [], 0, 0, True

    records: List[Dict[str, Any]] = []
    total_lines = 0
    malformed_lines = 0
    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            total_lines += 1
            try:
                parsed = json.loads(line)
            except Exception:
                malformed_lines += 1
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
            else:
                malformed_lines += 1
    return records, total_lines, malformed_lines, False


def analyze_audit_records(
    records: Iterable[Dict[str, Any]],
    *,
    days: int = DEFAULT_DAYS,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Filters records to `[now_utc - timedelta(days=days), now_utc]`, resolves `job_id -> goal`,
    excludes CAPTCHA traces, and clusters recurring failure patterns.
    """
    if now is None:
        now_utc = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now_utc = now.replace(tzinfo=timezone.utc)
    else:
        now_utc = now.astimezone(timezone.utc)

    lookback_days = max(0, int(days))
    cutoff_utc = now_utc - timedelta(days=lookback_days)

    all_records = [r for r in records if isinstance(r, dict)]

    # Build job_id -> goal map across full log so jobs started before cutoff still resolve goal.
    job_goals: Dict[str, str] = {}
    captcha_jobs: Set[str] = set()
    for rec in all_records:
        if str(rec.get("event") or "").strip().lower() == "goal_started":
            jid = str(rec.get("job_id") or "").strip()
            goal_txt = str(rec.get("goal") or "").strip()
            if jid and goal_txt:
                job_goals[jid] = goal_txt
                if contains_captcha_content(goal_txt):
                    captcha_jobs.add(jid)

    window_records: List[Dict[str, Any]] = []
    window_job_ids: Set[str] = set()
    failed_job_ids: Set[str] = set()
    captcha_excluded = 0
    failure_events = 0

    clusters: Dict[Tuple[str, str, str], FailurePattern] = {}

    for rec in all_records:
        ts = parse_utc_timestamp(rec.get("timestamp"))
        if ts is None or ts < cutoff_utc or ts > now_utc:
            continue
        window_records.append(rec)

        jid = str(rec.get("job_id") or "").strip()
        if jid:
            window_job_ids.add(jid)

        raw_goal = str(rec.get("goal") or job_goals.get(jid, "") or "").strip()
        is_fail, failure_kind = is_failure_entry(rec)
        if not is_fail:
            continue

        if (jid and jid in captcha_jobs) or _entry_contains_captcha(rec, goal=raw_goal):
            captcha_excluded += 1
            continue

        failure_events += 1
        if jid:
            failed_job_ids.add(jid)

        sanitized_entry = sanitize_trace_entry(rec, goal=raw_goal)
        clean_goal = sanitized_entry.get("goal") or "(unknown goal)"
        clean_kind = sanitize_text(failure_kind) or "error"
        clean_action = sanitize_text(
            rec.get("action") or rec.get("event") or "unknown"
        ) or "unknown"

        key = (clean_goal.lower(), clean_kind.lower(), clean_action.lower())
        pat = clusters.get(key)
        if pat is None:
            detail_candidates = [
                sanitized_entry.get("plan_failure_reason"),
                sanitized_entry.get("retry_reason"),
                sanitized_entry.get("loop_kind"),
                sanitized_entry.get("target_label"),
                sanitized_entry.get("summary"),
            ]
            sample_detail = next((str(d) for d in detail_candidates if d), "")
            pat = FailurePattern(
                goal=clean_goal,
                failure_kind=clean_kind,
                action=clean_action,
                count=0,
                job_ids=[],
                sample_detail=sample_detail,
                sample_traces=[],
            )
            clusters[key] = pat

        pat.count += 1
        if jid and jid not in pat.job_ids:
            pat.job_ids.append(jid)
        if len(pat.sample_traces) < 3:
            pat.sample_traces.append(sanitized_entry)

    sorted_patterns = sorted(
        clusters.values(),
        key=lambda p: (-p.count, p.goal.lower(), p.failure_kind.lower(), p.action.lower()),
    )

    return {
        "now_utc": now_utc,
        "cutoff_utc": cutoff_utc,
        "window_events": len(window_records),
        "total_jobs": len(window_job_ids),
        "failed_jobs": len(failed_job_ids),
        "failure_events": failure_events,
        "captcha_excluded": captcha_excluded,
        "patterns": sorted_patterns,
    }


def _extract_json_dict(raw_text: str) -> Dict[str, Any]:
    txt = str(raw_text or "").strip()
    if not txt:
        return {}
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, flags=re.DOTALL)
    if fence:
        txt = fence.group(1).strip()
    elif not txt.startswith("{"):
        brace = re.search(r"\{.*\}", txt, flags=re.DOTALL)
        if brace:
            txt = brace.group(0)
    try:
        parsed = json.loads(txt)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _classify_gemini_error(exc: Exception, api_key: Optional[str] = None) -> str:
    err_name = type(exc).__name__
    err_msg = str(exc)
    if api_key and api_key in err_msg:
        err_msg = err_msg.replace(api_key, "[REDACTED]")
    low = err_msg.lower()
    if "429" in low or "402" in low or "quota" in low or "resource_exhausted" in low or "payment required" in low:
        return "quota_exceeded"
    if "401" in low or "403" in low or "permission" in low or "api key" in low:
        return "auth_error"
    if "timeout" in low or "timed out" in low or "connection" in low or "network" in low:
        return "network_error"
    return f"api_error:{err_name}"


def _build_audit_prompt(patterns: List[FailurePattern], window_days: int) -> str:
    cluster_payload = [
        {
            "goal": pat.goal,
            "failure_kind": pat.failure_kind,
            "action": pat.action,
            "occurrences": pat.count,
            "sample_detail": pat.sample_detail,
            "sample_traces": pat.sample_traces[:2],
        }
        for pat in patterns[:12]
    ]
    return (
        f"You are Project Libra's Weekly Audit Coach reviewing the past {window_days} days of "
        "sanitized Ubuntu autonomous agent failure patterns.\n"
        "Propose concise, non-redundant operational rules for LESSONS.md and semantic playbooks "
        "for recurring failures.\n"
        "STRICT RULES:\n"
        "- NEVER include raw pixel x,y coordinates.\n"
        "- NEVER include tokens, passwords, or secrets.\n"
        "- NEVER include CAPTCHAs, 'I'm not a robot', or human-verification bypasses.\n"
        "- Keep each trigger/avoid/corrected_action concise and actionable.\n"
        "Respond ONLY with valid JSON matching:\n"
        '{"lesson_rules": [{"trigger": "...", "avoid": "...", "corrected_action": "..."}], '
        '"proposed_playbooks": [{"title": "...", "goal": "...", "steps": ["..."]}]}\n\n'
        f"Sanitized Failure Clusters:\n{json.dumps(cluster_payload, ensure_ascii=False)}"
    )


def consult_gemini_for_audit(
    patterns: List[FailurePattern],
    *,
    days: int,
    offline: bool = False,
    project_root: str = PROJECT_ROOT,
    config: Optional[Dict[str, Any]] = None,
    client_factory: Optional[Callable[[Any], Any]] = None,
    lessons_path: Optional[str] = None,
) -> Tuple[str, str, List[ProposedLessonRule], List[ProposedPlaybook]]:
    """
    Consults Gemini via `CloudCoach` config/auth when enabled and online.
    Returns `(mode, fallback_reason, proposed_rules, proposed_playbooks)`.
    Never raises; falls back gracefully on disabled/offline/missing-key/quota/network errors.
    """
    if offline:
        return "offline", "offline_flag", [], []

    coach = CloudCoach(
        project_root=project_root,
        config=config,
        client_factory=client_factory,
        lessons_path=lessons_path,
    )
    if not coach.is_enabled():
        return "local_fallback", "cloud_coach_disabled", [], []

    if not patterns:
        return "local_only", "no_failures_in_window", [], []

    api_key: Optional[str] = None
    if coach.backend == "vertexai":
        client, err_reason = coach._get_vertex_client()
        if client is None:
            return "local_fallback", (err_reason or "sdk_unavailable"), [], []
    else:
        cfg = coach._load_config()
        api_key = resolve_gemini_api_key(config=cfg, project_root=coach.project_root)
        if not api_key:
            logger.warning("[WeeklyAudit] CloudCoach enabled, but no Gemini API key found; staying local.")
            return "local_fallback", "missing_api_key", [], []
        client = coach._get_client(api_key)
        if client is None:
            return "local_fallback", "sdk_unavailable", [], []

    prompt = _build_audit_prompt(patterns, days)
    try:
        response = client.models.generate_content(
            model=coach.model,
            contents=[prompt],
        )
    except Exception as exc:
        reason = _classify_gemini_error(exc, api_key=api_key)
        logger.warning(f"[WeeklyAudit] Gemini audit call failed ({reason}); falling back to local report.")
        return "local_fallback", reason, [], []

    raw_text = str(getattr(response, "text", "") or "").strip()
    parsed = _extract_json_dict(raw_text)
    if not parsed:
        return "local_fallback", "invalid_or_empty_response", [], []

    rules: List[ProposedLessonRule] = []
    raw_rules = parsed.get("lesson_rules")
    if isinstance(raw_rules, list):
        for item in raw_rules[:12]:
            if not isinstance(item, dict):
                continue
            trig_raw = str(item.get("trigger") or "")
            avoid_raw = str(item.get("avoid") or "")
            act_raw = str(item.get("corrected_action") or "")
            if any(contains_captcha_content(x) for x in (trig_raw, avoid_raw, act_raw)):
                continue
            trig = sanitize_text(trig_raw)
            avoid = sanitize_text(avoid_raw)
            act = sanitize_text(act_raw)
            if trig and avoid and act:
                rules.append(ProposedLessonRule(trigger=trig, avoid=avoid, corrected_action=act))

    playbooks: List[ProposedPlaybook] = []
    raw_playbooks = parsed.get("proposed_playbooks")
    if isinstance(raw_playbooks, list):
        for pb in raw_playbooks[:8]:
            if not isinstance(pb, dict):
                continue
            title_raw = str(pb.get("title") or pb.get("goal") or "")
            goal_raw = str(pb.get("goal") or title_raw)
            raw_steps = pb.get("steps")
            if not isinstance(raw_steps, list):
                continue
            if contains_captcha_content(title_raw) or contains_captcha_content(goal_raw):
                continue
            if any(contains_captcha_content(st) for st in raw_steps):
                continue
            clean_title = sanitize_text(title_raw)
            clean_goal = sanitize_text(goal_raw) or clean_title
            clean_steps = [sanitize_text(st) for st in raw_steps[:10]]
            clean_steps = [st for st in clean_steps if st]
            if clean_title and clean_steps:
                playbooks.append(ProposedPlaybook(title=clean_title, goal=clean_goal, steps=clean_steps))

    return "online", "", rules, playbooks


def normalize_lesson_core(line: str) -> Optional[str]:
    """
    Normalizes a `LESSONS.md` rule line to its canonical
    `trigger | avoid | corrected_action` key, ignoring timestamp suffixes,
    surrounding backticks, case, and extra whitespace.
    """
    s = str(line or "").strip()
    if not s:
        return None
    s = _LESSON_TIMESTAMP_SUFFIX_RE.sub("", s).strip()
    m = _LESSON_CORE_RE.match(s)
    if not m:
        return None
    parts: List[str] = []
    for grp in m.groups():
        cleaned = grp.strip().strip("`").strip()
        cleaned = re.sub(r"\s+", " ", cleaned).lower()
        parts.append(cleaned)
    return " | ".join(parts)


def apply_lessons_deduplicated(
    lessons_path: str,
    proposed_rules: List[ProposedLessonRule],
    *,
    now_utc: datetime,
) -> Tuple[int, int]:
    """
    Appends only non-duplicate rules to `lessons_path`.
    Returns `(appended_count, skipped_duplicate_count)`.
    """
    if not proposed_rules:
        return 0, 0

    existing_text = ""
    existing_cores: Set[str] = set()
    if os.path.isfile(lessons_path):
        with open(lessons_path, "r", encoding="utf-8", errors="replace") as fh:
            existing_text = fh.read()
        for existing_line in existing_text.splitlines():
            core = normalize_lesson_core(existing_line)
            if core:
                existing_cores.add(core)

    ts_str = now_utc.strftime("%Y-%m-%d %H:%M")
    lines_to_append: List[str] = []
    skipped = 0

    for rule in proposed_rules:
        candidate_line = rule.format_line(ts_str)
        norm = normalize_lesson_core(candidate_line)
        if not norm or norm in existing_cores:
            skipped += 1
            continue
        existing_cores.add(norm)
        lines_to_append.append(candidate_line)

    if lines_to_append:
        parent = os.path.dirname(os.path.abspath(lessons_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        prefix = "" if (not existing_text or existing_text.endswith("\n")) else "\n"
        with open(lessons_path, "a", encoding="utf-8") as fh:
            fh.write(prefix + "\n".join(lines_to_append) + "\n")

    return len(lines_to_append), skipped


def _md_cell(value: Any, max_len: int = 80) -> str:
    txt = sanitize_text(value).replace("|", "\\|").replace("\n", " ").strip()
    if len(txt) > max_len:
        txt = txt[: max_len - 3].rstrip() + "..."
    return txt or "-"


def render_audit_report(
    *,
    now_utc: datetime,
    cutoff_utc: datetime,
    days: int,
    log_path: str,
    lessons_path: str,
    total_lines: int,
    malformed_lines: int,
    window_events: int,
    total_jobs: int,
    failed_jobs: int,
    failure_events: int,
    captcha_excluded: int,
    patterns: List[FailurePattern],
    mode: str,
    fallback_reason: str,
    apply: bool,
    proposed_rules: List[ProposedLessonRule],
    proposed_playbooks: List[ProposedPlaybook],
    applied_rules_count: int,
    skipped_duplicate_count: int,
    log_missing: bool,
) -> str:
    date_str = now_utc.strftime("%Y-%m-%d")
    apply_label = "applied" if apply else "dry_run"
    mode_disp = mode if not fallback_reason else f"{mode} ({fallback_reason})"

    lines: List[str] = [
        f"# Project Libra Weekly Coach Audit Report ({date_str})",
        "",
        f"- **Generated (UTC):** {now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **Lookback Window:** Last {days} day(s) (`{cutoff_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}` to `{now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}`)",
        f"- **Audit Log:** `{log_path}`" + (" *(missing — empty local report generated)*" if log_missing else ""),
        f"- **Mode:** `{mode_disp}`",
        f"- **Apply Mode:** `{apply_label}` (`LESSONS.md` target: `{lessons_path}`)",
        "- **Playbook Vault Policy:** Report-only (no files written to `assets/vault/ubuntu_skills/`)",
        "",
        "## Summary Metrics",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Non-blank JSONL lines parsed | {total_lines} |",
        f"| Malformed JSONL lines skipped | {malformed_lines} |",
        f"| Events within lookback window | {window_events} |",
        f"| Total jobs in window | {total_jobs} |",
        f"| Failed / looped / timed-out jobs | {failed_jobs} |",
        f"| Failure events recorded | {failure_events} |",
        f"| CAPTCHA traces excluded | {captcha_excluded} |",
        f"| Recurring failure patterns | {len(patterns)} |",
        f"| Proposed `LESSONS.md` rules | {len(proposed_rules)} |",
        f"| Rules appended to `LESSONS.md` | {applied_rules_count} |",
        f"| Duplicate rules skipped | {skipped_duplicate_count} |",
        f"| Proposed semantic playbooks | {len(proposed_playbooks)} |",
        "",
        "## Recurring Failure Patterns",
        "",
    ]

    if not patterns:
        lines.append("No non-CAPTCHA failure, loop, timeout, or unverified completion patterns found in the lookback window.")
    else:
        lines.extend(
            [
                "| # | Goal | Failure / Event | Action | Count | Jobs | Sample Detail |",
                "| ---: | :--- | :--- | :--- | ---: | ---: | :--- |",
            ]
        )
        for idx, pat in enumerate(patterns, start=1):
            lines.append(
                f"| {idx} | {_md_cell(pat.goal, 64)} | {_md_cell(pat.failure_kind, 32)} | "
                f"{_md_cell(pat.action, 24)} | {pat.count} | {len(pat.job_ids)} | {_md_cell(pat.sample_detail, 72)} |"
            )

    lines.extend(["", "## Proposed `LESSONS.md` Rules", ""])
    if not proposed_rules:
        if mode == "online":
            lines.append("Gemini returned no new non-CAPTCHA lesson rules for this window.")
        else:
            lines.append(f"No Gemini rules proposed (mode: `{mode_disp}`).")
    else:
        status_note = (
            f"Applied to `{lessons_path}`: {applied_rules_count} appended, {skipped_duplicate_count} duplicate(s) skipped."
            if apply
            else "Dry-run mode: rules listed below were NOT written to `assets/LESSONS.md`."
        )
        lines.append(status_note)
        lines.append("")
        ts_preview = now_utc.strftime("%Y-%m-%d %H:%M")
        for rule in proposed_rules:
            lines.append(rule.format_line(ts_preview))

    lines.extend(["", "## Proposed Semantic Playbooks (Report-Only)", ""])
    if not proposed_playbooks:
        if mode == "online":
            lines.append("Gemini returned no new semantic playbooks for this window.")
        else:
            lines.append(f"No semantic playbooks proposed (mode: `{mode_disp}`).")
    else:
        lines.append(
            "These semantic playbooks are coordinate-free proposals for review ONLY and were NOT written to `assets/vault/ubuntu_skills/`."
        )
        for pb in proposed_playbooks:
            lines.extend(["", f"### {pb.title}", "", f"- **Goal:** {pb.goal}", ""])
            for step_idx, step_txt in enumerate(pb.steps, start=1):
                lines.append(f"{step_idx}. {step_txt}")

    return "\n".join(lines).rstrip() + "\n"


def run_weekly_audit(
    *,
    days: int = DEFAULT_DAYS,
    log_path: str = DEFAULT_LOG_PATH,
    lessons_path: str = DEFAULT_LESSONS_PATH,
    output_dir: str = DEFAULT_OUTPUT_DIR,
    output_path: Optional[str] = None,
    offline: bool = False,
    apply: bool = False,
    now: Optional[datetime] = None,
    config: Optional[Dict[str, Any]] = None,
    client_factory: Optional[Callable[[Any], Any]] = None,
    project_root: str = PROJECT_ROOT,
) -> AuditReportResult:
    """Runs the end-to-end weekly audit and writes the Markdown report."""
    records, total_lines, malformed_lines, log_missing = parse_audit_jsonl(log_path)
    analysis = analyze_audit_records(records, days=days, now=now)
    now_utc: datetime = analysis["now_utc"]
    cutoff_utc: datetime = analysis["cutoff_utc"]
    patterns: List[FailurePattern] = analysis["patterns"]

    mode, fallback_reason, proposed_rules, proposed_playbooks = consult_gemini_for_audit(
        patterns,
        days=days,
        offline=offline,
        project_root=project_root,
        config=config,
        client_factory=client_factory,
        lessons_path=lessons_path,
    )

    applied_count = 0
    skipped_dup_count = 0
    if apply and proposed_rules:
        applied_count, skipped_dup_count = apply_lessons_deduplicated(
            lessons_path,
            proposed_rules,
            now_utc=now_utc,
        )

    report_md = render_audit_report(
        now_utc=now_utc,
        cutoff_utc=cutoff_utc,
        days=days,
        log_path=log_path,
        lessons_path=lessons_path,
        total_lines=total_lines,
        malformed_lines=malformed_lines,
        window_events=analysis["window_events"],
        total_jobs=analysis["total_jobs"],
        failed_jobs=analysis["failed_jobs"],
        failure_events=analysis["failure_events"],
        captcha_excluded=analysis["captcha_excluded"],
        patterns=patterns,
        mode=mode,
        fallback_reason=fallback_reason,
        apply=apply,
        proposed_rules=proposed_rules,
        proposed_playbooks=proposed_playbooks,
        applied_rules_count=applied_count,
        skipped_duplicate_count=skipped_dup_count,
        log_missing=log_missing,
    )

    if output_path:
        final_report_path = output_path
    else:
        filename = f"weekly_audit_report_{now_utc.strftime('%Y-%m-%d')}.md"
        final_report_path = os.path.join(output_dir, filename)

    report_parent = os.path.dirname(os.path.abspath(final_report_path))
    if report_parent:
        os.makedirs(report_parent, exist_ok=True)
    with open(final_report_path, "w", encoding="utf-8") as fh:
        fh.write(report_md)

    return AuditReportResult(
        report_path=final_report_path,
        report_markdown=report_md,
        total_lines=total_lines,
        malformed_lines=malformed_lines,
        window_events=analysis["window_events"],
        total_jobs=analysis["total_jobs"],
        failed_jobs=analysis["failed_jobs"],
        failure_events=analysis["failure_events"],
        captcha_excluded=analysis["captcha_excluded"],
        patterns=patterns,
        mode=mode,
        fallback_reason=fallback_reason,
        apply=apply,
        proposed_rules=proposed_rules,
        proposed_playbooks=proposed_playbooks,
        applied_rules_count=applied_count,
        skipped_duplicate_count=skipped_dup_count,
        lessons_path=lessons_path,
        log_missing=log_missing,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Project Libra Weekly Gemini Coach Audit CLI (dry-run by default)."
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=f"Lookback window in days (default: {DEFAULT_DAYS}).",
    )
    parser.add_argument(
        "--log-path",
        default=DEFAULT_LOG_PATH,
        help=f"Path to ubuntu_agent_audit.jsonl (default: {DEFAULT_LOG_PATH}).",
    )
    parser.add_argument(
        "--lessons-path",
        default=DEFAULT_LESSONS_PATH,
        help=f"Path to LESSONS.md (default: {DEFAULT_LESSONS_PATH}).",
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory for weekly_audit_report_<YYYY-MM-DD>.md (default: {DEFAULT_OUTPUT_DIR}).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional explicit Markdown report output path.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Disable Gemini calls and generate a local-only stats report.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Append non-duplicate proposed rules to --lessons-path (default is dry-run).",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    result = run_weekly_audit(
        days=args.days,
        log_path=args.log_path,
        lessons_path=args.lessons_path,
        output_dir=args.output_dir,
        output_path=args.output,
        offline=bool(args.offline),
        apply=bool(args.apply),
    )
    print(
        f"Weekly audit report written to {result.report_path} "
        f"(mode={result.mode}, patterns={len(result.patterns)}, "
        f"rules={len(result.proposed_rules)}, applied={result.applied_rules_count})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
