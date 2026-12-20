"""
Project Libra — General-Purpose Autonomous Ubuntu Agent (F19 / F20 / M6 Learning)

Hybrid Main-PC-Brain / Ubuntu-Hands Perception-Plan-Act-Verify loop enabling Project Libra
to execute arbitrary multi-step desktop, messaging, browser, and opt-in shell tasks on
the owner's dedicated Ubuntu execution node while keeping full human-in-the-loop control:
  - Visible human-like mouse glide/hover, click/double-click, keyboard typing, and shortcuts
  - Set-of-Mark (SoM) + RapidOCR grounding + multi-cue post-action visual verification
  - Trial-and-error reflection & per-run failed-attempt penalty avoidance
  - Persistent one-by-one learned UI skills (SQLite + Markdown playbooks + Train Mode)
  - Pause immediately OR Pause-After-Current-Step
  - Resume with live steering instructions (and learning from steering corrections)
  - Manual User Takeover (releases synthetic inputs + suspends agent + learns demonstrations)
  - Green / Amber / Red risk-tiered action gating with single-use pre-approval grant binding
  - Prompt-injection sanitization on untrusted OCR / window-title text
  - Structured JSONL audit logging & Main PC result return
"""

from __future__ import annotations

import contextlib
import copy
import inspect
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.model_manager import normalize_plan_output as _normalize_plan_output, resolve_ollama_host
from core.remote_task_client import JobStatus
from core.spatial import SpatialGroundingEngine, compute_screen_diff
from core.version import get_client_build_string
from tools.computer_use_agent import AutonomousComputerUseAgent


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_AUDIT_LOG_PATH = os.path.join(PROJECT_ROOT, "logs", "ubuntu_agent_audit.jsonl")
logger = logging.getLogger(__name__)
_NON_COUNTING_FAILURE_REASONS = frozenset({"blocked_by_gaming", "cancelled", "no_planner_configured"})

ALLOWED_AUTONOMOUS_ACTIONS = frozenset({
    "hover",
    "move",
    "click",
    "double_click",
    "right_click",
    "drag",
    "click_mark",
    "type_text",
    "paste_text",
    "press_key",
    "hotkey",
    "scroll",
    "launch_app",
    "open_url",
    "focus_window",
    "send_message",
    "shell_exec",
    "wait",
    "done",
    "needs_help",
})

POINTER_ACTIONS = frozenset({
    "click",
    "double_click",
    "right_click",
    "hover",
    "move",
    "drag",
    "click_mark",
})

_VERIFIED_UI_ACTIONS = frozenset({
    "click",
    "click_mark",
    "double_click",
    "right_click",
    "drag",
    "type_text",
    "paste_text",
    "press_key",
    "scroll",
})

_MESSAGING_APPS = ("discord", "whatsapp", "slack", "telegram", "signal", "gmail", "mail", "thunderbird")
_CREDENTIAL_RE = re.compile(
    r"\b(?:password|passwd|passcode|credential|secret|api[_\s-]?key|private[_\s-]?key|auth[_\s-]?token|totp|otp|pin\s+code|2fa|credit\s+card|cvv|ssn)\b",
    re.IGNORECASE,
)
_PASSWORD_DIALOG_RE = re.compile(
    r"\b(?:password|authentication\s+required|unlock|keyring|enter\s+(?:your\s+)?password|sudo|polkit|policykit|authenticate)\b",
    re.IGNORECASE,
)
_DESTRUCTIVE_RE = re.compile(
    r"\b(?:rm\s+-rf|mkfs|dd\s+if=|shutdown|reboot|poweroff|format\s+|sudo\s+rm|wipe|erase\s+(?:all|disk|data|account)|delete\s+(?:all|account|repo|files)|drop\s+table)\b",
    re.IGNORECASE,
)
_AMBER_LABEL_RE = re.compile(
    r"\b(?:send(?:\s+(?:message|reply|email|mail))?|submit(?:\s+form)?|post(?:\s+(?:reply|comment|update))?|publish|pay\s+now|confirm\s+purchase|checkout|place\s+order|buy\s+now)\b",
    re.IGNORECASE,
)
_SENSITIVE_AUDIT_KEYS = frozenset({
    "text",
    "message",
    "follow_text",
    "password",
    "passcode",
    "secret",
    "token",
})
_SENSITIVE_AUDIT_ACTIONS = frozenset({
    "type_text",
    "paste_text",
    "send_message",
})
_KNOWN_POST_CONDITION_APPS: Dict[str, Tuple[str, ...]] = {
    "discord": ("discord",),
    "whatsapp": ("whatsapp",),
    "youtube": ("youtube",),
    "chrome": ("chrome", "chromium"),
    "github": ("github",),
    "google": ("google",),
    "files": ("files", "thunar", "nautilus", "dolphin", "pcmanfm", "file manager"),
    "terminal": ("terminal", "xfce4-terminal", "gnome-terminal", "konsole", "xterm", "bash", "zsh"),
    "browser": ("chrome", "chromium", "google-chrome", "firefox"),
}
_POST_COND_STOPWORDS = frozenset({
    "a", "an", "and", "the", "for", "on", "in", "to", "of", "with", "into", "from",
    "open", "go", "visit", "launch", "search", "find", "look", "up", "click",
    "play", "watch", "run", "do", "check", "verify", "complete", "finish", "task",
    "target", "ubuntu", "server", "desktop", "app", "browser", "page", "window",
    "chrome", "youtube", "google", "github", "discord", "whatsapp", "files", "terminal",
})


def _filter_kwargs_for_callable(fn: Any, candidate_kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """Passes only keyword arguments supported by `fn` (preserves FakeRemoteGUI compatibility)."""
    try:
        sig = inspect.signature(fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_var_kw:
            return dict(candidate_kwargs)
        return {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
    except Exception:
        return {}


@contextlib.contextmanager
def _timed_phase(timings_dict: Dict[str, float], phase_name: str):
    """Context manager measuring elapsed wall-clock milliseconds into `timings_dict[phase_name]`."""
    t0 = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        timings_dict[phase_name] = round(float(timings_dict.get(phase_name, 0.0)) + elapsed_ms, 2)


_KNOWNSITE_KEYWORDS = frozenset({
    "youtube", "google", "github", "gmail", "discord", "whatsapp",
    "reddit", "wikipedia", "amazon", "twitter", "x.com", "netflix",
})
_BROWSER_WINDOW_ALIASES = ("chrome", "chromium", "google-chrome", "firefox")
_CHROME_PANEL_LABELS = frozenset({
    "applications", "places", "desktop", "trash", "file system", "home",
    "minimize", "maximize", "close", "window menu", "workspace", "clock",
    "panel", "show applications", "activities", "desktop menu",
})


@dataclass
class _JobControlState:
    job_id: str
    goal: str
    status: str = JobStatus.RUNNING.value
    pause_after_step: bool = False
    paused: bool = False
    takeover_active: bool = False
    cancelled: bool = False
    steering_queue: List[str] = field(default_factory=list)
    pending_approval: Optional[Dict[str, Any]] = None
    approval_decision: Optional[Dict[str, Any]] = None
    pre_approval_grant: Optional[Dict[str, Any]] = None
    grant_consumed: bool = False
    unattended: bool = False
    train_mode: bool = False
    steps: List[Dict[str, Any]] = field(default_factory=list)
    current_step: int = 0
    max_steps: int = 20
    hard_max_steps: int = 40
    budget_extensions: int = 0
    summary: str = ""
    matched_skills: List[Dict[str, Any]] = field(default_factory=list)
    failed_attempts: List[Dict[str, Any]] = field(default_factory=list)
    failure_lessons: List[str] = field(default_factory=list)
    takeover_before_summary: str = ""
    last_obs_summary: str = ""
    consecutive_planner_failures: int = 0
    last_pointer_outcome: str = ""
    consecutive_post_pointer_blocks: int = 0
    executor_outdated_notice: str = ""
    skill_decay_recorded: bool = False
    recent_action_sigs: List[Tuple[str, str]] = field(default_factory=list)
    loop_replan_injected: bool = False
    loop_detected_count: int = 0
    progress_history: List[Dict[str, Any]] = field(default_factory=list)
    last_verified_pointer: Optional[Dict[str, Any]] = None
    repeat_after_success_replanned: bool = False
    cloud_coach_calls: int = 0
    cloud_coach_notes: List[Dict[str, Any]] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cond: threading.Condition = field(default_factory=threading.Condition)


class UbuntuAutonomousAgent:
    """
    General-purpose Perception-Plan-Act-Verify autonomous agent for the owner's Ubuntu node.

    Designed for safe, interruptible, general-purpose desktop automation & trial-and-error learning:
      - Human-like smooth cursor hover/move/click & keyboard actions via RemoteGUIControlAgent
      - SoM + RapidOCR perceptual awareness & multi-cue post-action visual diff verification
      - Trial-and-error reflection & per-run failed-attempt avoidance
      - Persistent one-by-one learned UI skills (SQLite + Markdown + Train Mode + Steering + Takeover)
      - Arbitrary Linux GUI apps (`launch_app`, `open_url`, `focus_window`, `list_windows`)
      - Messaging workflows (e.g., Discord, WhatsApp) with Amber read-back approval
      - Opt-in shell commands (Red-tier approval + server `EXECUTOR_ALLOW_SHELL=1`)
    """

    MAX_CONSECUTIVE_FAILURES = 3
    MAX_CONSECUTIVE_NO_CHANGE = 4

    def __init__(
        self,
        gui_control: Any = None,
        spatial: Any = None,
        model_mgr: Any = None,
        task_client: Any = None,
        connector_registry: Any = None,
        *,
        memory: Any = None,
        skill_memory: Any = None,
        cloud_coach: Any = None,
        train_mode: bool = False,
        planner_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        ollama_host: Optional[str] = None,
        planner_model: str = "qwen3:8b",
        use_llm_planner: bool = True,
        audit_log_path: Optional[str] = None,
        wait_poll_sec: float = 0.05,
        step_delay_sec: float = 0.15,
        diff_change_threshold: Optional[float] = None,
        submit_poll_timeout_sec: float = 2.0,
        submit_poll_interval_sec: float = 0.5,
    ):
        self.gui = gui_control
        self.spatial = spatial
        self.model_mgr = model_mgr
        self.task_client = task_client
        self.connector_registry = connector_registry
        self.memory = memory
        self.skill_memory = skill_memory
        if cloud_coach is not None:
            self.cloud_coach = cloud_coach
        else:
            try:
                from core.cloud_coach import CloudCoach

                self.cloud_coach = CloudCoach()
            except Exception:
                self.cloud_coach = None
        self.train_mode = bool(train_mode)
        self.planner_fn = planner_fn
        self.ollama_host = resolve_ollama_host(ollama_host)
        self.planner_model = planner_model
        self.use_llm_planner = use_llm_planner

        if audit_log_path is not None:
            self.audit_log_path: Optional[str] = audit_log_path
        elif os.environ.get("LIBRA_UBUNTU_AUDIT_LOG"):
            self.audit_log_path = os.environ.get("LIBRA_UBUNTU_AUDIT_LOG")
        elif os.environ.get("LIBRA_TEST_MODE") == "1":
            self.audit_log_path = None
        else:
            self.audit_log_path = DEFAULT_AUDIT_LOG_PATH

        self.wait_poll_sec = max(0.01, float(wait_poll_sec))
        self.step_delay_sec = max(0.0, float(step_delay_sec))
        self.submit_poll_timeout_sec = max(0.0, float(submit_poll_timeout_sec))
        self.submit_poll_interval_sec = max(0.05, float(submit_poll_interval_sec))
        if diff_change_threshold is not None:
            self.diff_change_threshold = max(0.0, float(diff_change_threshold))
        else:
            try:
                self.diff_change_threshold = max(0.0, float(os.environ.get("LIBRA_DIFF_CHANGE_THRESHOLD", "0.006")))
            except (TypeError, ValueError):
                self.diff_change_threshold = 0.006

        self._lock = threading.RLock()
        self._jobs: Dict[str, _JobControlState] = {}
        self._last_run_result: Optional[Dict[str, Any]] = None
        self._planner_warm: bool = False
        self._consecutive_planner_failures: int = 0

    def set_train_mode(self, enabled: bool) -> None:
        self.train_mode = bool(enabled)

    def get_last_run_result(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._last_run_result)

    # ------------------------------------------------------------------
    # Prompt-Injection Sanitization & Risk Classification (F19 / F20)
    # ------------------------------------------------------------------

    @staticmethod
    def sanitize_screen_text(raw_text: str) -> str:
        """Sanitizes untrusted OCR, window title, or DOM text before passing to planners."""
        return AutonomousComputerUseAgent.sanitize_untrusted_screen_text(raw_text)

    @classmethod
    def classify_action_risk(
        cls,
        action: str,
        args: Optional[Dict[str, Any]] = None,
        *,
        active_window_title: str = "",
        thought: str = "",
        target_label: str = "",
    ) -> Dict[str, Any]:
        """
        Classifies a proposed Ubuntu step into Green / Amber / Red risk tiers:
          - Green: observation, focusing/launching safe apps, hovering, searching, scrolling, non-sending clicks/typing
          - Amber: sending messages (Discord/WhatsApp/email), pressing Enter in a chat window, form submit/payment clicks
          - Red: shell_exec, credential/password fields, destructive operations
        """
        act = str(action or "").strip().lower()
        params = args if isinstance(args, dict) else {}
        win_low = str(active_window_title or "").lower()
        thought_low = str(thought or "").lower()
        label_low = str(target_label or params.get("target_label") or "").strip().lower()
        text_val = str(params.get("text") or params.get("message") or "").strip()
        cmd_val = str(params.get("command") or "").strip()
        target_field = str(params.get("target_field") or params.get("role_hint") or "").lower()
        combined = f"{act} {text_val} {cmd_val} {target_field} {thought_low} {label_low}"

        # RED TIER: Always requires explicit human preview approval
        if act == "shell_exec":
            return {
                "tier": "red",
                "requires_approval": True,
                "can_use_pre_approval": False,
                "category": "shell_exec",
                "reason": "Executing a shell command on Ubuntu requires explicit approval.",
                "preview": f"Run shell command on Ubuntu: `{cmd_val[:220]}`",
            }
        if _DESTRUCTIVE_RE.search(combined):
            return {
                "tier": "red",
                "requires_approval": True,
                "can_use_pre_approval": False,
                "category": "destructive_action",
                "reason": "Potentially destructive system or account action requires explicit approval.",
                "preview": f"Destructive action ({act}): {label_low or text_val or cmd_val or thought[:120]}",
            }
        if act in ("type_text", "paste_text") and _CREDENTIAL_RE.search(f"{target_field} {thought_low} {label_low} {text_val}"):
            return {
                "tier": "red",
                "requires_approval": True,
                "can_use_pre_approval": False,
                "category": "credential_input",
                "reason": "Typing into a credential/password field requires explicit approval.",
                "preview": f"Input into sensitive field ({target_field or label_low or 'credential'}).",
            }
        if act in ("click", "click_mark", "double_click") and _CREDENTIAL_RE.search(label_low) and any(
            w in label_low for w in ("reveal", "show", "copy", "submit", "export", "confirm")
        ):
            return {
                "tier": "red",
                "requires_approval": True,
                "can_use_pre_approval": False,
                "category": "credential_action",
                "reason": "Interacting with a sensitive credential control requires explicit approval.",
                "preview": f"Credential action on '{label_low}'.",
            }

        # AMBER TIER: External messaging / irreversible send / form submit / purchase
        if act == "send_message":
            app_name = str(params.get("app") or params.get("platform") or "messaging app").strip()
            recipient = str(params.get("recipient") or params.get("contact") or "active chat").strip()
            return {
                "tier": "amber",
                "requires_approval": True,
                "can_use_pre_approval": True,
                "category": "external_message",
                "app": app_name.lower(),
                "recipient": recipient,
                "text": text_val,
                "reason": f"Sending a message via {app_name} to {recipient} requires approval.",
                "preview": f"Send {app_name.title()} message to '{recipient}': \"{text_val}\"",
            }

        in_messaging_win = any(app in win_low for app in _MESSAGING_APPS)
        if act == "press_key" and str(params.get("key") or "").lower() in ("enter", "return"):
            if in_messaging_win or any(w in thought_low for w in ("send", "reply", "submit", "post")):
                if not any(w in thought_low for w in ("search", "open chat", "select contact", "navigate", "address bar", "video", "play")):
                    return {
                        "tier": "amber",
                        "requires_approval": True,
                        "can_use_pre_approval": True,
                        "category": "send_or_submit",
                        "app": next((a for a in _MESSAGING_APPS if a in win_low), "app"),
                        "recipient": str(params.get("recipient") or active_window_title or "").strip(),
                        "text": text_val,
                        "reason": "Pressing Enter to send/submit in a messaging or form window requires approval.",
                        "preview": f"Press Enter to send/submit in '{active_window_title or 'active window'}'",
                    }

        if act in ("click", "click_mark", "double_click"):
            thought_amber = any(
                w in thought_low
                for w in ("click send", "send button", "submit form", "post reply", "confirm purchase", "pay now", "place order")
            )
            label_amber = bool(label_low and _AMBER_LABEL_RE.search(label_low))
            if thought_amber or label_amber:
                disp = target_label or thought[:140]
                return {
                    "tier": "amber",
                    "requires_approval": True,
                    "can_use_pre_approval": True,
                    "category": "external_submit",
                    "app": str(params.get("app") or "").lower(),
                    "recipient": str(params.get("recipient") or "").strip(),
                    "text": text_val,
                    "reason": "Clicking a send, submit, or payment control requires approval.",
                    "preview": f"Click send/submit ({disp})",
                }

        # GREEN TIER: Safe local/Ubuntu observation & navigation
        return {
            "tier": "green",
            "requires_approval": False,
            "can_use_pre_approval": False,
            "category": "safe_gui",
            "reason": "Safe GUI navigation/observation action.",
            "preview": "",
        }

    @staticmethod
    def _matches_pre_approval_grant(grant: Optional[Dict[str, Any]], risk_info: Dict[str, Any]) -> bool:
        """
        Single-use exact binding check for Amber pre-approval grants.
        Red-tier actions can NEVER be pre-approved.
        """
        if not grant or not isinstance(grant, dict):
            return False
        if not risk_info.get("can_use_pre_approval"):
            return False
        g_app = str(grant.get("app") or "").strip().lower()
        g_rec = str(grant.get("recipient") or "").strip().lower()
        g_txt = str(grant.get("text") or "").strip()

        r_app = str(risk_info.get("app") or "").strip().lower()
        r_rec = str(risk_info.get("recipient") or "").strip().lower()
        r_txt = str(risk_info.get("text") or "").strip()

        if g_app and r_app and g_app != r_app:
            return False
        if g_rec and g_rec != r_rec:
            return False
        if g_txt and g_txt != r_txt:
            return False
        return bool(g_app or g_rec or g_txt)

    # ------------------------------------------------------------------
    # Audit Log Helper
    # ------------------------------------------------------------------

    @classmethod
    def _sanitize_audit_args(cls, action: str, args: Any) -> Dict[str, Any]:
        """Deep-copies `args` and redacts sensitive text/credential fields for audit logs."""
        if not isinstance(args, dict):
            return {}
        act = str(action or "").strip().lower()

        def _redact_dict(d: Dict[str, Any]) -> Dict[str, Any]:
            out: Dict[str, Any] = {}
            for k, v in d.items():
                k_low = str(k).strip().lower()
                if isinstance(v, dict):
                    out[k] = _redact_dict(v)
                elif k_low in _SENSITIVE_AUDIT_KEYS or (
                    act in _SENSITIVE_AUDIT_ACTIONS and k_low in ("content", "body")
                ):
                    if isinstance(v, str):
                        out[k] = f"[REDACTED len={len(v)}]" if v else ""
                    elif v is not None:
                        s = str(v)
                        out[k] = f"[REDACTED len={len(s)}]" if s else v
                    else:
                        out[k] = v
                else:
                    out[k] = copy.deepcopy(v)
            return out

        return _redact_dict(args)

    @classmethod
    def _build_step_audit_entry(
        cls,
        *,
        job_id: str,
        step: int,
        action: str,
        args: Dict[str, Any],
        risk_tier: str,
        status: str,
        verification: str,
        coord_source: str = "",
        resolved_x: Optional[int] = None,
        resolved_y: Optional[int] = None,
        node_cursor: Optional[Dict[str, int]] = None,
        pointer_mismatch: bool = False,
        repair_attempted: bool = False,
        repair_target: Optional[Any] = None,
        repair_reason: str = "",
        timing: Optional[Dict[str, Any]] = None,
        plan_failure_reason: str = "",
        plan_failure_detail: str = "",
        observe_error: str = "",
        goal_check: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "event": "step",
            "job_id": job_id,
            "step": step,
            "action": action,
            "args": cls._sanitize_audit_args(action, args),
            "risk_tier": risk_tier,
            "status": status,
            "verification": verification,
            "coord_source": coord_source,
            "resolved_x": resolved_x,
            "resolved_y": resolved_y,
            "node_cursor": copy.deepcopy(node_cursor),
            "pointer_mismatch": bool(pointer_mismatch),
            "repair_attempted": repair_attempted,
            "goal_check": (
                copy.deepcopy(goal_check)
                if isinstance(goal_check, dict)
                else {
                    "all_satisfied": False,
                    "inconclusive": True,
                    "satisfied_count": 0,
                    "total": 0,
                    "subgoals": [],
                }
            ),
            "timing": copy.deepcopy(timing) if isinstance(timing, dict) else {},
        }
        if repair_attempted or repair_reason or repair_target is not None:
            entry["repair_target"] = copy.deepcopy(repair_target)
            if repair_reason:
                entry["repair_reason"] = str(repair_reason)
        if plan_failure_reason:
            entry["plan_failure_reason"] = str(plan_failure_reason)
        if plan_failure_detail:
            entry["plan_failure_detail"] = str(plan_failure_detail)[:200]
        if observe_error:
            entry["observe_error"] = str(observe_error)[:300]
        if action == "drag" and isinstance(args, dict):
            for k in ("x1", "y1", "x2", "y2"):
                if args.get(k) is not None:
                    entry[k] = args[k]
        return entry

    @staticmethod
    def _is_post_pointer_guarded_action(action: str, args: Dict[str, Any]) -> bool:
        act = str(action or "").strip().lower()
        if act in ("type_text", "paste_text"):
            return True
        if not isinstance(args, dict):
            return False
        if act == "press_key":
            key_norm = str(args.get("key") or "").strip().lower().replace(" ", "")
            return key_norm in ("enter", "return", "ctrl+enter", "ctrl+return")
        if act == "hotkey":
            raw_keys = args.get("keys")
            if isinstance(raw_keys, (list, tuple)):
                norm_keys = [str(k).strip().lower() for k in raw_keys if str(k).strip()]
            elif isinstance(raw_keys, str):
                norm_keys = [k.strip().lower() for k in raw_keys.split("+") if k.strip()]
            else:
                norm_keys = []
            return norm_keys in (["ctrl", "enter"], ["ctrl", "return"])
        return False

    def _write_audit(self, entry: Dict[str, Any]) -> None:
        if not self.audit_log_path:
            return
        try:
            parent = os.path.dirname(os.path.abspath(self.audit_log_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            rec = {"timestamp": _utc_now_iso(), **entry}
            with open(self.audit_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Per-Job Cooperative Controls (Contract #4)
    # ------------------------------------------------------------------

    def get_job_state(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            st = self._jobs.get(job_id)
            if st is None:
                return None
            return {
                "job_id": st.job_id,
                "goal": st.goal,
                "status": st.status,
                "pause_after_step": st.pause_after_step,
                "paused": st.paused,
                "takeover_active": st.takeover_active,
                "cancelled": st.cancelled,
                "train_mode": st.train_mode,
                "current_step": st.current_step,
                "max_steps": st.max_steps,
                "hard_max_steps": st.hard_max_steps,
                "budget_extensions": st.budget_extensions,
                "pending_approval": copy.deepcopy(st.pending_approval),
                "steps": copy.deepcopy(st.steps),
                "failure_lessons": list(st.failure_lessons),
                "summary": st.summary,
            }

    def get_active_job_id(self) -> Optional[str]:
        with self._lock:
            for jid in reversed(list(self._jobs.keys())):
                st = self._jobs[jid]
                if st.status not in (
                    JobStatus.COMPLETED.value,
                    JobStatus.FAILED.value,
                    JobStatus.CANCELLED.value,
                ):
                    return jid
            return None

    def pause(self, job_id: str, after_current_step: bool = True) -> Dict[str, Any]:
        with self._lock:
            st = self._jobs.get(job_id)
        if st is None:
            return {"status": "not_found", "job_id": job_id}
        with st.cond:
            if after_current_step:
                st.pause_after_step = True
            else:
                st.paused = True
                st.pause_after_step = False
                st.status = JobStatus.PAUSED.value
            st.cond.notify_all()
        if not after_current_step and self.gui and hasattr(self.gui, "release_all_inputs"):
            try:
                self.gui.release_all_inputs()
            except Exception:
                pass
        if self.task_client and hasattr(self.task_client, "pause_task"):
            try:
                self.task_client.pause_task(job_id, after_current_step=after_current_step)
            except Exception:
                pass
        self._write_audit({"event": "pause", "job_id": job_id, "after_current_step": after_current_step})
        return {"status": st.status, "job_id": job_id, "pause_after_step": st.pause_after_step}

    def resume(self, job_id: str, instruction: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            st = self._jobs.get(job_id)
        if st is None:
            return {"status": "not_found", "job_id": job_id}
        clean_inst = str(instruction or "").strip() if instruction else ""
        with st.cond:
            if clean_inst:
                st.steering_queue.append(clean_inst)
            st.paused = False
            st.pause_after_step = False
            st.takeover_active = False
            st.last_pointer_outcome = ""
            st.consecutive_post_pointer_blocks = 0
            if st.status not in (JobStatus.COMPLETED.value, JobStatus.FAILED.value, JobStatus.CANCELLED.value):
                st.status = JobStatus.RUNNING.value
            last_step = copy.deepcopy(st.steps[-1]) if st.steps else None
            st.cond.notify_all()

        if clean_inst and self.skill_memory and hasattr(self.skill_memory, "record_steering_lesson"):
            try:
                self.skill_memory.record_steering_lesson(
                    st.goal,
                    clean_inst,
                    step_context=last_step,
                )
            except Exception:
                pass

        if self.task_client and hasattr(self.task_client, "resume_task"):
            try:
                self.task_client.resume_task(job_id, instruction=instruction)
            except Exception:
                pass
        self._write_audit({"event": "resume", "job_id": job_id, "instruction": clean_inst})
        return {"status": st.status, "job_id": job_id, "instruction": instruction}

    def _quick_obs_summary(self) -> str:
        win = ""
        ocr_snip: List[str] = []
        if self.gui:
            if hasattr(self.gui, "get_active_window_title"):
                try:
                    win = self.sanitize_screen_text(self.gui.get_active_window_title() or "")
                except Exception:
                    pass
            if self.spatial and hasattr(self.gui, "capture_screenshot") and hasattr(self.spatial, "extract_screen_text_ocr"):
                try:
                    img = self.gui.capture_screenshot()
                    if img is not None:
                        for row in (self.spatial.extract_screen_text_ocr(img) or [])[:6]:
                            txt = self.sanitize_screen_text(row.get("text", ""))
                            if txt:
                                ocr_snip.append(txt)
                except Exception:
                    pass
        parts = []
        if win:
            parts.append(f"win={win}")
        if ocr_snip:
            parts.append(f"ocr={', '.join(ocr_snip[:4])}")
        return "; ".join(parts) or "Ubuntu desktop"

    def takeover(self, job_id: str, active: bool = True, handoff_note: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            st = self._jobs.get(job_id)
        if st is None:
            return {"status": "not_found", "job_id": job_id}
        note_clean = str(handoff_note or "").strip() if handoff_note else ""

        if active:
            before_sum = st.last_obs_summary or self._quick_obs_summary()
            with st.cond:
                st.takeover_before_summary = before_sum
                st.takeover_active = True
                st.paused = True
                st.pause_after_step = False
                st.status = JobStatus.USER_TAKEOVER.value
                st.cond.notify_all()
        else:
            after_sum = self._quick_obs_summary()
            with st.cond:
                before_sum = st.takeover_before_summary
                st.takeover_active = False
                st.paused = False
                st.last_pointer_outcome = ""
                st.consecutive_post_pointer_blocks = 0
                if note_clean:
                    st.steering_queue.append(note_clean)
                if st.status not in (JobStatus.COMPLETED.value, JobStatus.FAILED.value, JobStatus.CANCELLED.value):
                    st.status = JobStatus.RUNNING.value
                st.cond.notify_all()

            if self.skill_memory and hasattr(self.skill_memory, "record_takeover_lesson"):
                try:
                    self.skill_memory.record_takeover_lesson(
                        st.goal,
                        before_sum,
                        after_sum,
                        owner_note=note_clean,
                    )
                except Exception:
                    pass

        if active and self.gui and hasattr(self.gui, "release_all_inputs"):
            try:
                self.gui.release_all_inputs()
            except Exception:
                pass
        if self.task_client and hasattr(self.task_client, "takeover_task"):
            try:
                self.task_client.takeover_task(job_id, active=active, handoff_note=note_clean)
            except Exception:
                pass
        self._write_audit({"event": "takeover", "job_id": job_id, "active": active, "handoff_note": note_clean})
        return {"status": st.status, "job_id": job_id, "active": active}

    def approve(self, job_id: str, approval_id: str, approved: bool) -> Dict[str, Any]:
        with self._lock:
            st = self._jobs.get(job_id)
        if st is None:
            return {"status": "not_found", "job_id": job_id}
        with st.cond:
            st.approval_decision = {
                "approval_id": str(approval_id),
                "approved": bool(approved),
                "decided_at": _utc_now_iso(),
            }
            st.pending_approval = None
            if not approved:
                st.paused = True
                st.status = JobStatus.PAUSED.value
            else:
                st.paused = False
                st.status = JobStatus.RUNNING.value
            st.cond.notify_all()
        if self.task_client and hasattr(self.task_client, "approve_task"):
            try:
                self.task_client.approve_task(job_id, approval_id, approved)
            except Exception:
                pass
        self._write_audit({"event": "approval", "job_id": job_id, "approval_id": approval_id, "approved": approved})
        return {"status": st.status, "job_id": job_id, "approval_id": approval_id, "approved": approved}

    def cancel(self, job_id: str) -> Dict[str, Any]:
        with self._lock:
            st = self._jobs.get(job_id)
        if st is None:
            return {"status": "not_found", "job_id": job_id}
        with st.cond:
            st.cancelled = True
            st.cancel_event.set()
            st.paused = False
            st.pause_after_step = False
            st.pending_approval = None
            st.status = JobStatus.CANCELLED.value
            st.cond.notify_all()
        if self.gui and hasattr(self.gui, "release_all_inputs"):
            try:
                self.gui.release_all_inputs()
            except Exception:
                pass
        if self.task_client and hasattr(self.task_client, "cancel_task"):
            try:
                self.task_client.cancel_task(job_id)
            except Exception:
                pass
        self._write_audit({"event": "cancel", "job_id": job_id})
        return {"status": JobStatus.CANCELLED.value, "job_id": job_id}

    def emergency_stop(self) -> Dict[str, Any]:
        cancelled_ids: List[str] = []
        with self._lock:
            jids = list(self._jobs.keys())
        for jid in jids:
            st = self._jobs.get(jid)
            if st and st.status not in (
                JobStatus.COMPLETED.value,
                JobStatus.FAILED.value,
                JobStatus.CANCELLED.value,
            ):
                self.cancel(jid)
                cancelled_ids.append(jid)
        if self.gui and hasattr(self.gui, "release_all_inputs"):
            try:
                self.gui.release_all_inputs()
            except Exception:
                pass
        if self.task_client and hasattr(self.task_client, "emergency_stop"):
            try:
                self.task_client.emergency_stop()
            except Exception:
                pass
        self._write_audit({"event": "emergency_stop", "cancelled_ids": cancelled_ids})
        return {"status": "stopped", "cancelled_ids": cancelled_ids}

    # ------------------------------------------------------------------
    # Perception, Perceptual Verification & Reflexion Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def parse_messaging_goal(goal: str) -> Optional[Dict[str, str]]:
        """
        Extracts structured messaging intent from natural requests like:
          - 'open Discord and type hi'
          - 'open Discord and reply hi to Alex'
          - 'go to WhatsApp and reply okay to my mom'
          - 'reply a message okay to my mom on WhatsApp'
          - 'send hi to #general on Discord'
        """
        q = (goal or "").strip()
        q_low = q.lower()
        platform = ""
        if "whatsapp" in q_low:
            platform = "whatsapp"
        elif "discord" in q_low:
            platform = "discord"
        else:
            return None

        # Pattern 1: "... reply [a message] <text> to <recipient> [on <platform>]"
        m_rep = re.search(
            r"\breply(?:\s+(?:a\s+)?(?:message|with))?\s+['\"]?(.+?)['\"]?\s+to\s+(?:my\s+)?(.+?)(?:\s+on\s+(?:discord|whatsapp)|\s+in\s+(?:discord|whatsapp)|[\.\?!]*$)",
            q,
            re.IGNORECASE,
        )
        if m_rep:
            msg = m_rep.group(1).strip().strip("\"'")
            rec = m_rep.group(2).strip().strip("\"'")
            if msg and rec:
                return {"app": platform, "recipient": rec, "text": msg}

        # Pattern 2: "... message/dm/text/send <text> to <recipient>" or "send <recipient> <text>"
        m_send = re.search(
            r"\b(?:send|type|write)\s+['\"]?(.+?)['\"]?\s+(?:to|in)\s+(?:my\s+)?(.+?)(?:\s+on\s+(?:discord|whatsapp)|[\.\?!]*$)",
            q,
            re.IGNORECASE,
        )
        if m_send:
            msg = m_send.group(1).strip().strip("\"'")
            rec = m_send.group(2).strip().strip("\"'")
            if rec.lower() in ("discord", "whatsapp", "the discord", "the whatsapp"):
                return {"app": platform, "recipient": "", "text": msg}
            if msg and rec:
                return {"app": platform, "recipient": rec, "text": msg}

        # Pattern 3: "... message/dm/text <recipient> ... saying <text>"
        m_say = re.search(
            r"\b(?:message|dm|text|tell|reply\s+to)\s+(?:my\s+)?(.+?)\s+(?:on\s+(?:discord|whatsapp)\s+)?(?:saying|with|:)\s+['\"]?(.+?)['\"]?[\.\?!]*$",
            q,
            re.IGNORECASE,
        )
        if m_say:
            rec = m_say.group(1).strip().strip("\"'")
            msg = m_say.group(2).strip().strip("\"'")
            if msg and rec:
                return {"app": platform, "recipient": rec, "text": msg}

        # Pattern 4: "open Discord and type hi" (active chat in app)
        m_type = re.search(
            r"\b(?:type|say|send|write)\s+['\"]?(.+?)['\"]?(?:\s+(?:in|on)\s+(?:the\s+)?(?:discord|whatsapp))?[\.\?!]*$",
            q,
            re.IGNORECASE,
        )
        if m_type:
            msg = m_type.group(1).strip().strip("\"'")
            if msg:
                return {"app": platform, "recipient": "", "text": msg}

        return None

    def _observe(
        self,
        *,
        screenshot: Any = None,
        active_window: Optional[str] = None,
        windows: Optional[List[Dict[str, Any]]] = None,
        skip_capture: bool = False,
    ) -> Dict[str, Any]:
        """Captures current Ubuntu desktop state (windows, active title, screenshot, SoM catalog & OCR)."""
        active_title = ""
        win_list: List[Dict[str, Any]] = []
        ocr_items: List[str] = []
        ocr_rows_with_coords: List[Dict[str, Any]] = []
        mark_dict: Dict[int, Dict[str, Any]] = {}
        catalog_text = ""
        som_image_b64 = ""
        screen_dhash = ""
        vision_scale = 1.0
        raw_native_size: Any = None
        raw_vision_size: Any = None
        observe_errors: List[str] = []
        obs_timings: Dict[str, float] = {"capture": 0.0, "ocr": 0.0, "som": 0.0}

        if active_window is not None:
            active_title = self.sanitize_screen_text(active_window)
        elif self.gui and hasattr(self.gui, "get_active_window_title"):
            try:
                active_title = self.sanitize_screen_text(self.gui.get_active_window_title() or "")
            except Exception as exc:
                err_txt = f"get_active_window_title: {type(exc).__name__}: {exc}"
                logger.warning(f"[UbuntuAgent _observe] {err_txt}")
                observe_errors.append(err_txt)

        if windows is not None:
            for w in windows[:20]:
                if isinstance(w, dict):
                    win_list.append({
                        "title": self.sanitize_screen_text(w.get("title", "")),
                        "wm_class": self.sanitize_screen_text(w.get("wm_class", "")),
                        "active": bool(w.get("active", False)),
                    })
        elif self.gui and hasattr(self.gui, "list_windows"):
            try:
                raw_wins = self.gui.list_windows() or []
                for w in raw_wins[:20]:
                    win_list.append({
                        "title": self.sanitize_screen_text(w.get("title", "")),
                        "wm_class": self.sanitize_screen_text(w.get("wm_class", "")),
                        "active": bool(w.get("active", False)),
                    })
            except Exception as exc:
                err_txt = f"list_windows: {type(exc).__name__}: {exc}"
                logger.warning(f"[UbuntuAgent _observe] {err_txt}")
                observe_errors.append(err_txt)

        if screenshot is None and not skip_capture and self.gui and hasattr(self.gui, "capture_screenshot"):
            with _timed_phase(obs_timings, "capture"):
                try:
                    cap_kw = _filter_kwargs_for_callable(
                        self.gui.capture_screenshot,
                        {"include_cursor": True},
                    )
                    screenshot = self.gui.capture_screenshot(**cap_kw)
                except Exception as exc:
                    err_txt = f"capture_screenshot: {type(exc).__name__}: {exc}"
                    logger.warning(f"[UbuntuAgent _observe] {err_txt}")
                    observe_errors.append(err_txt)
                    screenshot = None

        if screenshot is not None:
            try:
                if self.spatial and hasattr(self.spatial, "compute_frame_dhash"):
                    screen_dhash = str(self.spatial.compute_frame_dhash(screenshot) or "")
                else:
                    screen_dhash = str(SpatialGroundingEngine._compute_dhash_str(screenshot) or "")
            except Exception as exc:
                err_txt = f"compute_frame_dhash: {type(exc).__name__}: {exc}"
                logger.warning(f"[UbuntuAgent _observe] {err_txt}")
                observe_errors.append(err_txt)
                screen_dhash = ""

        if self.spatial is None:
            observe_errors.append("no_spatial_engine")
        elif screenshot is not None:
            used_annotated = False
            if hasattr(self.spatial, "annotate_remote_screen"):
                t_sp0 = time.perf_counter()
                try:
                    ann = self.spatial.annotate_remote_screen(screenshot)
                    sp_elapsed = round((time.perf_counter() - t_sp0) * 1000.0, 2)
                    if isinstance(ann, dict):
                        mark_dict = dict(ann.get("mark_dict") or {})
                        som_image_b64 = str(ann.get("image_b64") or "")
                        catalog_text = str(ann.get("catalog_text") or "")
                        ann_ocr = ann.get("ocr_ms")
                        ann_som = ann.get("som_ms")
                        if isinstance(ann_ocr, (int, float)) and not isinstance(ann_ocr, bool):
                            obs_timings["ocr"] = round(float(ann_ocr), 2)
                        else:
                            obs_timings["ocr"] = sp_elapsed
                        if isinstance(ann_som, (int, float)) and not isinstance(ann_som, bool):
                            obs_timings["som"] = round(float(ann_som), 2)
                        ann_scale = ann.get("vision_scale")
                        if isinstance(ann_scale, (int, float)) and not isinstance(ann_scale, bool) and ann_scale > 0:
                            vision_scale = float(ann_scale)
                        raw_native_size = ann.get("native_size")
                        raw_vision_size = ann.get("vision_size")
                        for row in (ann.get("ocr_items") or [])[:50]:
                            if isinstance(row, dict):
                                txt = self.sanitize_screen_text(row.get("text", ""))
                                if txt:
                                    if len(ocr_items) < 35:
                                        ocr_items.append(txt)
                                    ocr_rows_with_coords.append({**row, "text": txt})
                            else:
                                txt = self.sanitize_screen_text(str(row))
                                if txt and len(ocr_items) < 35:
                                    ocr_items.append(txt)
                        used_annotated = True
                    else:
                        observe_errors.append("annotate_remote_screen returned non-dict")
                        used_annotated = True
                except Exception as exc:
                    err_txt = f"annotate_remote_screen: {type(exc).__name__}: {exc}"
                    logger.warning(f"[UbuntuAgent _observe] {err_txt}")
                    observe_errors.append(err_txt)
                    used_annotated = True

            if not used_annotated:
                raw_ocr_rows: List[Dict[str, Any]] = []
                if hasattr(self.spatial, "extract_screen_text_ocr"):
                    with _timed_phase(obs_timings, "ocr"):
                        try:
                            raw_ocr_rows = self.spatial.extract_screen_text_ocr(screenshot) or []
                            for row in raw_ocr_rows[:50]:
                                if isinstance(row, dict):
                                    txt = self.sanitize_screen_text(row.get("text", ""))
                                    if txt:
                                        if len(ocr_items) < 35:
                                            ocr_items.append(txt)
                                        ocr_rows_with_coords.append({**row, "text": txt})
                        except Exception as exc:
                            err_txt = f"extract_screen_text_ocr: {type(exc).__name__}: {exc}"
                            logger.warning(f"[UbuntuAgent _observe] {err_txt}")
                            observe_errors.append(err_txt)
                if hasattr(self.spatial, "capture_and_annotate"):
                    with _timed_phase(obs_timings, "som"):
                        try:
                            ca_kw = _filter_kwargs_for_callable(
                                self.spatial.capture_and_annotate,
                                {"mode": "som", "screenshot_img": screenshot, "ocr_items": raw_ocr_rows},
                            )
                            _, mark_dict = self.spatial.capture_and_annotate(**ca_kw)
                        except Exception as exc:
                            err_txt = f"capture_and_annotate: {type(exc).__name__}: {exc}"
                            logger.warning(f"[UbuntuAgent _observe] {err_txt}")
                            observe_errors.append(err_txt)

            if not catalog_text and mark_dict and hasattr(self.spatial, "format_marks_catalog"):
                try:
                    catalog_text = str(self.spatial.format_marks_catalog(mark_dict) or "")
                except Exception as exc:
                    err_txt = f"format_marks_catalog: {type(exc).__name__}: {exc}"
                    logger.warning(f"[UbuntuAgent _observe] {err_txt}")
                    observe_errors.append(err_txt)

        observe_error = "; ".join(observe_errors)

        cursor_pos = self._read_gui_cursor_pos()

        fallback_size = (0, 0)
        if screenshot is not None and hasattr(screenshot, "size"):
            try:
                sz = screenshot.size
                if isinstance(sz, (list, tuple)) and len(sz) == 2:
                    fallback_size = (int(sz[0]), int(sz[1]))
            except Exception:
                fallback_size = (0, 0)

        if isinstance(raw_native_size, (list, tuple)) and len(raw_native_size) == 2:
            native_size = (int(raw_native_size[0]), int(raw_native_size[1]))
        else:
            native_size = fallback_size

        if isinstance(raw_vision_size, (list, tuple)) and len(raw_vision_size) == 2:
            vision_size = (int(raw_vision_size[0]), int(raw_vision_size[1]))
        else:
            vision_size = fallback_size if fallback_size != (0, 0) else native_size

        return {
            "active_window": active_title,
            "windows": win_list,
            "screenshot": screenshot,
            "ocr_text": ocr_items,
            "ocr_items": ocr_rows_with_coords,
            "marks": mark_dict,
            "catalog_text": catalog_text,
            "som_image_b64": som_image_b64,
            "screen_dhash": screen_dhash,
            "vision_scale": float(vision_scale),
            "native_size": native_size,
            "vision_size": vision_size,
            "cursor_pos": cursor_pos,
            "observe_error": observe_error,
            "obs_timing": {
                "capture": obs_timings["capture"],
                "ocr": obs_timings["ocr"],
                "som": obs_timings["som"],
            },
        }

    def _read_gui_cursor_pos(self) -> Optional[Tuple[int, int]]:
        """Best-effort reads current cursor coordinates from `self.gui` for diff masking."""
        if not self.gui:
            return None
        ver_cache = getattr(self.gui, "_version_check_cache", None)
        cursor_missing = bool(
            getattr(self.gui, "_node_outdated", False)
            or (isinstance(ver_cache, dict) and "/cursor" in (ver_cache.get("missing_routes") or ()))
        )
        for attr in ("get_cursor", "get_mouse_position"):
            if attr == "get_mouse_position" and cursor_missing:
                continue
            fn = getattr(self.gui, attr, None)
            if not callable(fn):
                continue
            try:
                res = fn()
            except Exception:
                continue
            if isinstance(res, dict):
                cx = self._parse_coord(res.get("x") if res.get("x") is not None else res.get("cursor_x"))
                cy = self._parse_coord(res.get("y") if res.get("y") is not None else res.get("cursor_y"))
                if cx is not None and cy is not None:
                    return (cx, cy)
            elif isinstance(res, (list, tuple)) and len(res) >= 2:
                cx = self._parse_coord(res[0])
                cy = self._parse_coord(res[1])
                if cx is not None and cy is not None:
                    return (cx, cy)
        return None

    @staticmethod
    def _build_cursor_mask_boxes(
        before_obs: Dict[str, Any],
        after_obs: Dict[str, Any],
        node_cursor: Optional[Dict[str, int]] = None,
        radius: int = 24,
    ) -> List[Tuple[int, int, int, int]]:
        """Builds pixel mask boxes around before/after pointer positions for cursor-agnostic diffs."""
        pts: List[Tuple[int, int]] = []
        for cand in (
            before_obs.get("cursor_pos") if isinstance(before_obs, dict) else None,
            after_obs.get("cursor_pos") if isinstance(after_obs, dict) else None,
        ):
            if isinstance(cand, (list, tuple)) and len(cand) >= 2:
                try:
                    pts.append((int(cand[0]), int(cand[1])))
                except (TypeError, ValueError):
                    pass
        if isinstance(node_cursor, dict) and node_cursor.get("x") is not None and node_cursor.get("y") is not None:
            try:
                pts.append((int(node_cursor["x"]), int(node_cursor["y"])))
            except (TypeError, ValueError):
                pass
        boxes: List[Tuple[int, int, int, int]] = []
        seen: set = set()
        r = max(4, int(radius))
        for cx, cy in pts:
            key = (cx, cy)
            if key in seen:
                continue
            seen.add(key)
            boxes.append((max(0, cx - r), max(0, cy - r), r * 2, r * 2))
        return boxes

    @staticmethod
    def _build_action_sig(
        act: str,
        args: Dict[str, Any],
        target_label: str = "",
        resolved_x: Optional[int] = None,
        resolved_y: Optional[int] = None,
    ) -> Tuple[str, str]:
        """Normalizes `(action_group, target_descriptor)` for rolling 6-action loop detection."""
        a = str(act or "").strip().lower()
        act_group = "click" if a in ("click", "click_mark", "double_click", "right_click") else a
        lbl = str(target_label or (args.get("target_label") if isinstance(args, dict) else "") or "").strip().lower()
        if lbl:
            tgt = f"lbl:{lbl[:48]}"
        elif isinstance(args, dict) and args.get("mark_id") is not None:
            tgt = f"mark:{args.get('mark_id')}"
        elif resolved_x is not None and resolved_y is not None:
            tgt = f"xy:{int(resolved_x) // 16},{int(resolved_y) // 16}"
        elif a in ("press_key", "hotkey") and isinstance(args, dict):
            val = args.get("key") if a == "press_key" else args.get("keys")
            tgt = f"key:{str(val).lower()[:32]}"
        elif a == "scroll" and isinstance(args, dict):
            tgt = f"scroll:{args.get('clicks', 0)}"
        elif a == "launch_app" and isinstance(args, dict):
            tgt = f"app:{str(args.get('app') or '').lower()[:32]}"
        elif a == "open_url" and isinstance(args, dict):
            tgt = f"url:{str(args.get('url') or '').lower()[:48]}"
        else:
            tgt = act_group
        return (act_group, tgt)

    @staticmethod
    def _detect_action_loop(recent_sigs: List[Tuple[str, str]]) -> Optional[str]:
        """
        Inspects the rolling window (last 6 actions) and returns:
          - `'action_cycle'` if a 2-action or 3-action sequence repeats twice consecutively,
          - `'repeated_target'` if the same `(action_group, target)` or pointer target repeats 3+ times,
          - or `None`.
        """
        sigs = [s for s in recent_sigs[-6:] if s and s[0] != "wait"]
        if len(sigs) >= 6 and sigs[-6:-3] == sigs[-3:]:
            return "action_cycle"
        if len(sigs) >= 4 and sigs[-4:-2] == sigs[-2:]:
            return "action_cycle"
        counts: Dict[Tuple[str, str], int] = {}
        ptr_targets: Dict[str, int] = {}
        for ag, tgt in sigs:
            counts[(ag, tgt)] = counts.get((ag, tgt), 0) + 1
            if counts[(ag, tgt)] >= 3:
                return "repeated_target"
            if ag in ("click", "hover", "move", "drag") and tgt:
                ptr_targets[tgt] = ptr_targets.get(tgt, 0) + 1
                if ptr_targets[tgt] >= 3:
                    return "repeated_target"
        return None

    def _pause_for_needs_help(
        self,
        *,
        jid: str,
        step_num: int,
        st: _JobControlState,
        help_msg: str,
        reason: str = "",
        detail: str = "",
        window_title: str = "",
        step_timing: Optional[Dict[str, Any]] = None,
        eff_train_mode: bool = False,
        on_step_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> bool:
        """Transitions job into PAUSED (`needs_help`), logs step & audit, and waits for resume/cancel."""
        step_rec = {
            "step": step_num,
            "action": "needs_help",
            "args": {},
            "thought": help_msg,
            "tier": "green",
            "risk_tier": "green",
            "status": "paused",
            "summary": help_msg,
            "result": {"status": "needs_help", "summary": help_msg, "reason": reason},
            "plan_failure_reason": reason,
            "plan_failure_detail": detail,
            "observe_error": "",
            "mark_id": None,
            "target_label": "",
            "element_type": "",
            "window_title": window_title,
            "coord_source": "",
            "resolved_x": None,
            "resolved_y": None,
            "node_cursor": None,
            "pointer_mismatch": False,
            "verification": "skipped",
            "screen_changed": False,
            "dhash_distance": 0,
            "change_ratio": 0.0,
            "retry_reason": help_msg,
            "reflection": help_msg,
            "repair_attempted": False,
            "train_mode": eff_train_mode,
            "max_steps": st.max_steps,
            "timing": copy.deepcopy(step_timing or {}),
            "timestamp": _utc_now_iso(),
        }
        st.steps.append(step_rec)
        with st.cond:
            st.paused = True
            st.status = JobStatus.PAUSED.value
            st.summary = help_msg
        if self.gui and hasattr(self.gui, "release_all_inputs"):
            try:
                self.gui.release_all_inputs()
            except Exception:
                pass
        self._sync_task_client(st)
        self._write_audit(self._build_step_audit_entry(
            job_id=jid,
            step=step_num,
            action="needs_help",
            args={},
            risk_tier="green",
            status="paused",
            verification="skipped",
            timing=step_timing or {},
            plan_failure_reason=reason,
            plan_failure_detail=detail,
        ))
        help_audit: Dict[str, Any] = {
            "event": "needs_help",
            "job_id": jid,
            "step": step_num,
            "summary": help_msg,
        }
        if reason:
            help_audit["reason"] = reason
            help_audit["plan_failure_reason"] = reason
        self._write_audit(help_audit)
        if on_step_callback:
            try:
                on_step_callback(jid, copy.deepcopy(step_rec))
            except Exception:
                pass
        return self._wait_while_paused(st)

    def _capture_settled(
        self,
        timeout: float = 1.5,
        interval: float = 0.25,
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> Optional[Any]:
        """
        Polls `capture_screenshot()` every `interval` up to `timeout` until consecutive frames
        settle (`compute_screen_diff(prev, curr)["change_ratio"] < 0.002`).
        Returns `None` immediately without sleeping if the initial capture returns `None`.
        """
        if not self.gui or not hasattr(self.gui, "capture_screenshot"):
            return None
        cap_kw = _filter_kwargs_for_callable(
            self.gui.capture_screenshot,
            {"include_cursor": True},
        )
        try:
            prev = self.gui.capture_screenshot(**cap_kw)
        except Exception:
            return None
        if prev is None:
            return None

        deadline = time.monotonic() + max(0.0, float(timeout))
        poll_interval = max(0.01, float(interval))
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return prev
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            wait_for = min(poll_interval, remaining)
            if cancel_event is not None:
                if cancel_event.wait(timeout=wait_for):
                    return prev
            else:
                time.sleep(wait_for)
            try:
                curr = self.gui.capture_screenshot(**cap_kw)
            except Exception:
                return prev
            if curr is None:
                return prev
            try:
                diff = compute_screen_diff(prev, curr)
                if float(diff.get("change_ratio", 1.0)) < 0.002:
                    return curr
            except Exception:
                return curr
            prev = curr
        return prev

    def _capture_post_action_state(self, before_obs: Dict[str, Any]) -> Dict[str, Any]:
        """Captures post-action frame, active window, OCR snapshot, and perceptual screen diff."""
        after_win = ""
        after_img = None
        after_ocr: List[str] = []

        if self.gui:
            if hasattr(self.gui, "get_active_window_title"):
                try:
                    after_win = self.sanitize_screen_text(self.gui.get_active_window_title() or "")
                except Exception:
                    pass
            if hasattr(self.gui, "capture_screenshot"):
                try:
                    after_img = self.gui.capture_screenshot()
                except Exception:
                    pass

        before_img = before_obs.get("screenshot")
        diff: Dict[str, Any] = {
            "changed": False,
            "score": 0.0,
            "change_ratio": 0.0,
            "mean_abs_diff": 0.0,
            "max_tile_diff": 0.0,
            "dhash_distance": 0,
            "identical_frames": True,
        }
        if before_img is not None and after_img is not None:
            try:
                diff = compute_screen_diff(before_img, after_img)
            except Exception:
                pass

        if self.spatial and after_img is not None and hasattr(self.spatial, "extract_screen_text_ocr"):
            try:
                for row in (self.spatial.extract_screen_text_ocr(after_img) or [])[:35]:
                    txt = self.sanitize_screen_text(row.get("text", ""))
                    if txt:
                        after_ocr.append(txt)
            except Exception:
                pass

        return {
            "active_window": after_win,
            "screenshot": after_img,
            "ocr_text": after_ocr,
            "diff": diff,
        }

    @staticmethod
    def _resolve_target_label_and_key(act: str, args: Dict[str, Any], obs: Dict[str, Any]) -> Tuple[Optional[int], str, str]:
        marks = obs.get("marks") if isinstance(obs.get("marks"), dict) else {}
        mark_id: Optional[int] = None
        target_label = str(args.get("target_label") or "").strip()
        target_key = ""

        raw_mid = args.get("mark_id")
        if "mark_id" in args and raw_mid is not None and not isinstance(raw_mid, bool):
            try:
                mark_id = int(raw_mid)
                target_key = f"mark:{mark_id}"
                if mark_id in marks and isinstance(marks[mark_id], dict) and not target_label:
                    target_label = str(marks[mark_id].get("name") or "").strip()
            except (ValueError, TypeError):
                mark_id = None
        elif (
            args.get("x") is not None
            and args.get("y") is not None
            and not isinstance(args.get("x"), bool)
            and not isinstance(args.get("y"), bool)
        ):
            try:
                px = int(round(float(args["x"])))
                py = int(round(float(args["y"])))
                target_key = f"xy:{px // 12},{py // 12}"
                if not target_label and marks:
                    for mid, mdata in marks.items():
                        if not isinstance(mdata, dict):
                            continue
                        raw_bbox = mdata.get("bbox")
                        if not (isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4):
                            continue
                        try:
                            bx, by, bw, bh = (
                                int(raw_bbox[0]),
                                int(raw_bbox[1]),
                                int(raw_bbox[2]),
                                int(raw_bbox[3]),
                            )
                        except (TypeError, ValueError):
                            continue
                        if bx <= px <= (bx + bw) and by <= py <= (by + bh):
                            mark_id = int(mid)
                            target_label = str(mdata.get("name") or "").strip()
                            break
            except (ValueError, TypeError, OverflowError):
                pass
        elif act == "press_key":
            target_key = f"key:{str(args.get('key') or '').lower().strip()}"
        elif act in ("type_text", "paste_text"):
            target_key = f"text:{str(args.get('text') or '')[:32]}"

        return mark_id, target_label, target_key

    @staticmethod
    def _resolve_element_type(mark_id: Optional[int], args: Dict[str, Any], obs: Dict[str, Any]) -> str:
        marks = obs.get("marks") if isinstance(obs.get("marks"), dict) else {}
        if mark_id is not None and mark_id in marks:
            mtype = str(marks[mark_id].get("type") or "").strip()
            if mtype:
                return mtype
        return str(args.get("element_type") or args.get("target_type") or "").strip()

    def _record_recalled_skill_failures(self, st: _JobControlState) -> None:
        if st.skill_decay_recorded:
            return
        st.skill_decay_recorded = True
        if not self.skill_memory or not hasattr(self.skill_memory, "record_attempt"):
            return
        for sk in st.matched_skills or []:
            if not isinstance(sk, dict):
                continue
            slug = str(sk.get("slug") or "").strip()
            if not slug:
                continue
            try:
                self.skill_memory.record_attempt(
                    slug,
                    success=False,
                    failure_lessons=list(st.failure_lessons),
                )
            except Exception:
                pass

    def _verify_done_post_condition(
        self,
        goal: str,
        obs: Dict[str, Any],
        st: _JobControlState,
        plan: Dict[str, Any],
        post_condition: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, str]:
        """
        Verifies whether a `"done"` action has concrete post-condition evidence.
        Returns `(status_tag, reason)` where `status_tag` in `{"verified", "unverified", "failed"}`.
        """
        goal_clean = str(goal or "").strip()
        goal_low = goal_clean.lower()
        active_win = str(obs.get("active_window") or "").strip()
        active_win_low = active_win.lower()
        obs_windows = [w for w in (obs.get("windows") or []) if isinstance(w, dict)]
        active_win_candidates: List[str] = []
        if active_win_low:
            active_win_candidates.append(active_win_low)
        for w in obs_windows:
            if w.get("active") or not active_win_low:
                active_win_candidates.append(f"{w.get('title', '')} {w.get('wm_class', '')}".lower())
        active_win_blob = " ".join(active_win_candidates).strip()
        ocr_list = [str(x).strip() for x in (obs.get("ocr_text") or []) if str(x).strip()]
        ocr_blob = " ".join(ocr_list).lower()
        obs_url = str(obs.get("url") or "").strip().lower()

        # 1. Explicit post_condition contract
        if isinstance(post_condition, dict) and post_condition:
            checked_any = False
            exp_title = str(post_condition.get("expected_title") or post_condition.get("window_title") or "").strip().lower()
            if exp_title:
                checked_any = True
                if exp_title not in active_win_blob:
                    return (
                        "failed",
                        f"Expected window title '{exp_title}' not active (got '{active_win or 'none'}')",
                    )

            exp_url = str(post_condition.get("url_contains") or "").strip().lower()
            if exp_url:
                checked_any = True
                if exp_url not in obs_url and exp_url not in active_win_blob and exp_url not in ocr_blob:
                    return (
                        "failed",
                        f"Expected URL containing '{exp_url}' not observed in window or OCR",
                    )

            has_expected_ocr = post_condition.get("expected_ocr") is not None
            has_expected_screen = post_condition.get("expected_screen_text") is not None
            if has_expected_ocr or has_expected_screen:
                raw_expected = (
                    post_condition.get("expected_ocr")
                    if has_expected_ocr
                    else post_condition.get("expected_screen_text")
                )
                needles: List[str] = []
                if isinstance(raw_expected, str):
                    if raw_expected.strip():
                        needles.append(raw_expected.strip().lower())
                elif isinstance(raw_expected, (list, tuple, set)):
                    needles = [str(x).strip().lower() for x in raw_expected if str(x).strip()]
                if needles:
                    checked_any = True
                    target_blob = ocr_blob if has_expected_ocr else f"{ocr_blob} {active_win_blob}".strip()
                    for needle in needles:
                        if needle not in target_blob:
                            return (
                                "failed",
                                f"Expected screen text '{needle}' not found in observation",
                            )

            if checked_any:
                return "verified", "Explicit post-condition satisfied"

        # 2. Messaging goal check
        msg_intent = self.parse_messaging_goal(goal_clean)
        if msg_intent is not None:
            send_ok = any(
                s.get("action") == "send_message" and s.get("status") == "success"
                for s in st.steps
            )
            paste_or_type_indices = [
                i
                for i, s in enumerate(st.steps)
                if s.get("action") in ("paste_text", "type_text") and s.get("status") == "success"
            ]
            enter_after_paste = bool(paste_or_type_indices) and any(
                s.get("action") == "press_key"
                and s.get("status") == "success"
                and str((s.get("args") or {}).get("key") or "").lower() in ("enter", "return")
                and i > min(paste_or_type_indices)
                for i, s in enumerate(st.steps)
            )
            if send_ok or enter_after_paste:
                return "verified", f"Messaging send succeeded for {msg_intent.get('app', 'messaging app')}"
            return "failed", f"Messaging goal '{msg_intent.get('app', '')}' finished without a successful send step"

        # 3. Known app / domain / URL check
        mentioned_domains = re.findall(
            r"(?:https?://)?(?:www\.)?([a-z0-9-]+(?:\.[a-z]{2,})+)",
            goal_low,
        )
        mentioned_apps = [
            app
            for app in _KNOWN_POST_CONDITION_APPS
            if re.search(rf"\b{re.escape(app)}\b", goal_low)
        ]

        if mentioned_apps or mentioned_domains:
            missing_targets: List[str] = []
            for dom in mentioned_domains:
                dom_base = dom.split(".")[0]
                if not (
                    dom in obs_url
                    or dom in active_win_blob
                    or dom in ocr_blob
                    or (len(dom_base) >= 3 and (dom_base in active_win_blob or dom_base in ocr_blob))
                ):
                    missing_targets.append(dom)

            for app in mentioned_apps:
                aliases = _KNOWN_POST_CONDITION_APPS.get(app, (app,))
                if not any(alias in active_win_blob or alias in ocr_blob for alias in aliases):
                    missing_targets.append(app)

            if missing_targets:
                return (
                    "failed",
                    f"Target app/domain ({', '.join(missing_targets)}) not observed in active window or OCR",
                )

            m_search = re.search(
                r"\bsearch(?:\s+for)?\s+['\"]?([^'\"]+?)['\"]?(?:\s+and\s+(?:click|open|play|select|watch)\b|[\.\?!]*$)",
                goal_clean,
                re.IGNORECASE,
            )
            if m_search:
                search_tokens = [
                    tok
                    for tok in re.findall(r"[a-z0-9]{2,}", m_search.group(1).lower())
                    if tok not in _POST_COND_STOPWORDS
                ]
                if search_tokens:
                    ocr_or_win_hit = any(
                        tok in ocr_blob or tok in active_win_blob for tok in search_tokens
                    )
                    typed_step_ok = any(
                        s.get("action") in ("type_text", "paste_text") and s.get("status") == "success"
                        for s in st.steps
                    )
                    if not (ocr_or_win_hit or typed_step_ok):
                        return (
                            "failed",
                            f"Search query ({', '.join(search_tokens)}) not confirmed in OCR or typed steps",
                        )

            return "verified", "Target app/domain confirmed in observation"

        # 4. Generic goal check
        goal_tokens = [
            tok
            for tok in re.findall(r"[a-z0-9]{2,}", goal_low)
            if tok not in _POST_COND_STOPWORDS
        ]
        if goal_tokens and any(tok in ocr_blob or tok in active_win_blob for tok in goal_tokens):
            return "verified", "Goal keywords observed in window or OCR text"

        has_verified_ui_step = any(
            s.get("status") == "success"
            and s.get("verification") == "verified"
            and s.get("action") not in ("wait", "done", "needs_help")
            for s in st.steps
        )
        has_concrete_screen_evidence = obs.get("screenshot") is not None and (
            bool(ocr_list)
            or (bool(active_win_low) and active_win_low not in ("desktop", "ubuntu desktop", "xfdesktop"))
            or any(s.get("screen_changed") for s in st.steps)
        )
        if has_verified_ui_step and has_concrete_screen_evidence:
            return "verified", "Verified UI action succeeded with concrete screen/window evidence"

        return "unverified", "Insufficient screen or window evidence to verify completion"

    @classmethod
    def _is_panel_or_chrome_mark(
        cls,
        cand: Dict[str, Any],
        goal: str,
        *,
        screen_h: int = 720,
    ) -> bool:
        """
        Returns True if `cand` belongs to desktop/panel/taskbar/window chrome
        (e.g., top panel y < 40, dock, Applications menu, Close/Minimize)
        unless the goal explicitly mentions that label.
        """
        if not isinstance(cand, dict):
            return False
        name = str(cand.get("name") or "").strip().lower()
        mtype = str(cand.get("type") or "").strip().lower()
        goal_low = str(goal or "").strip().lower()

        if name and len(name) >= 3 and re.search(rf"\b{re.escape(name)}\b", goal_low):
            return False
        if mtype in ("dock", "panel", "titlebar", "desktop_icon"):
            return True
        if name in _CHROME_PANEL_LABELS or any(
            name == lbl or name.startswith(f"{lbl} ") or name.endswith(f" {lbl}")
            for lbl in _CHROME_PANEL_LABELS
        ):
            return True

        _cx, cy = cls._extract_entry_center(cand)
        if cy is not None:
            if cy < 40:
                return True
            if screen_h and screen_h >= 200 and cy > (screen_h - 44):
                return True
        return False

    def _maybe_repair_repeated_failure(
        self,
        plan: Dict[str, Any],
        obs: Dict[str, Any],
        st: _JobControlState,
    ) -> Tuple[Dict[str, Any], bool]:
        """
        Detects when the planner repeats an identical action+target on an unchanged
        screen that already produced `no_change` or `error`, excludes top-panel/chrome/menu
        decoys, picks the nearest similar alternative mark if available, or blacklists the
        target and returns a `"replan"` step.
        """
        act = str(plan.get("action") or "").strip().lower()
        args = dict(plan.get("args") or {}) if isinstance(plan.get("args"), dict) else {}
        if act not in ("click", "click_mark", "double_click", "right_click", "hover"):
            return plan, False

        dhash = str(obs.get("screen_dhash") or "")
        if not dhash:
            return plan, False

        mark_id, target_label, target_key = self._resolve_target_label_and_key(act, args, obs)
        if not target_key:
            return plan, False

        repeated = any(
            fa.get("screen_dhash") == dhash and fa.get("action") == act and fa.get("target_key") == target_key
            for fa in st.failed_attempts
        )
        if not repeated:
            return plan, False

        marks = obs.get("marks") if isinstance(obs.get("marks"), dict) else {}

        def _with_plan_meta(repaired: Dict[str, Any]) -> Dict[str, Any]:
            for meta_k in ("load_duration_ms", "total_duration_ms", "model_used", "plan_timing"):
                if meta_k in plan:
                    repaired[meta_k] = plan[meta_k]
            return repaired

        # 1. If a foreign modal/popup took window focus vs previous verified step, try dismissing with Ctrl+W
        prev_wins = [h.get("active_window") for h in st.steps if h.get("status") == "success" and h.get("active_window")]
        cur_win = str(obs.get("active_window") or "").strip()
        if prev_wins and cur_win and cur_win != prev_wins[-1] and any(k in cur_win.lower() for k in ("popup", "untitled", "ad", "sign in", "consent")):
            return (
                _with_plan_meta({
                    "thought": f"Closing unexpected popup window '{cur_win}' after repeated failure.",
                    "action": "hotkey",
                    "args": {"keys": ["ctrl", "w"]},
                    "repair_target": {"window": cur_win},
                    "repair_reason": "dismiss_foreign_popup",
                }),
                True,
            )

        # Original coordinates (used for proximity ranking)
        orig_x: Optional[int] = None
        orig_y: Optional[int] = None
        if mark_id is not None and mark_id in marks and isinstance(marks[mark_id], dict):
            orig_x, orig_y = self._extract_entry_center(marks[mark_id])
        elif args.get("x") is not None and args.get("y") is not None:
            orig_x = self._parse_coord(args.get("x"))
            orig_y = self._parse_coord(args.get("y"))

        native_sz = obs.get("native_size") if isinstance(obs.get("native_size"), (list, tuple)) and len(obs.get("native_size")) == 2 else (1280, 720)
        screen_h = int(native_sz[1] or 720) if isinstance(native_sz[1], (int, float)) else 720

        # 2. Choose nearest non-panel/non-chrome alternative mark by distance + label similarity
        if marks:
            tried_marks = {
                fa.get("target_key")
                for fa in st.failed_attempts
                if fa.get("screen_dhash") == dhash
            }
            orig_type = str(marks.get(mark_id, {}).get("type") or "") if (mark_id is not None and mark_id in marks) else ""
            orig_tokens = {w for w in re.findall(r"[a-z0-9]{2,}", target_label.lower())}
            best_alt: Optional[Tuple[float, int, Dict[str, Any], int, float]] = None
            for cand_id, cand in marks.items():
                if not isinstance(cand, dict):
                    continue
                if mark_id is not None and int(cand_id) == int(mark_id):
                    continue
                if f"mark:{cand_id}" in tried_marks:
                    continue
                if self._is_panel_or_chrome_mark(cand, st.goal, screen_h=screen_h):
                    continue
                c_name = str(cand.get("name") or "").lower()
                c_tokens = {w for w in re.findall(r"[a-z0-9]{2,}", c_name)}
                shared = len(orig_tokens & c_tokens)
                cx_c, cy_c = self._extract_entry_center(cand)
                if orig_x is not None and orig_y is not None and cx_c is not None and cy_c is not None:
                    dist = math.hypot(float(cx_c - orig_x), float(cy_c - orig_y))
                else:
                    dist = 9999.0
                if shared == 0 and dist > 220.0:
                    continue
                score = (shared * 100.0) - (dist * 0.25)
                if orig_type and cand.get("type") == orig_type:
                    score += 20.0
                if best_alt is None or score > best_alt[0]:
                    best_alt = (score, int(cand_id), cand, shared, dist)
            if best_alt is not None:
                _, alt_id, alt_data, alt_shared, alt_dist = best_alt
                ax, ay = self._extract_entry_center(alt_data)
                return (
                    _with_plan_meta({
                        "thought": f"Retrying nearby/similar SoM element [{alt_id}] '{alt_data.get('name', '')}' after '{target_label}' had no change.",
                        "action": "click_mark",
                        "args": {"mark_id": alt_id},
                        "repair_target": {
                            "mark_id": alt_id,
                            "label": str(alt_data.get("name") or ""),
                            "x": ax,
                            "y": ay,
                        },
                        "repair_reason": f"nearest_similar_mark(shared={alt_shared}, dist={alt_dist:.0f}px)",
                    }),
                    True,
                )

        # 3. For single-target/raw-coordinate failures with no alternate marks, try one slight coordinate offset
        if len(marks) <= 1 and orig_x is not None and orig_y is not None:
            offset_key = f"xy:{(orig_x + 18) // 12},{(orig_y + 8) // 12}"
            if not any(fa.get("screen_dhash") == dhash and fa.get("target_key") == offset_key for fa in st.failed_attempts):
                return (
                    _with_plan_meta({
                        "thought": f"Trying slight cursor offset ({orig_x + 18}, {orig_y + 8}) after no change at ({orig_x}, {orig_y}).",
                        "action": "click",
                        "args": {
                            "x": orig_x + 18,
                            "y": orig_y + 8,
                            "coord_space": "native",
                            "move_duration": 0.25,
                            "hover_delay": 0.1,
                        },
                        "repair_target": {"x": orig_x + 18, "y": orig_y + 8},
                        "repair_reason": "slight_coordinate_offset",
                    }),
                    True,
                )

        # 4. No safe alternative mark: blacklist this target on this screen state and re-plan cleanly
        blacklist_entry = {
            "screen_dhash": dhash,
            "action": act,
            "target_key": target_key,
            "target_label": target_label,
            "reason": "repair_blacklisted",
        }
        if not any(
            fa.get("screen_dhash") == dhash and fa.get("target_key") == target_key and fa.get("reason") == "repair_blacklisted"
            for fa in st.failed_attempts
        ):
            st.failed_attempts.append(blacklist_entry)
        bl_note = f"failed target '{target_label or target_key}' blacklisted on this screen; choose a different element or strategy"
        with st.cond:
            st.steering_queue.append(bl_note)
        if bl_note not in st.failure_lessons:
            st.failure_lessons.append(bl_note)
        return (
            _with_plan_meta({
                "thought": f"Blacklisting repeated failing target '{target_label or target_key}' and re-planning.",
                "action": "replan",
                "args": {},
                "repair_target": None,
                "repair_reason": "blacklisted_no_safe_alternative",
            }),
            True,
        )

    def _build_heuristic_plan(self, goal: str, step_idx: int, history: List[Dict[str, Any]], obs: Dict[str, Any]) -> Dict[str, Any]:
        """
        Deterministic multi-step fast-path planner strictly for structured messaging workflows
        (Discord / WhatsApp) parsed via `parse_messaging_goal`. Any non-messaging goal returns
        `needs_help` instead of guessing or fabricating `done`.
        """
        done_actions = [h.get("action") for h in history if h.get("status") == "success"]
        msg_intent = self.parse_messaging_goal(goal)

        if msg_intent:
            app = msg_intent["app"]
            rec = msg_intent["recipient"]
            text = msg_intent["text"]
            if "launch_app" not in done_actions:
                return {
                    "thought": f"Launch or focus {app.title()} on Ubuntu.",
                    "action": "launch_app",
                    "args": {"app": app, "focus_if_running": True},
                }
            if rec and "focus_contact" not in [h.get("tag") for h in history if h.get("status") == "success"]:
                if app == "discord":
                    return {
                        "thought": f"Open Discord Quick Switcher and jump to '{rec}'.",
                        "action": "hotkey",
                        "tag": "focus_contact",
                        "args": {"keys": ["ctrl", "k"], "follow_text": rec, "follow_enter": True},
                    }
                return {
                    "thought": f"Search for contact '{rec}' in WhatsApp.",
                    "action": "hotkey",
                    "tag": "focus_contact",
                    "args": {"keys": ["ctrl", "alt", "slash"], "follow_text": rec, "follow_enter": True},
                }
            if "send_message" not in done_actions:
                return {
                    "thought": f"Send message '{text}' to {rec or 'active chat'} in {app.title()}.",
                    "action": "send_message",
                    "args": {"app": app, "recipient": rec or "active chat", "text": text},
                }
            return {
                "thought": f"Message sent via {app.title()}.",
                "action": "done",
                "summary": f"Opened {app.title()} on Ubuntu and sent \"{text}\" to {rec or 'the active chat'}.",
            }

        return {
            "action": "needs_help",
            "summary": "Planner unavailable or returned invalid output",
        }

    def _parse_goal_subgoals(self, goal: str) -> List[Dict[str, Any]]:
        """Parses a natural-language goal into ordered deterministic sub-goals."""
        clean = str(goal or "").strip()
        if not clean or self.parse_messaging_goal(clean) is not None:
            return []

        subgoals: List[Dict[str, Any]] = []
        seen_ids: set = set()

        def _add_subgoal(sg_id: str, kind: str, target: str, label: str, **extra: Any) -> None:
            if not target or sg_id in seen_ids:
                return
            seen_ids.add(sg_id)
            item: Dict[str, Any] = {
                "id": sg_id,
                "kind": kind,
                "target": target,
                "label": label,
                "satisfied": False,
            }
            item.update(extra)
            subgoals.append(item)

        clauses = re.split(r"(?:\s*[,;]\s*|\s+\bthen\b\s+|\s+\band\b\s+)", clean, flags=re.IGNORECASE)
        for raw_clause in clauses:
            clause = re.sub(r"[\.\?!]+$", "", str(raw_clause or "").strip())
            if not clause:
                continue

            # Ignore "go inside the [site] search box" focus steps (extract site if present)
            m_box = re.match(
                r"^(?:please\s+)?(?:go\s+inside|go\s+into|focus|select|click(?:\s+(?:inside|into|in|on))?)\s+(?:the\s+)?(?:([a-z0-9.-]+)\s+)?search\s*(?:box|bar|field|input)$",
                clause,
                re.IGNORECASE,
            )
            if m_box:
                box_site = str(m_box.group(1) or "").strip().lower()
                if box_site and (box_site in _KNOWNSITE_KEYWORDS or "." in box_site):
                    _add_subgoal(f"nav:{box_site}", "navigate", box_site, f"Open/visit {box_site}")
                continue

            m_open = re.match(
                r"^(?:please\s+)?(?:open|launch|start)\s+(?:up\s+)?(?:the\s+)?(?:app\s+)?(.+)$",
                clause,
                re.IGNORECASE,
            )
            if m_open:
                raw_tgt = m_open.group(1).strip().strip("'\"")
                low_tgt = raw_tgt.lower()
                if re.search(r"\b(?:web\s+browser|internet\s+browser|browser)\b", low_tgt):
                    _add_subgoal("open:browser", "open_app", "browser", f"Open browser ({raw_tgt})", aliases=list(_BROWSER_WINDOW_ALIASES))
                elif re.match(r"^(?:https?://)?(?:www\.)?[a-z0-9-]+\.[a-z]{2,}", low_tgt):
                    dom = re.sub(r"^https?://(?:www\.)?", "", low_tgt).split("/")[0]
                    _add_subgoal(f"nav:{dom}", "navigate", dom, f"Navigate to {dom}")
                elif low_tgt in _KNOWNSITE_KEYWORDS and low_tgt not in ("google",):
                    _add_subgoal(f"nav:{low_tgt}", "navigate", low_tgt, f"Open/visit {raw_tgt}")
                else:
                    aliases = list(_KNOWN_POST_CONDITION_APPS.get(low_tgt, (low_tgt,)))
                    tokens = [t for t in re.findall(r"[a-z0-9]{2,}", low_tgt) if t not in ("the", "app", "my")]
                    _add_subgoal(f"open:{low_tgt}", "open_app", low_tgt, f"Open {raw_tgt}", aliases=aliases, tokens=tokens)
                continue

            m_click = re.match(
                r"^(?:please\s+)?click(?:\s+on)?\s+(?:the\s+)?['\"]?(.+?)['\"]?$",
                clause,
                re.IGNORECASE,
            )
            if m_click:
                raw_tgt = m_click.group(1).strip().strip("'\"")
                low_tgt = raw_tgt.lower()
                if re.search(r"\b(?:web\s+browser|internet\s+browser|browser)\b", low_tgt):
                    _add_subgoal("open:browser", "open_app", "browser", f"Open browser ({raw_tgt})", aliases=list(_BROWSER_WINDOW_ALIASES))
                elif re.match(r"^(?:https?://)?(?:www\.)?[a-z0-9-]+\.[a-z]{2,}", low_tgt):
                    dom = re.sub(r"^https?://(?:www\.)?", "", low_tgt).split("/")[0]
                    _add_subgoal(f"nav:{dom}", "navigate", dom, f"Navigate to {dom}")
                elif low_tgt in _KNOWNSITE_KEYWORDS:
                    _add_subgoal(f"nav:{low_tgt}", "navigate", low_tgt, f"Click/open {raw_tgt}")
                else:
                    tokens = [t for t in re.findall(r"[a-z0-9]{2,}", low_tgt) if t not in ("the", "this", "that", "button", "link", "icon", "tab")]
                    _add_subgoal(f"click:{low_tgt}", "click_target", low_tgt, f"Click {raw_tgt}", tokens=tokens)
                continue

            m_play = re.match(
                r"^(?:please\s+)?play\s+(?:the\s+)?['\"]?(.+?)['\"]?$",
                clause,
                re.IGNORECASE,
            )
            if m_play:
                raw_tgt = m_play.group(1).strip().strip("'\"")
                low_tgt = raw_tgt.lower()
                tokens = [t for t in re.findall(r"[a-z0-9]{2,}", low_tgt) if t not in ("the", "this", "video", "song", "track", "music")]
                _add_subgoal(f"play:{low_tgt}", "play", low_tgt, f"Play {raw_tgt}", tokens=tokens)
                continue

            m_nav = re.match(
                r"^(?:go\s+to|visit|navigate\s+to|browse\s+to|load)\s+['\"]?(.+?)['\"]?$",
                clause,
                re.IGNORECASE,
            )
            if m_nav:
                raw_tgt = m_nav.group(1).strip().strip("'\"")
                low_tgt = re.sub(r"^https?://(?:www\.)?", "", raw_tgt.lower()).split("/")[0]
                _add_subgoal(f"nav:{low_tgt}", "navigate", low_tgt, f"Go to {raw_tgt}")
                continue

            m_search = re.match(
                r"^(?:search(?:\s+for)?|find|look\s+up)\s+['\"]?(.+?)['\"]?$",
                clause,
                re.IGNORECASE,
            )
            if m_search:
                raw_term = m_search.group(1).strip().strip("'\"")
                m_site_for = re.match(r"^([a-z0-9.-]+)\s+for\s+(.+)$", raw_term, re.IGNORECASE)
                if m_site_for and (m_site_for.group(1).lower() in _KNOWNSITE_KEYWORDS or "." in m_site_for.group(1)):
                    site_tok = m_site_for.group(1).lower()
                    query_tok = m_site_for.group(2).strip()
                    _add_subgoal(f"nav:{site_tok}", "navigate", site_tok, f"Open {site_tok}")
                    _add_subgoal(f"search:{query_tok.lower()}", "search", query_tok.lower(), f"Search '{query_tok}'")
                else:
                    _add_subgoal(f"search:{raw_term.lower()}", "search", raw_term.lower(), f"Search '{raw_term}'")
                continue

            clause_tokens = [
                t for t in re.findall(r"[a-z0-9]{2,}", clause.lower())
                if t not in ("the", "and", "then", "please", "on", "in", "to", "for", "with")
            ]
            if clause_tokens:
                _add_subgoal(
                    f"task:{clause.lower()[:40]}",
                    "action_clause",
                    clause.lower(),
                    clause,
                )

        # Also extract explicit domains in the full goal if not yet captured
        for dom in re.findall(r"(?:https?://)?(?:www\.)?([a-z0-9-]+\.[a-z]{2,})", clean.lower()):
            if not any(sg["target"] == dom or sg["target"].split(".")[0] == dom.split(".")[0] for sg in subgoals):
                _add_subgoal(f"nav:{dom}", "navigate", dom, f"Visit {dom}")

        return subgoals

    def _goal_progress_check(
        self,
        goal: str,
        obs: Dict[str, Any],
        history: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Deterministically evaluates parsed sub-goals against the current observation
        (active window title, open windows, URL, and OCR text).
        """
        subgoals = self._parse_goal_subgoals(goal)
        if not subgoals:
            return {
                "subgoals": [],
                "satisfied_count": 0,
                "total": 0,
                "all_satisfied": False,
                "inconclusive": True,
                "summary": "No structured sub-goals parsed from goal.",
            }

        active_win = str(obs.get("active_window") or "").strip().lower()
        obs_windows = [w for w in (obs.get("windows") or []) if isinstance(w, dict)]
        win_texts: List[str] = []
        if active_win:
            win_texts.append(active_win)
        for w in obs_windows:
            wt = f"{w.get('title', '')} {w.get('wm_class', '')}".strip().lower()
            if wt:
                win_texts.append(wt)
        win_blob = " ".join(win_texts).strip()
        non_desktop_win = bool(active_win) and active_win not in ("desktop", "ubuntu desktop", "xfdesktop", "n/a")
        url_blob = str(obs.get("url") or "").strip().lower()
        ocr_list = [str(x).strip() for x in (obs.get("ocr_text") or []) if str(x).strip()]
        ocr_blob = " ".join(ocr_list).lower()

        hist_list = [h for h in (history or []) if isinstance(h, dict)]
        has_any_action = any(
            h.get("action") not in ("wait", "needs_help", "done", "observe", "replan")
            and h.get("status") in ("success", None)
            for h in hist_list
        )
        # Check whether typed text was actually submitted (Enter / Search click / navigate after typing)
        last_type_idx = -1
        last_submit_idx = -1
        for idx_h, h in enumerate(hist_list):
            h_act = str(h.get("action") or "").lower()
            h_args = h.get("args") if isinstance(h.get("args"), dict) else {}
            h_lbl = str(h.get("target_label") or h_args.get("target_label") or "").lower()
            if h.get("status") == "error":
                continue
            if h_act in ("type_text", "paste_text"):
                last_type_idx = idx_h
            elif (
                (h_act == "press_key" and str(h_args.get("key") or "").lower() in ("enter", "return", "kp_enter"))
                or h_act == "open_url"
                or (
                    h_act in ("click", "click_mark", "double_click")
                    and (
                        last_type_idx >= 0
                        or any(k in h_lbl for k in ("search", "go", "submit", "α"))
                    )
                )
            ):
                last_submit_idx = idx_h
        unsubmitted_typing = last_type_idx >= 0 and last_submit_idx < last_type_idx

        satisfied_count = 0
        for sg in subgoals:
            kind = sg["kind"]
            target = str(sg.get("target") or "").lower()
            sat = False
            if kind == "open_app":
                aliases = [str(a).lower() for a in (sg.get("aliases") or []) if str(a).strip()]
                tokens = [str(t).lower() for t in (sg.get("tokens") or []) if str(t).strip()]
                if target == "browser" or target in _KNOWN_POST_CONDITION_APPS:
                    sat = any(alias in win_blob for alias in aliases)
                    if not sat and url_blob:
                        sat = target in url_blob
                elif tokens:
                    sat = bool(win_blob) and all(tok in win_blob for tok in tokens)
                else:
                    sat = bool(target) and (target in win_blob)
            elif kind == "navigate":
                dom_base = target.split(".")[0]
                sat = (
                    target in url_blob
                    or target in win_blob
                    or (len(dom_base) >= 3 and (dom_base in url_blob or dom_base in win_blob))
                    or (non_desktop_win and (target in ocr_blob or (len(dom_base) >= 3 and dom_base in ocr_blob)))
                )
            elif kind == "search":
                q_tokens = [
                    tok
                    for tok in re.findall(r"[a-z0-9]{2,}", target)
                    if tok not in ("for", "the", "and", "on", "in", "to", "a", "an")
                ]
                if q_tokens:
                    in_win_or_url = all(tok in url_blob or tok in win_blob for tok in q_tokens)
                    url_results_hint = any(k in url_blob for k in ("search_query=", "q=", "/search", "/results"))
                    in_ocr_submitted = non_desktop_win and (not unsubmitted_typing) and (
                        all(tok in ocr_blob for tok in q_tokens) and (last_submit_idx >= 0 or url_results_hint)
                    )
                    sat = in_win_or_url or in_ocr_submitted
                else:
                    sat = bool(target) and (target in url_blob or target in win_blob or (non_desktop_win and not unsubmitted_typing and last_submit_idx >= 0 and target in ocr_blob))
            elif kind in ("click_target", "play"):
                tokens = [str(t).lower() for t in (sg.get("tokens") or []) if str(t).strip()]
                if tokens:
                    in_win_or_url = all(tok in win_blob or tok in url_blob for tok in tokens)
                    in_ocr_after_act = non_desktop_win and has_any_action and all(tok in ocr_blob for tok in tokens)
                    sat = in_win_or_url or in_ocr_after_act
                else:
                    sat = bool(target) and (target in win_blob or target in url_blob or (non_desktop_win and has_any_action and target in ocr_blob))
            elif kind == "action_clause":
                sat = False

            sg["satisfied"] = bool(sat)
            if sat:
                satisfied_count += 1

        verifiable_count = sum(
            1 for sg in subgoals if sg.get("kind") in ("open_app", "navigate", "search", "click_target", "play")
        )
        if verifiable_count == 0:
            return {
                "subgoals": subgoals,
                "satisfied_count": 0,
                "total": len(subgoals),
                "all_satisfied": False,
                "inconclusive": True,
                "summary": "No deterministically verifiable sub-goals parsed from goal.",
            }

        total = len(subgoals)
        all_sat = total > 0 and satisfied_count == total
        done_labels = [f"{'[x]' if s['satisfied'] else '[ ]'} {s['label']}" for s in subgoals]
        return {
            "subgoals": subgoals,
            "satisfied_count": satisfied_count,
            "total": total,
            "all_satisfied": all_sat,
            "inconclusive": False,
            "summary": "; ".join(done_labels),
        }

    @staticmethod
    def _format_goal_check_audit(progress: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Serializes `_goal_progress_check` output cleanly for audit step records."""
        if not isinstance(progress, dict):
            return {"all_satisfied": False, "inconclusive": True, "satisfied_count": 0, "total": 0, "subgoals": []}
        return {
            "all_satisfied": bool(progress.get("all_satisfied", False)),
            "inconclusive": bool(progress.get("inconclusive", True)),
            "satisfied_count": int(progress.get("satisfied_count", 0) or 0),
            "total": int(progress.get("total", 0) or 0),
            "subgoals": [
                {
                    "id": sg.get("id", ""),
                    "kind": sg.get("kind", ""),
                    "label": sg.get("label", ""),
                    "satisfied": bool(sg.get("satisfied", False)),
                }
                for sg in (progress.get("subgoals") or [])
                if isinstance(sg, dict)
            ],
        }

    @staticmethod
    def _is_repeat_after_success(
        act: str,
        target_label: str,
        resolved_x: Optional[int],
        resolved_y: Optional[int],
        current_sat_count: int,
        st: _JobControlState,
    ) -> bool:
        """
        Detects when the next pointer action targets the same label or lies within 12 px
        of the previous verified pointer action while no new sub-goal became satisfied.
        """
        if act not in POINTER_ACTIONS:
            return False
        prev = st.last_verified_pointer
        if not isinstance(prev, dict):
            return False
        prev_sat = int(prev.get("satisfied_count", 0) or 0)
        if int(current_sat_count) > prev_sat:
            return False
        lbl_now = str(target_label or "").strip().lower()
        lbl_prev = str(prev.get("target_label") or "").strip().lower()
        if lbl_now and lbl_prev and lbl_now == lbl_prev:
            return True
        px, py = prev.get("x"), prev.get("y")
        if resolved_x is not None and resolved_y is not None and px is not None and py is not None:
            return abs(int(resolved_x) - int(px)) <= 12 and abs(int(resolved_y) - int(py)) <= 12
        return False

    @staticmethod
    def _is_submit_action(
        act: str,
        args: Dict[str, Any],
        target_label: str,
        element_type: str,
        history: List[Dict[str, Any]],
    ) -> bool:
        """Returns True for submit/navigation actions that may trigger async page load (click search/go, Enter, open_url, link/tab)."""
        a = str(act or "").strip().lower()
        if a == "open_url":
            return True
        if a == "press_key":
            return str((args or {}).get("key") or "").strip().lower() in ("enter", "return", "kp_enter")
        if a in ("click", "click_mark", "double_click"):
            lbl = str(target_label or (args.get("target_label") if isinstance(args, dict) else "") or "").lower()
            et = str(element_type or "").lower()
            if et in ("link", "tab") or any(k in lbl for k in ("search", "go", "submit", "link", "tab", "watch", "play")):
                return True
            if history and str(history[-1].get("action") or "").lower() in ("type_text", "paste_text"):
                return True
        return False

    def _poll_after_submit(
        self,
        *,
        clean_goal: str,
        st: _JobControlState,
        after_obs: Dict[str, Any],
        node_cursor: Optional[Dict[str, int]] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], bool]:
        """
        Polls up to `submit_poll_timeout_sec` (default 2s, every 0.5s) after a submit-type action
        until screen/window changes and re-evaluates `_goal_progress_check`.
        """
        progress = self._goal_progress_check(clean_goal, after_obs, st.steps)
        if self.submit_poll_timeout_sec <= 0 or not self.gui or not hasattr(self.gui, "capture_screenshot"):
            return after_obs, progress, False

        deadline = time.monotonic() + self.submit_poll_timeout_sec
        poll_interval = max(0.02, self.submit_poll_interval_sec)
        cap_kw = _filter_kwargs_for_callable(self.gui.capture_screenshot, {"include_cursor": True})
        cur_obs = after_obs
        updated = False

        while time.monotonic() < deadline and not self._is_cancelled(st):
            wait_for = min(poll_interval, max(0.005, deadline - time.monotonic()))
            if st.cancel_event.wait(timeout=wait_for):
                break
            try:
                polled_img = self.gui.capture_screenshot(**cap_kw)
            except Exception:
                break
            if polled_img is None:
                continue
            polled_win = ""
            if hasattr(self.gui, "get_active_window_title"):
                try:
                    polled_win = self.sanitize_screen_text(self.gui.get_active_window_title() or "")
                except Exception:
                    polled_win = ""
            win_changed = bool(polled_win and polled_win != cur_obs.get("active_window"))
            img_changed = False
            if cur_obs.get("screenshot") is not None:
                try:
                    mask_boxes = self._build_cursor_mask_boxes(cur_obs, cur_obs, node_cursor)
                    diff_kw: Dict[str, Any] = {"change_ratio_threshold": self.diff_change_threshold}
                    if mask_boxes:
                        diff_kw["mask_boxes"] = mask_boxes
                    diff = compute_screen_diff(
                        cur_obs.get("screenshot"),
                        polled_img,
                        **_filter_kwargs_for_callable(compute_screen_diff, diff_kw),
                    )
                    img_changed = bool(diff.get("changed"))
                except Exception:
                    img_changed = False
            else:
                img_changed = True

            if win_changed or img_changed:
                cur_obs = self._observe(screenshot=polled_img, skip_capture=True)
                updated = True
                progress = self._goal_progress_check(clean_goal, cur_obs, st.steps)
                if progress.get("all_satisfied") or self._detect_password_prompt(cur_obs):
                    break

        return cur_obs, progress, updated

    def _judge_goal_completion(
        self,
        goal: str,
        obs: Dict[str, Any],
        history: List[Dict[str, Any]],
        st: Optional[_JobControlState] = None,
    ) -> Optional[Dict[str, Any]]:
        """Runs a single cheap completion judge when deterministic checking is inconclusive or looping."""
        if not self.model_mgr or not hasattr(self.model_mgr, "judge_ubuntu_goal_completion"):
            return None
        try:
            cand_kw: Dict[str, Any] = {
                "som_image_b64": obs.get("som_image_b64", ""),
                "active_window": obs.get("active_window", ""),
                "ocr_text": obs.get("ocr_text", []),
                "recent_history": history,
                "timeout": 10.0,
            }
            if st is not None:
                cand_kw["cancel_event"] = st.cancel_event
            call_kw = _filter_kwargs_for_callable(self.model_mgr.judge_ubuntu_goal_completion, cand_kw)
            res = self.model_mgr.judge_ubuntu_goal_completion(goal, **call_kw)
            if isinstance(res, dict) and isinstance(res.get("complete"), bool):
                return res
        except Exception as exc:
            logger.debug(f"[UbuntuAgent] completion judge error: {exc}")
        return None

    @staticmethod
    def _detect_password_prompt(obs: Optional[Dict[str, Any]]) -> Optional[str]:
        """
        Detects OS/desktop/browser password, keyring unlock, sudo, or polkit authentication
        prompts from active window title, open window titles, or OCR text.
        """
        if not isinstance(obs, dict):
            return None
        candidates: List[str] = []
        aw = str(obs.get("active_window") or "").strip()
        if aw:
            candidates.append(aw)
        for w in (obs.get("windows") or []):
            if not isinstance(w, dict):
                continue
            if w.get("active") or not aw:
                wt = str(w.get("title") or "").strip()
                wc = str(w.get("wm_class") or "").strip()
                if wt:
                    candidates.append(wt)
                if wc:
                    candidates.append(wc)
        for row in (obs.get("ocr_text") or []):
            txt = str(row or "").strip()
            if txt:
                candidates.append(txt)
        for text in candidates:
            m = _PASSWORD_DIALOG_RE.search(text)
            if m:
                return m.group(0)
        return None

    def _finalize_completed_goal(
        self,
        *,
        jid: str,
        clean_goal: str,
        step_num: int,
        st: _JobControlState,
        done_summary: str,
        is_verified: bool,
        verify_reason: str,
        window_title: str,
        step_timing: Dict[str, Any],
        eff_train_mode: bool,
        eff_post_condition: Optional[Dict[str, Any]],
        save_skill_allowed: bool,
        goal_reached_auto: bool = False,
        thought: str = "",
        args: Optional[Dict[str, Any]] = None,
        mark_id: Optional[int] = None,
        target_label: str = "",
        element_type: str = "",
        coord_source: str = "",
        resolved_x: Optional[int] = None,
        resolved_y: Optional[int] = None,
        repair_attempted: bool = False,
        on_step_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Finalizes a completed job, emits audit/feed records, and optionally saves a distilled skill."""
        step_rec = {
            "step": step_num,
            "action": "done",
            "args": copy.deepcopy(args or {}),
            "thought": thought or done_summary,
            "tier": "green",
            "risk_tier": "green",
            "status": "success",
            "summary": done_summary,
            "result": {"status": "success", "summary": done_summary},
            "active_window": window_title,
            "mark_id": mark_id,
            "target_label": target_label,
            "element_type": element_type,
            "window_title": window_title,
            "coord_source": coord_source,
            "resolved_x": resolved_x,
            "resolved_y": resolved_y,
            "node_cursor": None,
            "pointer_mismatch": False,
            "verification": "verified" if is_verified else "unverified",
            "screen_changed": False,
            "dhash_distance": 0,
            "change_ratio": 0.0,
            "retry_reason": "" if is_verified else verify_reason,
            "reflection": "" if is_verified else verify_reason,
            "repair_attempted": repair_attempted,
            "train_mode": eff_train_mode,
            "max_steps": st.max_steps,
            "timing": copy.deepcopy(step_timing),
            "timestamp": _utc_now_iso(),
        }
        st.steps.append(step_rec)
        st.status = JobStatus.COMPLETED.value
        st.summary = done_summary

        saved_skill: Optional[Dict[str, Any]] = None
        if is_verified and save_skill_allowed:
            distilled_steps = [
                s
                for s in st.steps
                if s.get("action") not in ("done", "wait", "needs_help")
                and s.get("status") == "success"
                and s.get("verification") != "no_change"
            ]
            if self.skill_memory and hasattr(self.skill_memory, "save_skill") and distilled_steps:
                try:
                    saved_skill = self.skill_memory.save_skill(
                        goal=clean_goal,
                        steps=distilled_steps,
                        failure_lessons=st.failure_lessons,
                        post_condition=eff_post_condition,
                        source="train_mode" if eff_train_mode else "autonomous",
                        success=True,
                    )
                except Exception:
                    saved_skill = None

        self._sync_task_client(st)
        self._write_audit(self._build_step_audit_entry(
            job_id=jid,
            step=step_num,
            action="done",
            args=args or {},
            risk_tier="green",
            status="success",
            verification=step_rec["verification"],
            coord_source=coord_source,
            resolved_x=resolved_x,
            resolved_y=resolved_y,
            node_cursor=None,
            pointer_mismatch=False,
            repair_attempted=repair_attempted,
            timing=step_timing,
        ))
        self._write_audit({
            "event": "goal_completed",
            "job_id": jid,
            "steps": step_num,
            "verified": is_verified,
            "verification": step_rec["verification"],
            "goal_reached_auto": bool(goal_reached_auto),
            "summary": done_summary,
        })

        distilled_info: Optional[Dict[str, Any]] = None
        if st.cloud_coach_notes and self.cloud_coach is not None and hasattr(self.cloud_coach, "distill_success"):
            try:
                dist_res = self.cloud_coach.distill_success(
                    goal=clean_goal,
                    steps=st.steps,
                    coach_notes=st.cloud_coach_notes,
                )
                distilled_info = {
                    "written": bool(getattr(dist_res, "written", False)),
                    "playbook_path": str(getattr(dist_res, "playbook_path", "") or ""),
                    "lessons_path": str(getattr(dist_res, "lessons_path", "") or ""),
                    "blocked_reason": str(getattr(dist_res, "blocked_reason", "") or ""),
                }
                self._write_audit({
                    "event": "cloud_coach_distilled",
                    "job_id": jid,
                    **distilled_info,
                })
            except Exception as exc:
                logger.debug(f"[UbuntuAgent] CloudCoach distillation skipped: {exc}")

        if on_step_callback:
            try:
                on_step_callback(jid, copy.deepcopy(step_rec))
            except Exception:
                pass
        out = {
            "job_id": jid,
            "status": JobStatus.COMPLETED.value,
            "goal": clean_goal,
            "train_mode": eff_train_mode,
            "steps": copy.deepcopy(st.steps),
            "failure_lessons": list(st.failure_lessons),
            "learned_skill": saved_skill,
            "verified": is_verified,
            "verification_reason": verify_reason,
            "goal_reached_auto": bool(goal_reached_auto),
            "summary": done_summary,
            "result_artifacts": [{"type": "step_trace", "count": len(st.steps)}],
        }
        if distilled_info is not None:
            out["cloud_coach_distilled"] = distilled_info
        with self._lock:
            self._last_run_result = copy.deepcopy(out)
        return out

    def _consult_cloud_coach(
        self,
        st: _JobControlState,
        *,
        trigger: str,
        obs: Optional[Dict[str, Any]],
        step_num: int,
        detail: str = "",
    ) -> Optional[str]:
        """
        Opt-in Gemini Observer/Rescue Coach hook invoked STRICTLY on failure
        (`needs_help`, `loop_warning`, or 2nd planner timeout).
        Always degrades cleanly to None when disabled, unconfigured, or errored.
        """
        coach = getattr(self, "cloud_coach", None)
        if coach is None or not hasattr(coach, "is_enabled") or not coach.is_enabled():
            return None
        max_calls = int(getattr(coach, "max_calls_per_job", 2) or 0)
        if max_calls <= 0 or st.cloud_coach_calls >= max_calls:
            return None
        if isinstance(obs, dict) and self._detect_password_prompt(obs):
            return None

        obs_dict = obs if isinstance(obs, dict) else {}
        try:
            res = coach.observe_and_coach(
                goal=st.goal,
                trigger=trigger,
                screenshot_b64=str(obs_dict.get("som_image_b64") or ""),
                screenshot_img=obs_dict.get("screenshot"),
                active_window=str(obs_dict.get("active_window") or ""),
                recent_steps=st.steps[-6:],
                failure_detail=detail,
            )
        except Exception as exc:
            logger.warning(f"[UbuntuAgent] CloudCoach error ({type(exc).__name__}); continuing locally.")
            self._write_audit({
                "event": "cloud_coach_fallback",
                "job_id": st.job_id,
                "step": step_num,
                "trigger": trigger,
                "reason": f"exception:{type(exc).__name__}",
            })
            return None

        if res is not None and getattr(res, "ok", False) and str(getattr(res, "hint", "") or "").strip():
            hint_txt = str(res.hint).strip()
            st.cloud_coach_calls += 1
            note = {
                "trigger": trigger,
                "step": step_num,
                "model": str(getattr(res, "model", "") or ""),
                "diagnosis": str(getattr(res, "diagnosis", "") or ""),
                "hint": hint_txt,
                "lesson_rule": str(getattr(res, "lesson_rule", "") or ""),
                "playbook_steps": list(getattr(res, "playbook_steps", []) or []),
            }
            st.cloud_coach_notes.append(note)
            steer_msg = f"[Cloud Coach Hint]: {hint_txt}"
            with st.cond:
                st.steering_queue.append(steer_msg)
            if steer_msg not in st.failure_lessons:
                st.failure_lessons.append(steer_msg)
            self._write_audit({
                "event": "cloud_coach_hint",
                "job_id": st.job_id,
                "step": step_num,
                "trigger": trigger,
                "model": note["model"],
                "diagnosis": note["diagnosis"],
                "hint": hint_txt,
            })
            return hint_txt

        reason = str(getattr(res, "reason", "") or "no_hint") if res is not None else "no_response"
        if reason != "disabled":
            self._write_audit({
                "event": "cloud_coach_fallback",
                "job_id": st.job_id,
                "step": step_num,
                "trigger": trigger,
                "reason": reason,
            })
        return None

    def _plan_next_step(
        self,
        goal: str,
        step_idx: int,
        history: List[Dict[str, Any]],
        obs: Dict[str, Any],
        steering: List[str],
        *,
        matched_skills: Optional[List[Dict[str, Any]]] = None,
        failed_attempts: Optional[List[Dict[str, Any]]] = None,
        train_mode: bool = False,
        st: Optional[_JobControlState] = None,
    ) -> Dict[str, Any]:
        """Selects next action via planner_fn, messaging fast-path, or ModelManager VLM+SoM planner."""

        def _reset_failures() -> None:
            if st is not None:
                st.consecutive_planner_failures = 0
            else:
                self._consecutive_planner_failures = 0

        def _record_failure() -> int:
            if st is not None:
                st.consecutive_planner_failures += 1
                return st.consecutive_planner_failures
            self._consecutive_planner_failures += 1
            return self._consecutive_planner_failures

        progress = self._goal_progress_check(goal, obs, history)
        subgoals = progress.get("subgoals") or []

        if self.planner_fn is not None:
            plan_ctx = {
                "goal": goal,
                "step": step_idx,
                "history": copy.deepcopy(history),
                "active_window": obs.get("active_window", ""),
                "windows": obs.get("windows", []),
                "ocr_text": obs.get("ocr_text", []),
                "marks": obs.get("marks", {}),
                "catalog_text": obs.get("catalog_text", ""),
                "som_image_b64": obs.get("som_image_b64", ""),
                "steering_instructions": list(steering),
                "matched_skills": copy.deepcopy(matched_skills or []),
                "failed_attempts": copy.deepcopy(failed_attempts or []),
                "subgoal_checklist": copy.deepcopy(subgoals),
                "train_mode": bool(train_mode),
            }
            planned = _normalize_plan_output(self.planner_fn(plan_ctx))
            if isinstance(planned, dict) and planned.get("action"):
                if str(planned.get("action") or "").strip().lower() not in POINTER_ACTIONS:
                    _reset_failures()
                return planned

        # Fast-path deterministic messaging goals without waiting on LLM roundtrip when no custom steering/skill changed goal
        if not steering and not matched_skills and self.parse_messaging_goal(goal) is not None:
            _reset_failures()
            return self._build_heuristic_plan(goal, step_idx, history, obs)

        if self.use_llm_planner:
            if st is not None and self._is_cancelled(st):
                return {"action": "wait", "args": {"seconds": 0.0}, "plan_failure_reason": "cancelled", "thought": "Planner cancelled."}
            plan_timeout = 60.0 if not self._planner_warm else 40.0
            vlm_plan = None
            exc_reason = ""
            exc_detail = ""
            if not self.model_mgr or not hasattr(self.model_mgr, "plan_ubuntu_vision_step"):
                return {
                    "action": "needs_help",
                    "plan_failure_reason": "no_planner_configured",
                    "summary": "Planner unavailable: no_planner_configured (Libra is still loading, try again in a few seconds)",
                }
            if self.model_mgr and hasattr(self.model_mgr, "plan_ubuntu_vision_step"):
                try:
                    candidate_kwargs: Dict[str, Any] = {
                        "som_image_b64": obs.get("som_image_b64", ""),
                        "catalog_text": obs.get("catalog_text", ""),
                        "active_window": obs.get("active_window", ""),
                        "windows": obs.get("windows", []),
                        "ocr_text": obs.get("ocr_text", []),
                        "history": history,
                        "matched_skills": matched_skills,
                        "steering_instructions": steering,
                        "failed_attempts": failed_attempts,
                        "train_mode": bool(train_mode),
                        "subgoal_checklist": subgoals,
                        "timeout": plan_timeout,
                    }
                    if st is not None:
                        candidate_kwargs["cancel_event"] = st.cancel_event
                    call_kwargs = _filter_kwargs_for_callable(
                        self.model_mgr.plan_ubuntu_vision_step,
                        candidate_kwargs,
                    )
                    vlm_plan = _normalize_plan_output(
                        self.model_mgr.plan_ubuntu_vision_step(goal, **call_kwargs)
                    )
                except Exception as exc:
                    exc_reason = "planner_exception"
                    exc_detail = f"{type(exc).__name__}: {exc}"
                    logger.warning(f"[UbuntuAgent Planner Exception] {exc_detail}")
                    vlm_plan = None

            if st is not None and self._is_cancelled(st):
                return {"action": "wait", "args": {"seconds": 0.0}, "plan_failure_reason": "cancelled", "thought": "Planner cancelled."}

            if isinstance(vlm_plan, dict) and vlm_plan.get("action") in ALLOWED_AUTONOMOUS_ACTIONS:
                self._planner_warm = True
                if vlm_plan.get("action") not in POINTER_ACTIONS:
                    _reset_failures()
                return vlm_plan

            reason = exc_reason or str(getattr(self.model_mgr, "last_failure_reason", "") or "").strip() or "invalid_response"
            detail = exc_detail or str(getattr(self.model_mgr, "last_failure_detail", "") or "").strip()

            if reason in _NON_COUNTING_FAILURE_REASONS:
                if reason == "cancelled":
                    return {
                        "action": "wait",
                        "args": {"seconds": 0.0},
                        "plan_failure_reason": "cancelled",
                        "thought": "Planner cancelled.",
                    }
                if reason == "blocked_by_gaming":
                    return {
                        "action": "needs_help",
                        "plan_failure_reason": "blocked_by_gaming",
                        "plan_failure_detail": detail,
                        "summary": "Planner unavailable: blocked_by_gaming (a game process is running)",
                    }
                return {
                    "action": "needs_help",
                    "plan_failure_reason": reason,
                    "plan_failure_detail": detail,
                    "summary": f"Planner unavailable: {reason}" + (f" ({detail})" if detail else ""),
                }

            failures = _record_failure()
            summary_txt = f"Planner unavailable: {reason}" + (f" ({detail})" if detail else "")
            if failures == 1:
                return {
                    "thought": summary_txt,
                    "action": "wait",
                    "args": {"seconds": 1.0},
                    "plan_failure_reason": reason,
                    "plan_failure_detail": detail,
                }
            return {
                "action": "needs_help",
                "plan_failure_reason": reason,
                "plan_failure_detail": detail,
                "summary": summary_txt,
            }

        return self._build_heuristic_plan(goal, step_idx, history, obs)

    # ------------------------------------------------------------------
    # Action Execution on Ubuntu Hands
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_float(val: Any) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        try:
            fval = float(val)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(fval):
            return None
        return fval

    @classmethod
    def _parse_coord(cls, val: Any) -> Optional[int]:
        fval = cls._parse_float(val)
        if fval is None:
            return None
        return int(round(fval))

    @staticmethod
    def _parse_bool_flag(val: Any) -> bool:
        if val is True:
            return True
        if val is False or val is None:
            return False
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return val == 1
        if isinstance(val, str):
            return val.strip().lower() in ("true", "1", "yes")
        return False

    @staticmethod
    def _parse_mark_id(val: Any) -> Optional[int]:
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, int):
            return val if val > 0 else None
        if isinstance(val, float):
            if math.isfinite(val) and val.is_integer():
                ival = int(val)
                return ival if ival > 0 else None
            return None
        if isinstance(val, str):
            s = val.strip()
            if not s:
                return None
            if s.isdigit():
                ival = int(s)
                return ival if ival > 0 else None
            m = re.match(r"^\s*\[(\d+)\]", s)
            if m:
                ival = int(m.group(1))
                return ival if ival > 0 else None
            return None
        return None

    @classmethod
    def _extract_entry_center(cls, entry: Any) -> Tuple[Optional[int], Optional[int]]:
        if not isinstance(entry, dict):
            return None, None
        cx = cls._parse_coord(entry.get("center_x"))
        cy = cls._parse_coord(entry.get("center_y"))
        if cx is not None and cy is not None:
            return cx, cy
        raw_bbox = entry.get("bbox")
        if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
            bx = cls._parse_float(raw_bbox[0])
            by = cls._parse_float(raw_bbox[1])
            bw = cls._parse_float(raw_bbox[2])
            bh = cls._parse_float(raw_bbox[3])
            if None not in (bx, by, bw, bh) and bw >= 0.0 and bh >= 0.0:
                return int(round(bx + bw / 2.0)), int(round(by + bh / 2.0))
        return None, None

    @classmethod
    def _lookup_mark_entry(cls, marks: Any, raw_mark_id: Any) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
        mid = cls._parse_mark_id(raw_mark_id)
        if mid is None or not isinstance(marks, dict):
            return None, None
        target = marks.get(mid)
        if target is None:
            target = marks.get(str(mid))
        if isinstance(target, dict):
            return mid, target
        return None, None

    @classmethod
    def _match_label_target(
        cls,
        label_str: str,
        marks: Any,
        ocr_items: Any,
    ) -> Optional[Tuple[int, int, Optional[int], str]]:
        lbl = str(label_str or "").strip()
        if not lbl:
            return None
        lbl_low = lbl.lower()
        lbl_tokens = set(re.findall(r"[a-z0-9]{2,}", lbl_low))

        def _best_from_candidates(cands: List[Tuple[str, int, int, Optional[int]]]) -> Optional[Tuple[int, int, Optional[int], str]]:
            if not cands:
                return None
            # 1. Exact case-insensitive match
            for name, cx, cy, mid in cands:
                if name.lower() == lbl_low:
                    return cx, cy, mid, name
            # 2. Substring match
            sub_matches: List[Tuple[int, int, int, int, Optional[int], str]] = []
            for name, cx, cy, mid in cands:
                nlow = name.lower()
                if lbl_low in nlow or nlow in lbl_low:
                    sub_matches.append((abs(len(nlow) - len(lbl_low)), len(nlow), cx, cy, mid, name))
            if sub_matches:
                sub_matches.sort(key=lambda x: (x[0], x[1]))
                _, _, cx, cy, mid, name = sub_matches[0]
                return cx, cy, mid, name
            # 3. Token overlap
            if lbl_tokens:
                tok_matches: List[Tuple[int, int, int, int, Optional[int], str]] = []
                for name, cx, cy, mid in cands:
                    ntoks = set(re.findall(r"[a-z0-9]{2,}", name.lower()))
                    overlap = len(lbl_tokens & ntoks)
                    if overlap > 0:
                        tok_matches.append((-overlap, len(name), cx, cy, mid, name))
                if tok_matches:
                    tok_matches.sort(key=lambda x: (x[0], x[1]))
                    _, _, cx, cy, mid, name = tok_matches[0]
                    return cx, cy, mid, name
            return None

        mark_cands: List[Tuple[str, int, int, Optional[int]]] = []
        if isinstance(marks, dict):
            for raw_id, mdata in marks.items():
                if not isinstance(mdata, dict):
                    continue
                name = str(mdata.get("name") or "").strip()
                if not name:
                    continue
                cx, cy = cls._extract_entry_center(mdata)
                if cx is None or cy is None:
                    continue
                mid = cls._parse_mark_id(raw_id)
                mark_cands.append((name, cx, cy, mid))
        matched = _best_from_candidates(mark_cands)
        if matched is not None:
            return matched

        ocr_cands: List[Tuple[str, int, int, Optional[int]]] = []
        if isinstance(ocr_items, list):
            for item in ocr_items:
                if not isinstance(item, dict):
                    continue
                txt = str(item.get("text") or "").strip()
                if not txt:
                    continue
                cx, cy = cls._extract_entry_center(item)
                if cx is None or cy is None:
                    continue
                ocr_cands.append((txt, cx, cy, None))
        return _best_from_candidates(ocr_cands)

    @classmethod
    def _resolve_pointer_target(
        cls,
        action: str,
        args: Dict[str, Any],
        obs: Dict[str, Any],
        *,
        screen_size: Optional[Tuple[int, int]] = None,
    ) -> Dict[str, Any]:
        act = str(action or "").strip().lower()
        params = args if isinstance(args, dict) else {}
        obs_dict = obs if isinstance(obs, dict) else {}
        marks = obs_dict.get("marks") if isinstance(obs_dict.get("marks"), dict) else {}
        ocr_items = obs_dict.get("ocr_items") if isinstance(obs_dict.get("ocr_items"), list) else []

        # Determine screen bounds (sw, sh)
        sw: Optional[int] = None
        sh: Optional[int] = None
        for cand_sz in (
            obs_dict.get("native_size"),
            screen_size,
            getattr(obs_dict.get("screenshot"), "size", None),
        ):
            if isinstance(cand_sz, (list, tuple)) and len(cand_sz) == 2:
                w_val = cls._parse_coord(cand_sz[0])
                h_val = cls._parse_coord(cand_sz[1])
                if w_val is not None and h_val is not None and w_val > 0 and h_val > 0:
                    sw, sh = w_val, h_val
                    break

        def _clamp(x_val: int, y_val: int) -> Tuple[int, int]:
            cx = max(0, min(int(x_val), sw - 1)) if (sw is not None and sw > 0) else max(0, int(x_val))
            cy = max(0, min(int(y_val), sh - 1)) if (sh is not None and sh > 0) else max(0, int(y_val))
            return cx, cy

        raw_scale = cls._parse_float(obs_dict.get("vision_scale"))
        v_scale = raw_scale if (raw_scale is not None and raw_scale > 0.0) else 1.0
        raw_vsize = obs_dict.get("vision_size")
        vw = vh = 0
        if isinstance(raw_vsize, (list, tuple)) and len(raw_vsize) == 2:
            vw_p = cls._parse_coord(raw_vsize[0])
            vh_p = cls._parse_coord(raw_vsize[1])
            if vw_p is not None and vh_p is not None and vw_p > 0 and vh_p > 0:
                vw, vh = vw_p, vh_p
        coord_space = str(params.get("coord_space") or "").strip().lower()

        def _in_vision_canvas(fx: float, fy: float) -> bool:
            if vw > 0 and vh > 0:
                return 0.0 <= fx <= float(vw) and 0.0 <= fy <= float(vh)
            return 0.0 <= fx <= 1280.0 and 0.0 <= fy <= 720.0

        def _scale_pair(fx: float, fy: float, force_no_scale: bool = False) -> Tuple[int, int, str]:
            if not force_no_scale and (0.0 < v_scale < 1.0) and coord_space != "native" and _in_vision_canvas(fx, fy):
                return int(round(fx / v_scale)), int(round(fy / v_scale)), "scaled_vlm"
            return int(round(fx)), int(round(fy)), "args"

        base_lbl = str(params.get("target_label") or "").strip()

        def _unresolved() -> Dict[str, Any]:
            return {
                "resolved": False,
                "at_current": False,
                "x": None,
                "y": None,
                "x1": None,
                "y1": None,
                "x2": None,
                "y2": None,
                "mark_id": None,
                "target_label": base_lbl,
                "coord_source": "unresolved",
                "reason": "pointer action without coordinates",
            }

        # Rule 0 — at_current=True
        if cls._parse_bool_flag(params.get("at_current")):
            if act in ("click", "double_click", "right_click", "hover", "move"):
                return {
                    "resolved": True,
                    "at_current": True,
                    "x": None,
                    "y": None,
                    "x1": None,
                    "y1": None,
                    "x2": None,
                    "y2": None,
                    "mark_id": None,
                    "target_label": base_lbl,
                    "coord_source": "at_current",
                    "reason": "",
                }

        # Special handling for drag (requires start + end coordinates)
        if act == "drag":
            fx1 = cls._parse_float(params.get("x1"))
            fy1 = cls._parse_float(params.get("y1"))
            fx2 = cls._parse_float(params.get("x2"))
            fy2 = cls._parse_float(params.get("y2"))
            if None not in (fx1, fy1, fx2, fy2):
                both_in_vision = (
                    (0.0 < v_scale < 1.0)
                    and coord_space != "native"
                    and _in_vision_canvas(fx1, fy1)
                    and _in_vision_canvas(fx2, fy2)
                )
                rx1, ry1, src1 = _scale_pair(fx1, fy1, force_no_scale=not both_in_vision)
                rx2, ry2, _ = _scale_pair(fx2, fy2, force_no_scale=not both_in_vision)
                cx1, cy1 = _clamp(rx1, ry1)
                cx2, cy2 = _clamp(rx2, ry2)
                return {
                    "resolved": True,
                    "at_current": False,
                    "x": cx1,
                    "y": cy1,
                    "x1": cx1,
                    "y1": cy1,
                    "x2": cx2,
                    "y2": cy2,
                    "mark_id": None,
                    "target_label": base_lbl,
                    "coord_source": src1,
                    "reason": "",
                }

            # Fallback endpoints via from_mark_id/to_mark_id or from_label/to_label
            def _resolve_drag_endpoint(mid_key: str, lbl_key: str) -> Optional[Tuple[int, int, str]]:
                mid, entry = cls._lookup_mark_entry(marks, params.get(mid_key))
                if entry is not None:
                    ex, ey = cls._extract_entry_center(entry)
                    if ex is not None and ey is not None:
                        return (*_clamp(ex, ey), "mark_id")
                lbl_val = str(params.get(lbl_key) or "").strip()
                if lbl_val:
                    m = cls._match_label_target(lbl_val, marks, ocr_items)
                    if m is not None:
                        return (*_clamp(m[0], m[1]), "label")
                return None

            ep1 = _resolve_drag_endpoint("from_mark_id", "from_label")
            ep2 = _resolve_drag_endpoint("to_mark_id", "to_label")
            if ep1 is not None and ep2 is not None:
                c_src = "mark_id" if (ep1[2] == "mark_id" and ep2[2] == "mark_id") else "label"
                return {
                    "resolved": True,
                    "at_current": False,
                    "x": ep1[0],
                    "y": ep1[1],
                    "x1": ep1[0],
                    "y1": ep1[1],
                    "x2": ep2[0],
                    "y2": ep2[1],
                    "mark_id": None,
                    "target_label": base_lbl,
                    "coord_source": c_src,
                    "reason": "",
                }
            return _unresolved()

        # Single-point actions: click, double_click, right_click, hover, move, click_mark
        # Step A — Numeric x and y in args
        fx = cls._parse_float(params.get("x"))
        fy = cls._parse_float(params.get("y"))
        if fx is not None and fy is not None:
            rx, ry, src = _scale_pair(fx, fy)
            cx, cy = _clamp(rx, ry)
            mid_opt = cls._parse_mark_id(params.get("mark_id"))
            return {
                "resolved": True,
                "at_current": False,
                "x": cx,
                "y": cy,
                "x1": None,
                "y1": None,
                "x2": None,
                "y2": None,
                "mark_id": mid_opt,
                "target_label": base_lbl,
                "coord_source": src,
                "reason": "",
            }

        # Step B — mark_id in args resolved against CURRENT obs["marks"]
        mid, entry = cls._lookup_mark_entry(marks, params.get("mark_id"))
        if mid is not None and entry is not None:
            mx, my = cls._extract_entry_center(entry)
            if mx is not None and my is not None:
                cx, cy = _clamp(mx, my)
                lbl = base_lbl or str(entry.get("name") or "").strip()
                return {
                    "resolved": True,
                    "at_current": False,
                    "x": cx,
                    "y": cy,
                    "x1": None,
                    "y1": None,
                    "x2": None,
                    "y2": None,
                    "mark_id": mid,
                    "target_label": lbl,
                    "coord_source": "mark_id",
                    "reason": "",
                }

        # Step C — target_label matched against CURRENT obs["marks"] / obs["ocr_items"]
        if base_lbl:
            matched = cls._match_label_target(base_lbl, marks, ocr_items)
            if matched is not None:
                lx, ly, matched_mid, matched_name = matched
                cx, cy = _clamp(lx, ly)
                return {
                    "resolved": True,
                    "at_current": False,
                    "x": cx,
                    "y": cy,
                    "x1": None,
                    "y1": None,
                    "x2": None,
                    "y2": None,
                    "mark_id": matched_mid,
                    "target_label": matched_name or base_lbl,
                    "coord_source": "label",
                    "reason": "",
                }

        # Step D — bbox centre in args
        raw_bbox = params.get("bbox")
        bx = by = bw = bh = None
        if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
            bx = cls._parse_float(raw_bbox[0])
            by = cls._parse_float(raw_bbox[1])
            bw = cls._parse_float(raw_bbox[2])
            bh = cls._parse_float(raw_bbox[3])
        elif isinstance(raw_bbox, dict):
            bx = cls._parse_float(raw_bbox.get("x"))
            by = cls._parse_float(raw_bbox.get("y"))
            bw = cls._parse_float(raw_bbox.get("w") if "w" in raw_bbox else raw_bbox.get("width"))
            bh = cls._parse_float(raw_bbox.get("h") if "h" in raw_bbox else raw_bbox.get("height"))
        if None not in (bx, by, bw, bh) and bw >= 0.0 and bh >= 0.0:
            bcx = bx + bw / 2.0
            bcy = by + bh / 2.0
            rx, ry, _ = _scale_pair(bcx, bcy)
            cx, cy = _clamp(rx, ry)
            return {
                "resolved": True,
                "at_current": False,
                "x": cx,
                "y": cy,
                "x1": None,
                "y1": None,
                "x2": None,
                "y2": None,
                "mark_id": None,
                "target_label": base_lbl,
                "coord_source": "bbox",
                "reason": "",
            }

        # Step E — Unresolved
        return _unresolved()

    def _resolve_mark_xy(self, mark_id: Any, obs: Dict[str, Any]) -> Tuple[Optional[int], Optional[int], str]:
        mid, target = self._lookup_mark_entry(obs.get("marks") if isinstance(obs, dict) else {}, mark_id)
        if mid is None or target is None:
            return None, None, ""
        cx, cy = self._extract_entry_center(target)
        return cx, cy, str(target.get("name") or "")

    def _execute_action(
        self,
        action: str,
        args: Dict[str, Any],
        obs: Dict[str, Any],
        *,
        cancel_event: Optional[threading.Event] = None,
        resolved_target: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if self.gui is None:
            return {"status": "error", "message": "Remote Ubuntu GUI agent is not connected."}

        act = str(action or "").strip().lower()
        params = args if isinstance(args, dict) else {}
        is_remote = bool(getattr(self.gui, "is_remote", False))
        default_move_dur = 0.28 if is_remote else 0.0
        default_hover_dly = 0.08 if is_remote else 0.0

        res_tgt: Optional[Dict[str, Any]] = None
        if act in POINTER_ACTIONS:
            res_tgt = (
                resolved_target
                if isinstance(resolved_target, dict)
                else self._resolve_pointer_target(
                    act,
                    params,
                    obs,
                    screen_size=getattr(self.gui, "_last_screen_size", None),
                )
            )
            if not res_tgt.get("resolved"):
                return {
                    "status": "error",
                    "error": "pointer_without_coordinates",
                    "message": "pointer action without coordinates",
                }

        if act == "launch_app":
            app = str(params.get("app") or "").strip()
            if hasattr(self.gui, "launch_app"):
                return self.gui.launch_app(
                    app,
                    args=params.get("args"),
                    url=params.get("url"),
                    focus_if_running=bool(params.get("focus_if_running", True)),
                )
            if app.lower() in ("chrome", "chromium", "browser") and hasattr(self.gui, "launch_remote_browser"):
                return self.gui.launch_remote_browser(url=params.get("url"))
            return {"status": "error", "message": f"Remote GUI agent does not support launch_app('{app}')."}

        if act == "open_url":
            url = str(params.get("url") or "").strip()
            if hasattr(self.gui, "open_url"):
                return self.gui.open_url(url)
            if hasattr(self.gui, "navigate_browser"):
                return self.gui.navigate_browser(url)
            if hasattr(self.gui, "launch_app"):
                return self.gui.launch_app("chrome", url=url, focus_if_running=True)
            if hasattr(self.gui, "launch_remote_browser"):
                return self.gui.launch_remote_browser(url=url)
            return {"status": "error", "message": "Remote GUI agent does not support open_url."}

        if act == "focus_window":
            ok = self.gui.focus_window_by_title(str(params.get("title") or ""))
            return {"status": "success" if ok else "error", "focused": ok}

        if act == "move":
            assert res_tgt is not None
            dur = float(params.get("duration", 0.3))
            if not hasattr(self.gui, "move"):
                return {"status": "error", "message": "Remote GUI agent does not support move."}
            if res_tgt.get("at_current"):
                cand = {"x": None, "y": None, "duration": dur, "at_current": True}
                kw = _filter_kwargs_for_callable(self.gui.move, cand)
                if "at_current" in kw:
                    return self.gui.move(**kw)
                return {"status": "success", "action": "move", "at_current": True}
            kw = _filter_kwargs_for_callable(
                self.gui.move,
                {"x": int(res_tgt["x"]), "y": int(res_tgt["y"]), "duration": dur},
            )
            return self.gui.move(**kw)

        if act == "hover":
            assert res_tgt is not None
            dur = float(params.get("duration", 0.35))
            dwell = float(params.get("dwell_sec", 0.25))
            if (
                res_tgt.get("coord_source") == "mark_id"
                and res_tgt.get("mark_id") is not None
                and hasattr(self.gui, "hover_mark")
            ):
                mid = int(res_tgt["mark_id"])
                return self.gui.hover_mark(mid, obs.get("marks") or {}, duration=dur, dwell_sec=dwell)
            if res_tgt.get("at_current"):
                if hasattr(self.gui, "hover"):
                    cand = {"x": None, "y": None, "duration": dur, "dwell_sec": dwell, "at_current": True}
                    kw = _filter_kwargs_for_callable(self.gui.hover, cand)
                    if "at_current" in kw:
                        return self.gui.hover(**kw)
                return {"status": "success", "action": "hover", "at_current": True}
            rx, ry = int(res_tgt["x"]), int(res_tgt["y"])
            if hasattr(self.gui, "hover"):
                kw = _filter_kwargs_for_callable(
                    self.gui.hover,
                    {"x": rx, "y": ry, "duration": dur, "dwell_sec": dwell},
                )
                return self.gui.hover(**kw)
            if hasattr(self.gui, "move"):
                return self.gui.move(rx, ry, duration=dur)
            return {"status": "success", "action": "hover", "fallback": "noop"}

        if act == "click":
            assert res_tgt is not None
            cand: Dict[str, Any] = {
                "x": res_tgt.get("x"),
                "y": res_tgt.get("y"),
                "button": str(params.get("button") or "left"),
                "clicks": int(params.get("clicks", 1)),
                "move_duration": float(params.get("move_duration", default_move_dur)),
                "hover_delay": float(params.get("hover_delay", default_hover_dly)),
            }
            if res_tgt.get("at_current"):
                cand["at_current"] = True
            kw = _filter_kwargs_for_callable(self.gui.click, cand)
            return self.gui.click(**kw)

        if act == "double_click":
            assert res_tgt is not None
            move_dur = float(params.get("move_duration", default_move_dur))
            hover_dly = float(params.get("hover_delay", default_hover_dly))
            btn = str(params.get("button") or "left")
            if hasattr(self.gui, "double_click"):
                cand = {
                    "x": res_tgt.get("x"),
                    "y": res_tgt.get("y"),
                    "button": btn,
                    "move_duration": move_dur,
                    "hover_delay": hover_dly,
                }
                if res_tgt.get("at_current"):
                    cand["at_current"] = True
                kw = _filter_kwargs_for_callable(self.gui.double_click, cand)
                return self.gui.double_click(**kw)
            cand = {
                "x": res_tgt.get("x"),
                "y": res_tgt.get("y"),
                "button": btn,
                "clicks": 2,
                "move_duration": move_dur,
                "hover_delay": hover_dly,
            }
            if res_tgt.get("at_current"):
                cand["at_current"] = True
            kw = _filter_kwargs_for_callable(self.gui.click, cand)
            return self.gui.click(**kw)

        if act == "right_click":
            assert res_tgt is not None
            move_dur = float(params.get("move_duration", default_move_dur))
            hover_dly = float(params.get("hover_delay", default_hover_dly))
            if hasattr(self.gui, "right_click"):
                cand = {
                    "x": res_tgt.get("x"),
                    "y": res_tgt.get("y"),
                    "move_duration": move_dur,
                    "hover_delay": hover_dly,
                }
                if res_tgt.get("at_current"):
                    cand["at_current"] = True
                kw = _filter_kwargs_for_callable(self.gui.right_click, cand)
                return self.gui.right_click(**kw)
            cand = {
                "x": res_tgt.get("x"),
                "y": res_tgt.get("y"),
                "button": "right",
                "clicks": 1,
                "move_duration": move_dur,
                "hover_delay": hover_dly,
            }
            if res_tgt.get("at_current"):
                cand["at_current"] = True
            kw = _filter_kwargs_for_callable(self.gui.click, cand)
            return self.gui.click(**kw)

        if act == "drag":
            assert res_tgt is not None
            if hasattr(self.gui, "drag"):
                return self.gui.drag(
                    int(res_tgt["x1"]),
                    int(res_tgt["y1"]),
                    int(res_tgt["x2"]),
                    int(res_tgt["y2"]),
                    duration=float(params.get("duration", 0.3)),
                    button=str(params.get("button") or "left"),
                )
            return {"status": "error", "message": "Remote GUI agent does not support drag."}

        if act == "click_mark":
            assert res_tgt is not None
            marks = obs.get("marks") or {}
            cand = {
                "button": str(params.get("button") or "left"),
                "clicks": int(params.get("clicks", 1)),
                "move_duration": float(params.get("move_duration", default_move_dur)),
                "hover_delay": float(params.get("hover_delay", default_hover_dly)),
            }
            if (
                res_tgt.get("coord_source") == "mark_id"
                and res_tgt.get("mark_id") is not None
                and hasattr(self.gui, "click_mark")
            ):
                mid = int(res_tgt["mark_id"])
                kw = _filter_kwargs_for_callable(self.gui.click_mark, cand)
                return self.gui.click_mark(mid, marks, **kw)
            click_kw = _filter_kwargs_for_callable(
                self.gui.click,
                {"x": int(res_tgt["x"]), "y": int(res_tgt["y"]), **cand},
            )
            return self.gui.click(**click_kw)

        if act == "type_text":
            if self._detect_password_prompt(obs):
                return {
                    "status": "error",
                    "error": "password_prompt_blocked",
                    "verification": "blocked",
                    "message": "Password prompt detected. Use Take Over to enter it yourself.",
                }
            return self.gui.type_text(str(params.get("text") or ""))

        if act == "paste_text":
            if self._detect_password_prompt(obs):
                return {
                    "status": "error",
                    "error": "password_prompt_blocked",
                    "verification": "blocked",
                    "message": "Password prompt detected. Use Take Over to enter it yourself.",
                }
            text = str(params.get("text") or "")
            if hasattr(self.gui, "paste_unicode_text"):
                return self.gui.paste_unicode_text(text)
            return self.gui.type_text(text)

        if act == "press_key":
            return self.gui.press_key(str(params.get("key") or "enter"))

        if act == "hotkey":
            keys = params.get("keys") or []
            res = self.gui.hotkey(*keys)
            if res.get("status") != "error" and params.get("follow_text"):
                if cancel_event is not None:
                    if cancel_event.wait(timeout=0.08):
                        return {"status": "cancelled", "message": "Cancelled during hotkey."}
                else:
                    time.sleep(0.08)
                follow_txt = str(params["follow_text"])
                if hasattr(self.gui, "paste_unicode_text"):
                    self.gui.paste_unicode_text(follow_txt)
                else:
                    self.gui.type_text(follow_txt)
                if params.get("follow_enter"):
                    if cancel_event is not None:
                        if cancel_event.wait(timeout=0.08):
                            return {"status": "cancelled", "message": "Cancelled during hotkey."}
                    else:
                        time.sleep(0.08)
                    self.gui.press_key("enter")
            return res

        if act == "scroll":
            return self.gui.scroll(int(params.get("clicks", -3)), x=params.get("x"), y=params.get("y"))

        if act == "send_message":
            text = str(params.get("text") or "").strip()
            app = str(params.get("app") or "").strip().lower()
            recipient = str(params.get("recipient") or "").strip()
            if not text:
                return {"status": "error", "message": "Message text is empty."}
            # Optional connector fast-path when available & configured
            if self.connector_registry and app in ("discord", "whatsapp") and recipient and recipient.lower() != "active chat":
                try:
                    tool_name = f"send_{app}_message"
                    if hasattr(self.connector_registry, "has_live_session") and self.connector_registry.has_live_session(app):
                        conn_res = self.connector_registry.execute(
                            tool_name,
                            args={"contact": recipient, "text": text},
                            confirmed=True,
                            dry_run=False,
                        )
                        if isinstance(conn_res, dict) and conn_res.get("status") == "success":
                            return conn_res
                except Exception:
                    pass
            # Universal GUI path: clipboard Unicode paste + Enter
            paste_res = (
                self.gui.paste_unicode_text(text)
                if hasattr(self.gui, "paste_unicode_text")
                else self.gui.type_text(text)
            )
            if paste_res.get("status") == "error":
                return paste_res
            if cancel_event is not None:
                if cancel_event.wait(timeout=0.06):
                    return {"status": "cancelled", "message": "Cancelled before send_message enter."}
            else:
                time.sleep(0.06)
            send_res = self.gui.press_key("enter")
            return {
                "status": "success" if send_res.get("status") != "error" else "error",
                "action": "send_message",
                "app": app,
                "recipient": recipient,
                "text": text,
            }

        if act == "shell_exec":
            if hasattr(self.gui, "exec_shell"):
                return self.gui.exec_shell(
                    str(params.get("command") or ""),
                    cwd=params.get("cwd"),
                    timeout_sec=float(params.get("timeout_sec", 15.0)),
                )
            return {"status": "error", "message": "Remote shell_exec not supported by GUI agent."}

        if act == "wait":
            dur = min(5.0, max(0.05, float(params.get("seconds", 0.5))))
            if cancel_event is not None:
                cancel_event.wait(timeout=dur)
            else:
                time.sleep(dur)
            return {"status": "success", "waited_sec": dur}

        return {"status": "error", "message": f"Unsupported action '{act}'."}

    # ------------------------------------------------------------------
    # Cooperative Wait Gates (Pause / Takeover / Approval)
    # ------------------------------------------------------------------

    def _sync_task_client(self, st: _JobControlState, **extra: Any) -> None:
        if not self.task_client or not hasattr(self.task_client, "update_job"):
            return
        try:
            kw: Dict[str, Any] = {
                "status": st.status,
                "steps": copy.deepcopy(st.steps),
                "current_step": st.current_step,
                "pause_after_step": st.pause_after_step,
                "pending_approval": copy.deepcopy(st.pending_approval),
                "summary": st.summary,
            }
            if _filter_kwargs_for_callable(self.task_client.update_job, {"max_steps": st.max_steps}):
                kw["max_steps"] = st.max_steps
            kw.update(extra)
            self.task_client.update_job(st.job_id, **kw)
        except Exception:
            pass

    @staticmethod
    def _recent_steps_made_progress(st: _JobControlState, window: int = 5) -> bool:
        """
        Returns True when the last `window` steps made measurable progress
        (new active window title, new OCR text, or more sub-goals satisfied)
        and no loop was detected during that window.
        """
        hist = list(st.progress_history or [])
        if not hist:
            return False
        w = max(1, int(window))
        recent = hist[-w:]
        if any(bool(item.get("loop_detected")) for item in recent):
            return False
        baseline = hist[:-w]
        if baseline:
            base_wins = {str(e.get("active_window") or "").strip().lower() for e in baseline if str(e.get("active_window") or "").strip()}
            base_ocr: set = set()
            for e in baseline:
                base_ocr.update(e.get("ocr_set") or ())
            base_max_sg = max((int(e.get("satisfied_subgoals", 0) or 0) for e in baseline), default=0)
            for e in recent:
                aw = str(e.get("active_window") or "").strip().lower()
                if aw and aw not in base_wins:
                    return True
                ocr_s = set(e.get("ocr_set") or ())
                if ocr_s - base_ocr:
                    return True
                if int(e.get("satisfied_subgoals", 0) or 0) > base_max_sg:
                    return True
            return False
        if len(recent) >= 2:
            first_win = str(recent[0].get("active_window") or "").strip().lower()
            first_ocr = set(recent[0].get("ocr_set") or ())
            first_sg = int(recent[0].get("satisfied_subgoals", 0) or 0)
            for e in recent[1:]:
                aw = str(e.get("active_window") or "").strip().lower()
                if aw and aw != first_win:
                    return True
                if set(e.get("ocr_set") or ()) - first_ocr:
                    return True
                if int(e.get("satisfied_subgoals", 0) or 0) > first_sg:
                    return True
            return False
        return bool(recent[0].get("changed_flag"))

    @staticmethod
    def _is_cancelled(st: Optional[_JobControlState]) -> bool:
        return bool(st is not None and (st.cancelled or st.cancel_event.is_set()))

    def _wait_while_paused(self, st: _JobControlState) -> bool:
        """Blocks cooperatively while paused or in user takeover. Returns False if cancelled."""
        with st.cond:
            while (st.paused or st.takeover_active) and not (st.cancelled or st.cancel_event.is_set()):
                st.cond.wait(timeout=self.wait_poll_sec)
            return not (st.cancelled or st.cancel_event.is_set())

    def _wait_for_approval(
        self,
        st: _JobControlState,
        approval_req: Dict[str, Any],
        on_approval_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> str:
        """
        Transitions job to WAITING_APPROVAL, emits callback, and waits until user approves,
        rejects (returns 'rejected' and enters PAUSED), or cancels (returns 'cancelled').
        """
        with st.cond:
            st.pending_approval = copy.deepcopy(approval_req)
            st.approval_decision = None
            st.status = JobStatus.WAITING_APPROVAL.value
            st.summary = f"Waiting for approval: {approval_req.get('preview', '')}"
        self._sync_task_client(st)
        audit_apr = copy.deepcopy(approval_req)
        raw_apr_args = audit_apr.get("args")
        if isinstance(raw_apr_args, dict):
            if isinstance(audit_apr.get("preview"), str) and audit_apr["preview"]:
                prev_str = audit_apr["preview"]
                for k, v in raw_apr_args.items():
                    if str(k).strip().lower() in _SENSITIVE_AUDIT_KEYS and isinstance(v, str) and v:
                        prev_str = prev_str.replace(v, f"[REDACTED len={len(v)}]")
                audit_apr["preview"] = prev_str
            audit_apr["args"] = self._sanitize_audit_args(
                str(audit_apr.get("action") or ""),
                raw_apr_args,
            )
        self._write_audit({"event": "approval_requested", "job_id": st.job_id, **audit_apr})

        if on_approval_callback:
            try:
                on_approval_callback(copy.deepcopy(approval_req))
            except Exception:
                pass

        with st.cond:
            while st.approval_decision is None and not (st.cancelled or st.cancel_event.is_set()):
                st.cond.wait(timeout=self.wait_poll_sec)
            if st.cancelled or st.cancel_event.is_set():
                st.pending_approval = None
                return "cancelled"
            decision = st.approval_decision or {}
            approved = bool(decision.get("approved", False))
            st.approval_decision = None
            st.pending_approval = None
            return "approved" if approved else "rejected"

    @staticmethod
    def _build_step_timing(
        timings: Dict[str, float],
        plan: Optional[Dict[str, Any]],
        step_t0: float,
        *,
        skill_lookup_extra_ms: float = 0.0,
    ) -> Dict[str, Any]:
        phases = ("capture", "ocr", "som", "plan", "execute", "settle", "verify")
        out: Dict[str, Any] = {
            phase: round(float(timings.get(phase, 0.0)), 2)
            for phase in phases
        }
        out["total_ms"] = round((time.perf_counter() - step_t0) * 1000.0, 2)
        raw_pt = (
            plan.get("plan_timing")
            if isinstance(plan, dict) and isinstance(plan.get("plan_timing"), dict)
            else {}
        )
        out["plan_breakdown"] = {
            "prompt_build": round(float(raw_pt.get("prompt_build", 0.0)), 2),
            "skill_lookup": round(float(raw_pt.get("skill_lookup", 0.0)) + float(skill_lookup_extra_ms or 0.0), 2),
            "http_wait": round(float(raw_pt.get("http_wait", 0.0)), 2),
            "parse": round(float(raw_pt.get("parse", 0.0)), 2),
        }
        if isinstance(plan, dict):
            for ms_key, raw_key in (
                ("load_duration_ms", "load_duration"),
                ("total_duration_ms", "total_duration"),
            ):
                ms_val = plan.get(ms_key)
                if isinstance(ms_val, (int, float)) and not isinstance(ms_val, bool):
                    out[ms_key] = round(float(ms_val), 2)
                else:
                    raw_val = plan.get(raw_key)
                    if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                        fval = float(raw_val)
                        out[ms_key] = round(fval / 1_000_000.0, 2) if fval >= 100_000.0 else round(fval, 2)
        return out

    # ------------------------------------------------------------------
    # Main Autonomous Goal Execution Loop (Contract #4 + M6 Reflexion)
    # ------------------------------------------------------------------

    def run_goal(
        self,
        job_id: str,
        goal: str,
        *,
        max_steps: int = 20,
        hard_max_steps: Optional[int] = None,
        pause_after_step: bool = False,
        pre_approval_grant: Optional[Dict[str, Any]] = None,
        unattended: bool = False,
        train_mode: Optional[bool] = None,
        matched_skill: Optional[Dict[str, Any]] = None,
        post_condition: Optional[Dict[str, Any]] = None,
        on_step_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        on_approval_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """
        Executes an arbitrary multi-step goal on the remote Ubuntu node with full
        perception-plan-act-verify cycles, trial-and-error reflection, risk gating,
        pause/resume/takeover/stop, and persistent skill learning.
        """
        jid = str(job_id or f"job_{uuid.uuid4().hex[:10]}")
        clean_goal = str(goal or "").strip()
        bounded_max = max(1, min(100, int(max_steps)))
        if hard_max_steps is None:
            try:
                env_hard = int(os.environ.get("LIBRA_HARD_MAX_STEPS", "40"))
            except (TypeError, ValueError):
                env_hard = 40
            hard_cap = max(bounded_max, min(100, env_hard))
        else:
            hard_cap = max(bounded_max, min(100, int(hard_max_steps)))
        eff_train_mode = self.train_mode if train_mode is None else bool(train_mode)
        eff_post_condition: Optional[Dict[str, Any]] = None
        if isinstance(post_condition, dict) and post_condition:
            eff_post_condition = copy.deepcopy(post_condition)
        elif (
            isinstance(matched_skill, dict)
            and isinstance(matched_skill.get("post_condition"), dict)
            and matched_skill.get("post_condition")
        ):
            eff_post_condition = copy.deepcopy(matched_skill.get("post_condition"))

        recalled_skills: List[Dict[str, Any]] = []
        if isinstance(matched_skill, dict) and matched_skill:
            recalled_skills.append(copy.deepcopy(matched_skill))
        skill_retrieval_ms = 0.0
        if self.skill_memory and hasattr(self.skill_memory, "retrieve_matching_skills"):
            t_sk0 = time.perf_counter()
            try:
                for sk in self.skill_memory.retrieve_matching_skills(clean_goal, limit=3) or []:
                    if not any(existing.get("slug") == sk.get("slug") for existing in recalled_skills):
                        recalled_skills.append(sk)
            except Exception:
                pass
            skill_retrieval_ms = round((time.perf_counter() - t_sk0) * 1000.0, 2)

        st = _JobControlState(
            job_id=jid,
            goal=clean_goal,
            status=JobStatus.RUNNING.value,
            pause_after_step=bool(pause_after_step),
            pre_approval_grant=copy.deepcopy(pre_approval_grant) if isinstance(pre_approval_grant, dict) else None,
            unattended=bool(unattended),
            train_mode=eff_train_mode,
            max_steps=bounded_max,
            hard_max_steps=hard_cap,
            matched_skills=recalled_skills,
            summary=f"Starting Ubuntu task: {clean_goal}",
        )
        with self._lock:
            self._jobs[jid] = st

        if self.gui and hasattr(self.gui, "set_active_job_id"):
            self.gui.set_active_job_id(jid)

        self._write_audit({
            "event": "goal_started",
            "job_id": jid,
            "goal": clean_goal,
            "client_build": get_client_build_string(),
            "max_steps": bounded_max,
            "hard_max_steps": hard_cap,
            "unattended": unattended,
            "train_mode": eff_train_mode,
        })

        if self.gui is not None and hasattr(self.gui, "ensure_version_checked"):
            try:
                ver_info = self.gui.ensure_version_checked() or {}
            except Exception:
                ver_info = {}
            if isinstance(ver_info, dict) and ver_info.get("outdated"):
                ver_msg = str(
                    ver_info.get("message")
                    or "Ubuntu executor is outdated (executor outdated)."
                )
                if "executor outdated" not in ver_msg.lower():
                    ver_msg = f"executor outdated: {ver_msg}"
                st.executor_outdated_notice = ver_msg
                self._write_audit({
                    "event": "executor_outdated",
                    "job_id": jid,
                    "message": ver_msg,
                    "build": ver_info.get("build"),
                    "missing_routes": list(ver_info.get("missing_routes") or []),
                })

        self._sync_task_client(st)

        consecutive_failures = 0
        consecutive_no_change = 0
        final_summary = ""
        current_obs: Optional[Dict[str, Any]] = None
        current_budget = bounded_max

        try:
            step_num = 0
            while step_num < current_budget:
                step_num += 1
                if self._is_cancelled(st):
                    break
                if st.paused or st.takeover_active:
                    current_obs = None
                if not self._wait_while_paused(st):
                    break
                if self._is_cancelled(st):
                    break

                with st.cond:
                    steering = list(st.steering_queue)
                    st.steering_queue.clear()
                    st.current_step = step_num
                    st.status = JobStatus.RUNNING.value

                step_t0 = time.perf_counter()
                timings: Dict[str, float] = {
                    "capture": 0.0,
                    "ocr": 0.0,
                    "som": 0.0,
                    "plan": 0.0,
                    "execute": 0.0,
                    "settle": 0.0,
                    "verify": 0.0,
                }

                # Phase: observe (reuse post-action observation from previous step when available)
                if self._is_cancelled(st):
                    break
                if current_obs is None or str(current_obs.get("observe_error") or "").strip():
                    pre_obs_timings: Dict[str, float] = {}
                    with _timed_phase(pre_obs_timings, "obs_call"):
                        obs = self._observe()
                    obs_t = obs.get("obs_timing") if isinstance(obs, dict) else None
                    if isinstance(obs_t, dict):
                        timings["capture"] = round(float(obs_t.get("capture", 0.0)), 2)
                        timings["ocr"] = round(float(obs_t.get("ocr", 0.0)), 2)
                        timings["som"] = round(float(obs_t.get("som", 0.0)), 2)
                    else:
                        timings["capture"] = round(float(pre_obs_timings.get("obs_call", 0.0)), 2)
                else:
                    obs = current_obs
                if self._is_cancelled(st):
                    break

                obs_err = str(obs.get("observe_error") or "").strip() if isinstance(obs, dict) else ""
                has_screenshot = isinstance(obs, dict) and obs.get("screenshot") is not None
                ocr_som_failed = (self.spatial is not None) and bool(obs_err) and has_screenshot
                unconfigured_empty = (
                    obs_err == "no_spatial_engine"
                    and bool(self.use_llm_planner)
                    and self.planner_fn is None
                    and (not self.model_mgr or not hasattr(self.model_mgr, "plan_ubuntu_vision_step"))
                )
                if ocr_som_failed:
                    if not self._is_cancelled(st):
                        retry_timings: Dict[str, float] = {}
                        with _timed_phase(retry_timings, "obs_call"):
                            obs_retry = self._observe()
                        rt = obs_retry.get("obs_timing") if isinstance(obs_retry, dict) else None
                        if isinstance(rt, dict):
                            timings["capture"] = round(timings["capture"] + float(rt.get("capture", 0.0)), 2)
                            timings["ocr"] = round(timings["ocr"] + float(rt.get("ocr", 0.0)), 2)
                            timings["som"] = round(timings["som"] + float(rt.get("som", 0.0)), 2)
                        else:
                            timings["capture"] = round(timings["capture"] + float(retry_timings.get("obs_call", 0.0)), 2)
                        obs = obs_retry
                        obs_err = str(obs.get("observe_error") or "").strip() if isinstance(obs, dict) else ""
                        has_screenshot = isinstance(obs, dict) and obs.get("screenshot") is not None
                        ocr_som_failed = (self.spatial is not None) and bool(obs_err) and has_screenshot

                if ocr_som_failed or unconfigured_empty:
                    obs_summary = f"Observation failed: {obs_err}"
                    step_timing = self._build_step_timing(
                        timings,
                        {},
                        step_t0,
                        skill_lookup_extra_ms=(skill_retrieval_ms if step_num == 1 else 0.0),
                    )
                    step_rec = {
                        "step": step_num,
                        "action": "observe",
                        "args": {},
                        "thought": obs_summary,
                        "tier": "green",
                        "risk_tier": "green",
                        "status": "error",
                        "summary": obs_summary,
                        "error": obs_err,
                        "observe_error": obs_err,
                        "result": {"status": "error", "message": obs_err},
                        "active_window": str(obs.get("active_window") or "") if isinstance(obs, dict) else "",
                        "mark_id": None,
                        "target_label": "",
                        "element_type": "",
                        "window_title": str(obs.get("active_window") or "") if isinstance(obs, dict) else "",
                        "coord_source": "",
                        "resolved_x": None,
                        "resolved_y": None,
                        "node_cursor": None,
                        "pointer_mismatch": False,
                        "verification": "error",
                        "screen_changed": False,
                        "dhash_distance": 0,
                        "change_ratio": 0.0,
                        "retry_reason": obs_err,
                        "reflection": obs_summary,
                        "repair_attempted": False,
                        "train_mode": eff_train_mode,
                        "timing": copy.deepcopy(step_timing),
                        "timestamp": _utc_now_iso(),
                    }
                    st.steps.append(step_rec)
                    st.summary = obs_summary
                    self._write_audit(self._build_step_audit_entry(
                        job_id=jid,
                        step=step_num,
                        action="observe",
                        args={},
                        risk_tier="green",
                        status="error",
                        verification="error",
                        timing=step_timing,
                        observe_error=obs_err,
                    ))
                    consecutive_failures += 1
                    if on_step_callback:
                        try:
                            on_step_callback(jid, copy.deepcopy(step_rec))
                        except Exception:
                            pass
                    if consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES or obs_err == "no_spatial_engine":
                        with st.cond:
                            st.paused = True
                            st.status = JobStatus.PAUSED.value
                            st.summary = obs_summary
                        self._sync_task_client(st)
                        if not self._wait_while_paused(st):
                            break
                        consecutive_failures = 0
                    current_obs = None
                    continue

                st.last_obs_summary = (
                    f"win={obs.get('active_window') or 'desktop'}; "
                    f"ocr={', '.join((obs.get('ocr_text') or [])[:4])}"
                )

                # Phase: password / authentication dialog safety guard (Part 9.4)
                pw_match = self._detect_password_prompt(obs)
                if pw_match:
                    pw_msg = "Password prompt detected. Use Take Over to enter it yourself."
                    pw_timing = self._build_step_timing(
                        timings,
                        {},
                        step_t0,
                        skill_lookup_extra_ms=(skill_retrieval_ms if step_num == 1 else 0.0),
                    )
                    resumed = self._pause_for_needs_help(
                        jid=jid,
                        step_num=step_num,
                        st=st,
                        help_msg=pw_msg,
                        reason="password_prompt_detected",
                        detail=f"matched:{pw_match}",
                        window_title=str(obs.get("active_window") or "").strip(),
                        step_timing=pw_timing,
                        eff_train_mode=eff_train_mode,
                        on_step_callback=on_step_callback,
                    )
                    if not resumed:
                        break
                    current_obs = None
                    continue

                # Phase: pre-plan goal completion check (after step 1, when no user steering overrides it)
                if step_num > 1 and not steering and not self._is_cancelled(st):
                    pre_plan_progress = self._goal_progress_check(clean_goal, obs, st.steps)
                    if pre_plan_progress.get("all_satisfied"):
                        pre_status_tag, pre_verify_reason = self._verify_done_post_condition(
                            clean_goal,
                            obs,
                            st,
                            {"action": "done", "summary": f"Goal reached at step {step_num}"},
                            post_condition=eff_post_condition,
                        )
                        if pre_status_tag != "failed":
                            is_v = pre_status_tag == "verified"
                            pre_win_title = str(obs.get("active_window") or "").strip()
                            pre_step_timing = self._build_step_timing(
                                timings,
                                {},
                                step_t0,
                                skill_lookup_extra_ms=0.0,
                            )
                            return self._finalize_completed_goal(
                                jid=jid,
                                clean_goal=clean_goal,
                                step_num=step_num,
                                st=st,
                                done_summary=f"Goal reached at step {step_num}: {clean_goal}",
                                is_verified=is_v,
                                verify_reason=pre_verify_reason,
                                window_title=pre_win_title,
                                step_timing=pre_step_timing,
                                eff_train_mode=eff_train_mode,
                                eff_post_condition=eff_post_condition,
                                save_skill_allowed=is_v,
                                goal_reached_auto=True,
                                thought=f"Goal reached at step {step_num}",
                                on_step_callback=on_step_callback,
                            )

                # Phase: plan
                if self._is_cancelled(st):
                    break
                prev_planner_failures = st.consecutive_planner_failures
                with _timed_phase(timings, "plan"):
                    plan = self._plan_next_step(
                        clean_goal,
                        step_num,
                        st.steps,
                        obs,
                        steering,
                        matched_skills=st.matched_skills,
                        failed_attempts=st.failed_attempts,
                        train_mode=eff_train_mode,
                        st=st,
                    )
                if self._is_cancelled(st):
                    break

                # Phase: repair
                repair_attempted = False
                plan, repair_attempted = self._maybe_repair_repeated_failure(plan, obs, st)
                plan = _normalize_plan_output(plan)
                if self._is_cancelled(st):
                    break

                act = str(plan.get("action") or "done").strip().lower()
                raw_args = plan.get("args") if isinstance(plan.get("args"), dict) else {}
                args = dict(raw_args)
                thought = str(plan.get("thought") or "").strip()
                tag = plan.get("tag")
                repair_target = plan.get("repair_target")
                repair_reason = str(plan.get("repair_reason") or "").strip()
                plan_failure_reason = str(plan.get("plan_failure_reason") or "").strip()
                plan_failure_detail = str(plan.get("plan_failure_detail") or "").strip()
                step_observe_error = str(obs.get("observe_error") or "").strip() if isinstance(obs, dict) else ""
                mark_id, target_label, target_key = self._resolve_target_label_and_key(act, args, obs)
                element_type = self._resolve_element_type(mark_id, args, obs)
                window_title = str(obs.get("active_window") or "").strip()
                step_skill_extra_ms = skill_retrieval_ms if step_num == 1 else 0.0
                coord_source = ""
                resolved_x: Optional[int] = None
                resolved_y: Optional[int] = None
                node_cursor: Optional[Dict[str, int]] = None
                pointer_mismatch = False

                if act == "replan":
                    step_timing = self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms)
                    replan_gc = self._format_goal_check_audit(self._goal_progress_check(clean_goal, obs, st.steps))
                    step_rec = {
                        "step": step_num,
                        "action": "replan",
                        "args": {},
                        "thought": thought,
                        "tier": "green",
                        "risk_tier": "green",
                        "status": "replanned",
                        "result": {"status": "replanned", "reason": repair_reason or "blacklisted_no_safe_alternative"},
                        "mark_id": None,
                        "target_label": target_label,
                        "element_type": element_type,
                        "window_title": window_title,
                        "coord_source": "",
                        "resolved_x": None,
                        "resolved_y": None,
                        "node_cursor": None,
                        "pointer_mismatch": False,
                        "verification": "skipped",
                        "screen_changed": False,
                        "dhash_distance": 0,
                        "change_ratio": 0.0,
                        "retry_reason": repair_reason or "blacklisted_no_safe_alternative",
                        "reflection": thought,
                        "repair_attempted": True,
                        "repair_target": None,
                        "repair_reason": repair_reason or "blacklisted_no_safe_alternative",
                        "goal_check": copy.deepcopy(replan_gc),
                        "train_mode": eff_train_mode,
                        "max_steps": st.max_steps,
                        "timing": copy.deepcopy(step_timing),
                        "timestamp": _utc_now_iso(),
                    }
                    st.steps.append(step_rec)
                    self._write_audit(self._build_step_audit_entry(
                        job_id=jid,
                        step=step_num,
                        action="replan",
                        args={},
                        risk_tier="green",
                        status="replanned",
                        verification="skipped",
                        repair_attempted=True,
                        repair_target=None,
                        repair_reason=repair_reason or "blacklisted_no_safe_alternative",
                        timing=step_timing,
                        goal_check=replan_gc,
                    ))
                    self._sync_task_client(st)
                    if on_step_callback:
                        try:
                            on_step_callback(jid, copy.deepcopy(step_rec))
                        except Exception:
                            pass
                    current_obs = obs
                    continue

                if act not in ALLOWED_AUTONOMOUS_ACTIONS:
                    st.consecutive_post_pointer_blocks = 0
                    step_timing = self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms)
                    step_rec = {
                        "step": step_num,
                        "action": act,
                        "args": copy.deepcopy(args),
                        "thought": thought,
                        "tier": "green",
                        "risk_tier": "green",
                        "status": "error",
                        "error": f"Disallowed action '{act}' blocked by policy.",
                        "result": {"status": "error", "message": f"Disallowed action '{act}' blocked by policy."},
                        "mark_id": mark_id,
                        "target_label": target_label,
                        "element_type": element_type,
                        "window_title": window_title,
                        "coord_source": coord_source,
                        "resolved_x": resolved_x,
                        "resolved_y": resolved_y,
                        "node_cursor": None,
                        "pointer_mismatch": False,
                        "verification": "error",
                        "screen_changed": False,
                        "dhash_distance": 0,
                        "change_ratio": 0.0,
                        "retry_reason": f"Disallowed action '{act}'",
                        "reflection": "",
                        "repair_attempted": repair_attempted,
                        "train_mode": eff_train_mode,
                        "timing": copy.deepcopy(step_timing),
                        "timestamp": _utc_now_iso(),
                    }
                    st.steps.append(step_rec)
                    self._write_audit(self._build_step_audit_entry(
                        job_id=jid,
                        step=step_num,
                        action=act,
                        args=args,
                        risk_tier="green",
                        status="error",
                        verification="error",
                        coord_source=coord_source,
                        resolved_x=resolved_x,
                        resolved_y=resolved_y,
                        node_cursor=None,
                        pointer_mismatch=False,
                        repair_attempted=repair_attempted,
                        timing=step_timing,
                    ))
                    consecutive_failures += 1
                    if on_step_callback:
                        try:
                            on_step_callback(jid, copy.deepcopy(step_rec))
                        except Exception:
                            pass
                    if consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES:
                        with st.cond:
                            st.paused = True
                            st.status = JobStatus.PAUSED.value
                            st.summary = "Auto-paused after 3 consecutive failures."
                        self._sync_task_client(st)
                        if not self._wait_while_paused(st):
                            break
                        consecutive_failures = 0
                        current_obs = None
                    else:
                        current_obs = obs
                    continue

                if act == "needs_help":
                    st.consecutive_post_pointer_blocks = 0
                    help_msg = str(plan.get("summary") or thought or f"Libra needs your help to continue: {clean_goal}").strip()
                    if plan_failure_reason not in (
                        "blocked_by_gaming",
                        "no_planner_configured",
                        "password_prompt_detected",
                        "cancelled",
                    ):
                        coach_trigger = "timeout_2nd" if plan_failure_reason == "timeout" else "needs_help"
                        coach_hint = self._consult_cloud_coach(
                            st,
                            trigger=coach_trigger,
                            obs=obs,
                            step_num=step_num,
                            detail=plan_failure_detail or help_msg,
                        )
                        if coach_hint:
                            st.consecutive_planner_failures = 0
                            current_obs = obs
                            continue
                    step_timing = self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms)
                    step_rec = {
                        "step": step_num,
                        "action": "needs_help",
                        "args": copy.deepcopy(args),
                        "thought": thought,
                        "tier": "green",
                        "risk_tier": "green",
                        "status": "paused",
                        "summary": help_msg,
                        "result": {"status": "needs_help", "summary": help_msg},
                        "plan_failure_reason": plan_failure_reason,
                        "plan_failure_detail": plan_failure_detail,
                        "observe_error": step_observe_error,
                        "mark_id": mark_id,
                        "target_label": target_label,
                        "element_type": element_type,
                        "window_title": window_title,
                        "coord_source": coord_source,
                        "resolved_x": resolved_x,
                        "resolved_y": resolved_y,
                        "node_cursor": None,
                        "pointer_mismatch": False,
                        "verification": "skipped",
                        "screen_changed": False,
                        "dhash_distance": 0,
                        "change_ratio": 0.0,
                        "retry_reason": help_msg,
                        "reflection": help_msg,
                        "repair_attempted": repair_attempted,
                        "train_mode": eff_train_mode,
                        "timing": copy.deepcopy(step_timing),
                        "timestamp": _utc_now_iso(),
                    }
                    st.steps.append(step_rec)
                    with st.cond:
                        st.paused = True
                        st.status = JobStatus.PAUSED.value
                        st.summary = help_msg
                    if self.gui and hasattr(self.gui, "release_all_inputs"):
                        try:
                            self.gui.release_all_inputs()
                        except Exception:
                            pass
                    self._sync_task_client(st)
                    self._write_audit(self._build_step_audit_entry(
                        job_id=jid,
                        step=step_num,
                        action="needs_help",
                        args=args,
                        risk_tier="green",
                        status="paused",
                        verification="skipped",
                        coord_source=coord_source,
                        resolved_x=resolved_x,
                        resolved_y=resolved_y,
                        node_cursor=None,
                        pointer_mismatch=False,
                        repair_attempted=repair_attempted,
                        timing=step_timing,
                        plan_failure_reason=plan_failure_reason,
                        plan_failure_detail=plan_failure_detail,
                        observe_error=step_observe_error,
                    ))
                    help_audit = {"event": "needs_help", "job_id": jid, "step": step_num, "summary": help_msg}
                    if plan_failure_reason:
                        help_audit["plan_failure_reason"] = plan_failure_reason
                    self._write_audit(help_audit)
                    if on_step_callback:
                        try:
                            on_step_callback(jid, copy.deepcopy(step_rec))
                        except Exception:
                            pass
                    if not self._wait_while_paused(st):
                        break
                    current_obs = None
                    continue

                if act == "done":
                    st.consecutive_post_pointer_blocks = 0
                    final_summary = str(plan.get("summary") or thought or f"Completed: {clean_goal}").strip()
                    with _timed_phase(timings, "verify"):
                        status_tag, verify_reason = self._verify_done_post_condition(
                            clean_goal,
                            obs,
                            st,
                            plan,
                            post_condition=eff_post_condition,
                        )
                    step_timing = self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms)
                    if status_tag == "failed":
                        fail_summary = f"Post-condition verification failed: {verify_reason}"
                        step_rec = {
                            "step": step_num,
                            "action": "done",
                            "args": copy.deepcopy(args),
                            "thought": thought,
                            "tier": "green",
                            "risk_tier": "green",
                            "status": "error",
                            "summary": fail_summary,
                            "result": {"status": "error", "message": verify_reason},
                            "active_window": window_title,
                            "mark_id": mark_id,
                            "target_label": target_label,
                            "element_type": element_type,
                            "window_title": window_title,
                            "coord_source": coord_source,
                            "resolved_x": resolved_x,
                            "resolved_y": resolved_y,
                            "node_cursor": None,
                            "pointer_mismatch": False,
                            "verification": "error",
                            "screen_changed": False,
                            "dhash_distance": 0,
                            "change_ratio": 0.0,
                            "retry_reason": verify_reason,
                            "reflection": verify_reason,
                            "repair_attempted": repair_attempted,
                            "train_mode": eff_train_mode,
                            "timing": copy.deepcopy(step_timing),
                            "timestamp": _utc_now_iso(),
                        }
                        st.steps.append(step_rec)
                        st.status = JobStatus.FAILED.value
                        st.summary = fail_summary
                        if verify_reason not in st.failure_lessons:
                            st.failure_lessons.append(verify_reason)
                        self._record_recalled_skill_failures(st)
                        self._sync_task_client(st, error=verify_reason)
                        self._write_audit(self._build_step_audit_entry(
                            job_id=jid,
                            step=step_num,
                            action="done",
                            args=args,
                            risk_tier="green",
                            status="error",
                            verification="error",
                            coord_source=coord_source,
                            resolved_x=resolved_x,
                            resolved_y=resolved_y,
                            node_cursor=None,
                            pointer_mismatch=False,
                            repair_attempted=repair_attempted,
                            timing=step_timing,
                        ))
                        self._write_audit({
                            "event": "goal_failed",
                            "job_id": jid,
                            "reason": verify_reason,
                            "steps": step_num,
                            "summary": fail_summary,
                        })
                        if on_step_callback:
                            try:
                                on_step_callback(jid, copy.deepcopy(step_rec))
                            except Exception:
                                pass
                        out = {
                            "job_id": jid,
                            "status": JobStatus.FAILED.value,
                            "goal": clean_goal,
                            "train_mode": eff_train_mode,
                            "steps": copy.deepcopy(st.steps),
                            "failure_lessons": list(st.failure_lessons),
                            "learned_skill": None,
                            "verified": False,
                            "error": verify_reason,
                            "summary": fail_summary,
                            "result_artifacts": [{"type": "step_trace", "count": len(st.steps)}],
                        }
                        with self._lock:
                            self._last_run_result = copy.deepcopy(out)
                        return out

                    is_verified = (status_tag == "verified")
                    done_summary = (
                        final_summary
                        if is_verified or "unverified" in final_summary.lower()
                        else f"Unverified completion: {final_summary}"
                    )
                    return self._finalize_completed_goal(
                        jid=jid,
                        clean_goal=clean_goal,
                        step_num=step_num,
                        st=st,
                        done_summary=done_summary,
                        is_verified=is_verified,
                        verify_reason=verify_reason,
                        window_title=window_title,
                        step_timing=step_timing,
                        eff_train_mode=eff_train_mode,
                        eff_post_condition=eff_post_condition,
                        save_skill_allowed=is_verified,
                        goal_reached_auto=False,
                        thought=thought,
                        args=args,
                        mark_id=mark_id,
                        target_label=target_label,
                        element_type=element_type,
                        coord_source=coord_source,
                        resolved_x=resolved_x,
                        resolved_y=resolved_y,
                        repair_attempted=repair_attempted,
                        on_step_callback=on_step_callback,
                    )

                # Phase: pointer target resolution (Milestone 7.2)
                resolved_pointer: Optional[Dict[str, Any]] = None
                if act in POINTER_ACTIONS:
                    gui_screen_sz = getattr(self.gui, "_last_screen_size", None) if self.gui is not None else None
                    resolved_pointer = self._resolve_pointer_target(
                        act,
                        args,
                        obs,
                        screen_size=gui_screen_sz,
                    )
                    if not resolved_pointer.get("resolved"):
                        st.consecutive_post_pointer_blocks = 0
                        st.last_pointer_outcome = "unresolved"
                        st.consecutive_planner_failures = prev_planner_failures + 1
                        st.failed_attempts.append({
                            "screen_dhash": obs.get("screen_dhash", ""),
                            "action": act,
                            "target_key": target_key or f"unresolved:{act}",
                            "target_label": target_label,
                            "reason": "pointer action without coordinates",
                        })
                        unres_lesson = f"{act} returned without valid coordinates; specify mark_id or explicit x, y."
                        if unres_lesson not in st.failure_lessons:
                            st.failure_lessons.append(unres_lesson)

                        step_timing = self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms)
                        step_rec = {
                            "step": step_num,
                            "action": act,
                            "tag": tag,
                            "args": copy.deepcopy(args),
                            "thought": thought,
                            "tier": "green",
                            "risk_tier": "green",
                            "status": "error",
                            "error": "pointer action without coordinates",
                            "result": {
                                "status": "error",
                                "error": "pointer_without_coordinates",
                                "message": "pointer action without coordinates",
                            },
                            "active_window": window_title,
                            "mark_id": mark_id,
                            "target_label": target_label,
                            "element_type": element_type,
                            "window_title": window_title,
                            "coord_source": "unresolved",
                            "resolved_x": None,
                            "resolved_y": None,
                            "node_cursor": None,
                            "pointer_mismatch": False,
                            "verification": "error",
                            "screen_changed": False,
                            "dhash_distance": 0,
                            "change_ratio": 0.0,
                            "retry_reason": "pointer action without coordinates",
                            "reflection": unres_lesson,
                            "repair_attempted": repair_attempted,
                            "train_mode": eff_train_mode,
                            "timing": copy.deepcopy(step_timing),
                            "timestamp": _utc_now_iso(),
                        }
                        st.steps.append(step_rec)
                        self._write_audit(self._build_step_audit_entry(
                            job_id=jid,
                            step=step_num,
                            action=act,
                            args=args,
                            risk_tier="green",
                            status="error",
                            verification="error",
                            coord_source="unresolved",
                            resolved_x=None,
                            resolved_y=None,
                            node_cursor=None,
                            pointer_mismatch=False,
                            repair_attempted=repair_attempted,
                            timing=step_timing,
                        ))

                        if st.consecutive_planner_failures >= 2:
                            help_msg = "Planner returned pointer action without coordinates twice; needs help"
                            with st.cond:
                                st.paused = True
                                st.status = JobStatus.PAUSED.value
                                st.summary = help_msg
                            if self.gui and hasattr(self.gui, "release_all_inputs"):
                                try:
                                    self.gui.release_all_inputs()
                                except Exception:
                                    pass
                            self._sync_task_client(st)
                            self._write_audit({
                                "event": "needs_help",
                                "job_id": jid,
                                "step": step_num,
                                "summary": help_msg,
                            })
                            if on_step_callback:
                                try:
                                    on_step_callback(jid, copy.deepcopy(step_rec))
                                except Exception:
                                    pass
                            if not self._wait_while_paused(st):
                                break
                            st.consecutive_planner_failures = 0
                            current_obs = None
                            continue

                        self._sync_task_client(st)
                        if on_step_callback:
                            try:
                                on_step_callback(jid, copy.deepcopy(step_rec))
                            except Exception:
                                pass
                        current_obs = obs
                        continue

                    # Pointer target resolved cleanly
                    st.consecutive_planner_failures = 0
                    coord_source = str(resolved_pointer.get("coord_source") or "")
                    resolved_x = resolved_pointer.get("x")
                    resolved_y = resolved_pointer.get("y")
                    if resolved_pointer.get("at_current"):
                        args["at_current"] = True
                    elif act == "drag":
                        if "at_current" in args:
                            args["at_current"] = False
                        args["x1"] = resolved_pointer.get("x1")
                        args["y1"] = resolved_pointer.get("y1")
                        args["x2"] = resolved_pointer.get("x2")
                        args["y2"] = resolved_pointer.get("y2")
                    else:
                        if "at_current" in args:
                            args["at_current"] = False
                        if resolved_x is not None and resolved_y is not None:
                            args["x"] = resolved_x
                            args["y"] = resolved_y
                        if resolved_pointer.get("mark_id") is not None:
                            args["mark_id"] = resolved_pointer["mark_id"]
                        if resolved_pointer.get("target_label"):
                            args["target_label"] = resolved_pointer["target_label"]

                    if resolved_pointer.get("mark_id") is not None:
                        mark_id = resolved_pointer["mark_id"]
                    if resolved_pointer.get("target_label"):
                        target_label = str(resolved_pointer["target_label"]).strip()
                    if not target_key:
                        if mark_id is not None:
                            target_key = f"mark:{mark_id}"
                        elif resolved_x is not None and resolved_y is not None:
                            target_key = f"xy:{int(resolved_x) // 12},{int(resolved_y) // 12}"
                    element_type = self._resolve_element_type(mark_id, args, obs)

                # Phase: repeat-after-success guard (Part 10.2)
                if (
                    act in POINTER_ACTIONS
                    and resolved_pointer is not None
                    and resolved_pointer.get("resolved")
                    and not resolved_pointer.get("at_current")
                    and not st.repeat_after_success_replanned
                    and not self._detect_password_prompt(obs)
                    and not self._is_cancelled(st)
                ):
                    pre_prog = self._goal_progress_check(clean_goal, obs, st.steps)
                    pre_sat_count = int(pre_prog.get("satisfied_count", 0) or 0)
                    if self._is_repeat_after_success(act, target_label, resolved_x, resolved_y, pre_sat_count, st):
                        judge = self._judge_goal_completion(clean_goal, obs, st.steps, st)
                        if isinstance(judge, dict) and judge.get("complete") is True:
                            det_tag, det_reason = self._verify_done_post_condition(
                                clean_goal,
                                obs,
                                st,
                                {"action": "done", "summary": str(judge.get("reason") or clean_goal)},
                                post_condition=eff_post_condition,
                            )
                            det_verified = bool(pre_prog.get("all_satisfied")) and (det_tag == "verified")
                            j_reason = str(judge.get("reason") or det_reason or "Completion judge confirmed goal").strip()
                            done_msg = (
                                f"Goal reached at step {step_num}: {clean_goal}"
                                if det_verified
                                else f"Unverified completion: {j_reason}"
                            )
                            return self._finalize_completed_goal(
                                jid=jid,
                                clean_goal=clean_goal,
                                step_num=step_num,
                                st=st,
                                done_summary=done_msg,
                                is_verified=det_verified,
                                verify_reason=j_reason,
                                window_title=window_title,
                                step_timing=self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms),
                                eff_train_mode=eff_train_mode,
                                eff_post_condition=eff_post_condition,
                                save_skill_allowed=det_verified,
                                goal_reached_auto=True,
                                thought=f"Repeat-after-success judge at step {step_num}: {j_reason}",
                                on_step_callback=on_step_callback,
                            )
                        st.repeat_after_success_replanned = True
                        repeat_note = "this target was just clicked successfully; choose a different step"
                        with st.cond:
                            st.steering_queue.append(repeat_note)
                        if repeat_note not in st.failure_lessons:
                            st.failure_lessons.append(repeat_note)
                        self._write_audit({
                            "event": "repeat_after_success_blocked",
                            "job_id": jid,
                            "step": step_num,
                            "action": act,
                            "target_label": target_label,
                            "resolved_x": resolved_x,
                            "resolved_y": resolved_y,
                        })
                        current_obs = obs
                        continue

                # Phase: post-pointer failure guard (Milestone 7.5)
                if (
                    st.last_pointer_outcome in ("no_change", "pointer_mismatch", "unresolved")
                    and self._is_post_pointer_guarded_action(act, args)
                ):
                    block_reason = f"blocked {act} after pointer failure ({st.last_pointer_outcome})"
                    block_lesson = (
                        f"Cannot execute {act} after previous pointer action had {st.last_pointer_outcome}; "
                        "re-ground and click the target element first."
                    )
                    st.failed_attempts.append({
                        "screen_dhash": obs.get("screen_dhash", ""),
                        "action": act,
                        "target_key": target_key or f"blocked:{act}",
                        "target_label": target_label,
                        "reason": block_reason,
                    })
                    if block_lesson not in st.failure_lessons:
                        st.failure_lessons.append(block_lesson)

                    step_timing = self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms)
                    step_rec = {
                        "step": step_num,
                        "action": act,
                        "tag": tag,
                        "args": copy.deepcopy(args),
                        "thought": thought,
                        "tier": "green",
                        "risk_tier": "green",
                        "status": "error",
                        "error": block_reason,
                        "result": {
                            "status": "error",
                            "error": "post_pointer_guard_blocked",
                            "message": block_reason,
                        },
                        "active_window": window_title,
                        "mark_id": mark_id,
                        "target_label": target_label,
                        "element_type": element_type,
                        "window_title": window_title,
                        "coord_source": coord_source,
                        "resolved_x": resolved_x,
                        "resolved_y": resolved_y,
                        "node_cursor": None,
                        "pointer_mismatch": False,
                        "verification": "blocked",
                        "screen_changed": False,
                        "dhash_distance": 0,
                        "change_ratio": 0.0,
                        "retry_reason": block_reason,
                        "reflection": block_lesson,
                        "repair_attempted": repair_attempted,
                        "train_mode": eff_train_mode,
                        "timing": copy.deepcopy(step_timing),
                        "timestamp": _utc_now_iso(),
                    }
                    st.steps.append(step_rec)
                    st.summary = thought or block_reason
                    self._write_audit(self._build_step_audit_entry(
                        job_id=jid,
                        step=step_num,
                        action=act,
                        args=args,
                        risk_tier="green",
                        status="error",
                        verification="blocked",
                        coord_source=coord_source,
                        resolved_x=resolved_x,
                        resolved_y=resolved_y,
                        node_cursor=None,
                        pointer_mismatch=False,
                        repair_attempted=repair_attempted,
                        timing=step_timing,
                    ))

                    st.consecutive_post_pointer_blocks += 1
                    if st.consecutive_post_pointer_blocks >= 2:
                        help_msg = f"Blocked {act} twice after pointer failure ({st.last_pointer_outcome}); needs help"
                        with st.cond:
                            st.paused = True
                            st.status = JobStatus.PAUSED.value
                            st.summary = help_msg
                        if self.gui and hasattr(self.gui, "release_all_inputs"):
                            try:
                                self.gui.release_all_inputs()
                            except Exception:
                                pass
                        self._sync_task_client(st)
                        self._write_audit({
                            "event": "needs_help",
                            "job_id": jid,
                            "step": step_num,
                            "summary": help_msg,
                        })
                        if on_step_callback:
                            try:
                                on_step_callback(jid, copy.deepcopy(step_rec))
                            except Exception:
                                pass
                        if not self._wait_while_paused(st):
                            break
                        st.consecutive_post_pointer_blocks = 0
                        current_obs = None
                        continue

                    self._sync_task_client(st)
                    if on_step_callback:
                        try:
                            on_step_callback(jid, copy.deepcopy(step_rec))
                        except Exception:
                            pass
                    current_obs = obs
                    continue
                else:
                    st.consecutive_post_pointer_blocks = 0

                # Phase: approval (Risk classification & Green/Amber/Red gating)
                if self._is_cancelled(st):
                    break
                risk = self.classify_action_risk(
                    act,
                    args,
                    active_window_title=obs.get("active_window", ""),
                    thought=thought,
                    target_label=target_label,
                )
                if risk["requires_approval"]:
                    pre_granted = False
                    if (
                        not st.grant_consumed
                        and risk.get("tier") == "amber"
                        and self._matches_pre_approval_grant(st.pre_approval_grant, risk)
                    ):
                        pre_granted = True
                        st.grant_consumed = True
                        self._write_audit({"event": "pre_approval_consumed", "job_id": jid, "action": act, "preview": risk.get("preview", "")})

                    if not pre_granted:
                        approval_id = f"apr_{uuid.uuid4().hex[:8]}"
                        approval_req = {
                            "approval_id": approval_id,
                            "job_id": jid,
                            "step": step_num,
                            "tier": risk["tier"],
                            "category": risk["category"],
                            "action": act,
                            "args": copy.deepcopy(args),
                            "target_label": target_label,
                            "reason": risk["reason"],
                            "preview": risk["preview"],
                            "unattended": st.unattended,
                        }
                        outcome = self._wait_for_approval(st, approval_req, on_approval_callback=on_approval_callback)
                        if outcome == "cancelled" or self._is_cancelled(st):
                            break
                        if outcome == "rejected":
                            step_timing = self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms)
                            step_rec = {
                                "step": step_num,
                                "action": act,
                                "args": copy.deepcopy(args),
                                "thought": thought,
                                "tier": risk["tier"],
                                "risk_tier": risk["tier"],
                                "status": "rejected",
                                "summary": f"Skipped after user rejected: {risk['preview']}",
                                "result": {"status": "rejected"},
                                "mark_id": mark_id,
                                "target_label": target_label,
                                "element_type": element_type,
                                "window_title": window_title,
                                "coord_source": coord_source,
                                "resolved_x": resolved_x,
                                "resolved_y": resolved_y,
                                "node_cursor": None,
                                "pointer_mismatch": False,
                                "verification": "skipped",
                                "screen_changed": False,
                                "dhash_distance": 0,
                                "change_ratio": 0.0,
                                "retry_reason": "Rejected by owner",
                                "reflection": "",
                                "repair_attempted": repair_attempted,
                                "train_mode": eff_train_mode,
                                "timing": copy.deepcopy(step_timing),
                                "timestamp": _utc_now_iso(),
                            }
                            st.steps.append(step_rec)
                            st.summary = "Action rejected by user — paused for new instructions."
                            self._sync_task_client(st)
                            self._write_audit(self._build_step_audit_entry(
                                job_id=jid,
                                step=step_num,
                                action=act,
                                args=args,
                                risk_tier=risk["tier"],
                                status="rejected",
                                verification="skipped",
                                coord_source=coord_source,
                                resolved_x=resolved_x,
                                resolved_y=resolved_y,
                                node_cursor=None,
                                pointer_mismatch=False,
                                repair_attempted=repair_attempted,
                                timing=step_timing,
                            ))
                            if on_step_callback:
                                try:
                                    on_step_callback(jid, copy.deepcopy(step_rec))
                                except Exception:
                                    pass
                            if not self._wait_while_paused(st):
                                break
                            current_obs = None
                            continue

                # Phase: execute
                if self._is_cancelled(st):
                    break
                with _timed_phase(timings, "execute"):
                    res = self._execute_action(
                        act,
                        args,
                        obs,
                        cancel_event=st.cancel_event,
                        resolved_target=resolved_pointer,
                    )
                if self._is_cancelled(st):
                    break
                ok = res.get("status") != "error"

                if isinstance(res, dict):
                    cx_raw = res.get("cursor_x")
                    cy_raw = res.get("cursor_y")
                    if (cx_raw is None or cy_raw is None) and isinstance(res.get("cursor"), dict):
                        cx_raw = res["cursor"].get("x")
                        cy_raw = res["cursor"].get("y")
                    cx_val = self._parse_coord(cx_raw)
                    cy_val = self._parse_coord(cy_raw)
                    if cx_val is not None and cy_val is not None:
                        node_cursor = {"x": cx_val, "y": cy_val}
                    if act in POINTER_ACTIONS and ok and node_cursor is not None:
                        if "pointer_mismatch" in res:
                            pointer_mismatch = bool(res.get("pointer_mismatch"))
                        elif not (resolved_pointer and resolved_pointer.get("at_current")):
                            tx = self._parse_coord(res.get("x2") if act == "drag" else res.get("x"))
                            ty = self._parse_coord(res.get("y2") if act == "drag" else res.get("y"))
                            if tx is None or ty is None:
                                if act == "drag" and resolved_pointer:
                                    tx = resolved_pointer.get("x2")
                                    ty = resolved_pointer.get("y2")
                                else:
                                    tx = resolved_x
                                    ty = resolved_y
                            if tx is not None and ty is not None:
                                pointer_mismatch = (
                                    abs(node_cursor["x"] - int(tx)) > 8
                                    or abs(node_cursor["y"] - int(ty)) > 8
                                )

                # Phase: settle + post-action observation (captured once, reused on next iteration)
                if self._is_cancelled(st):
                    break
                if act == "wait":
                    after_img = None
                    if self.gui and hasattr(self.gui, "capture_screenshot"):
                        with _timed_phase(timings, "settle"):
                            try:
                                cap_kw = _filter_kwargs_for_callable(
                                    self.gui.capture_screenshot,
                                    {"include_cursor": True},
                                )
                                after_img = self.gui.capture_screenshot(**cap_kw)
                            except Exception:
                                after_img = None
                    post_obs_timings: Dict[str, float] = {}
                    with _timed_phase(post_obs_timings, "obs_call"):
                        after_obs = self._observe(screenshot=after_img, skip_capture=(after_img is None))
                else:
                    with _timed_phase(timings, "settle"):
                        after_img = self._capture_settled(
                            timeout=1.5,
                            interval=0.25,
                            cancel_event=st.cancel_event,
                        )
                    if self._is_cancelled(st):
                        break
                    post_obs_timings = {}
                    with _timed_phase(post_obs_timings, "obs_call"):
                        after_obs = self._observe(screenshot=after_img, skip_capture=(after_img is None))
                if self._is_cancelled(st):
                    break

                post_t = after_obs.get("obs_timing") if isinstance(after_obs, dict) else None
                if isinstance(post_t, dict):
                    timings["ocr"] = round(timings["ocr"] + float(post_t.get("ocr", 0.0)), 2)
                    timings["som"] = round(timings["som"] + float(post_t.get("som", 0.0)), 2)
                else:
                    timings["ocr"] = round(timings["ocr"] + float(post_obs_timings.get("obs_call", 0.0)), 2)

                # Phase: verify (Post-action perceptual verification & trial-and-error reflexion)
                with _timed_phase(timings, "verify"):
                    diff: Dict[str, Any] = {
                        "changed": False,
                        "score": 0.0,
                        "change_ratio": 0.0,
                        "mean_abs_diff": 0.0,
                        "max_tile_diff": 0.0,
                        "dhash_distance": 0,
                        "identical_frames": True,
                    }
                    if obs.get("screenshot") is not None and after_obs.get("screenshot") is not None:
                        try:
                            mask_boxes = self._build_cursor_mask_boxes(obs, after_obs, node_cursor)
                            diff_kw: Dict[str, Any] = {
                                "change_ratio_threshold": self.diff_change_threshold,
                            }
                            if mask_boxes:
                                diff_kw["mask_boxes"] = mask_boxes
                            filtered_diff_kw = _filter_kwargs_for_callable(compute_screen_diff, diff_kw)
                            diff = compute_screen_diff(
                                obs.get("screenshot"),
                                after_obs.get("screenshot"),
                                **filtered_diff_kw,
                            )
                        except Exception:
                            pass
                    screen_changed = bool(diff.get("changed"))
                    dhash_distance = int(diff.get("dhash_distance") or 0)
                    change_ratio = float(diff.get("change_ratio") or 0.0)
                    win_changed = bool(
                        after_obs.get("active_window")
                        and after_obs.get("active_window") != obs.get("active_window")
                    )
                    ocr_changed = bool(
                        after_obs.get("ocr_text")
                        and after_obs.get("ocr_text") != obs.get("ocr_text")
                    )
                    any_change = screen_changed or win_changed or ocr_changed

                    verification = "verified"
                    retry_reason = ""
                    reflection = ""

                    if not ok:
                        verification = "error"
                        err_msg = str(res.get("message") or res.get("error") or f"Action {act} failed")
                        retry_reason = err_msg
                        reflection = f"{act} failed ({err_msg}); avoiding identical retry."
                        if act in POINTER_ACTIONS:
                            st.last_pointer_outcome = "error"
                        st.failed_attempts.append({
                            "screen_dhash": obs.get("screen_dhash", ""),
                            "action": act,
                            "target_key": target_key,
                            "target_label": target_label,
                            "reason": retry_reason,
                        })
                        st.failure_lessons.append(reflection)
                        consecutive_failures += 1
                        consecutive_no_change = 0
                    elif pointer_mismatch:
                        ok = False
                        verification = "pointer_mismatch"
                        tx_disp = (
                            resolved_pointer.get("x2")
                            if (act == "drag" and resolved_pointer)
                            else resolved_x
                        )
                        ty_disp = (
                            resolved_pointer.get("y2")
                            if (act == "drag" and resolved_pointer)
                            else resolved_y
                        )
                        cur_disp = f"({node_cursor['x']}, {node_cursor['y']})" if node_cursor else "unknown"
                        retry_reason = (
                            f"pointer_mismatch: expected ({tx_disp}, {ty_disp}), node cursor at {cur_disp}"
                        )
                        reflection = (
                            f"{act} pointer_mismatch (cursor at {cur_disp} instead of "
                            f"({tx_disp}, {ty_disp})); re-grounding target."
                        )
                        st.last_pointer_outcome = "pointer_mismatch"
                        st.failed_attempts.append({
                            "screen_dhash": obs.get("screen_dhash", ""),
                            "action": act,
                            "target_key": target_key,
                            "target_label": target_label,
                            "reason": retry_reason,
                        })
                        if reflection not in st.failure_lessons:
                            st.failure_lessons.append(reflection)
                        consecutive_failures += 1
                        consecutive_no_change = 0
                    elif (
                        act in _VERIFIED_UI_ACTIONS
                        and obs.get("screenshot") is not None
                        and after_obs.get("screenshot") is not None
                        and not any_change
                    ):
                        verification = "no_change"
                        retry_reason = f"No visual, OCR, or window change after {act}"
                        desc_target = f"'{target_label}'" if target_label else (target_key or act)
                        reflection = f"Tried {act} on {desc_target} with no visible change; will try a different target or strategy."
                        if act in POINTER_ACTIONS:
                            st.last_pointer_outcome = "no_change"
                        st.failed_attempts.append({
                            "screen_dhash": obs.get("screen_dhash", ""),
                            "action": act,
                            "target_key": target_key,
                            "target_label": target_label,
                            "reason": retry_reason,
                        })
                        if reflection not in st.failure_lessons:
                            st.failure_lessons.append(reflection)
                        consecutive_failures = 0
                        consecutive_no_change += 1
                    elif act in ("wait", "hover", "move") and not any_change:
                        verification = "skipped"
                        if act in POINTER_ACTIONS:
                            st.last_pointer_outcome = ""
                        consecutive_failures = 0
                        consecutive_no_change = 0
                    else:
                        verification = "verified"
                        if act in POINTER_ACTIONS or act in ("launch_app", "open_url", "focus_window"):
                            st.last_pointer_outcome = ""
                        consecutive_failures = 0
                        consecutive_no_change = 0

                if not ok:
                    step_status = "error"
                elif act in POINTER_ACTIONS and verification == "no_change":
                    step_status = "no_change"
                else:
                    step_status = "success"

                step_timing = self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms)
                post_observe_err = str(after_obs.get("observe_error") or "").strip() if isinstance(after_obs, dict) else ""

                # Pre-compute post_progress + wait up to submit_poll_timeout_sec if submit-type action needs load time (Part 10.1)
                post_progress = self._goal_progress_check(clean_goal, after_obs, st.steps)
                if (
                    ok
                    and not post_observe_err
                    and not self._is_cancelled(st)
                    and not post_progress.get("all_satisfied")
                    and not post_progress.get("inconclusive")
                    and not self._detect_password_prompt(after_obs)
                    and self._is_submit_action(act, args, target_label, element_type, st.steps)
                ):
                    with _timed_phase(timings, "settle"):
                        after_obs, post_progress, poll_changed = self._poll_after_submit(
                            clean_goal=clean_goal,
                            st=st,
                            after_obs=after_obs,
                            node_cursor=node_cursor,
                        )
                    if poll_changed:
                        post_observe_err = str(after_obs.get("observe_error") or "").strip() if isinstance(after_obs, dict) else ""
                        win_changed = bool(
                            after_obs.get("active_window")
                            and after_obs.get("active_window") != obs.get("active_window")
                        )
                        ocr_changed = bool(
                            after_obs.get("ocr_text")
                            and after_obs.get("ocr_text") != obs.get("ocr_text")
                        )
                        if win_changed or ocr_changed or post_progress.get("all_satisfied"):
                            screen_changed = True
                            if verification == "no_change":
                                verification = "verified"
                                step_status = "success"
                                retry_reason = ""
                                reflection = ""
                                if act in POINTER_ACTIONS:
                                    st.last_pointer_outcome = ""
                                consecutive_no_change = 0
                    step_timing = self._build_step_timing(timings, plan, step_t0, skill_lookup_extra_ms=step_skill_extra_ms)

                goal_check_audit = self._format_goal_check_audit(post_progress)
                if verification == "verified" and act in POINTER_ACTIONS and resolved_x is not None and resolved_y is not None:
                    st.last_verified_pointer = {
                        "x": int(resolved_x),
                        "y": int(resolved_y),
                        "target_label": str(target_label or "").strip().lower(),
                        "satisfied_count": int(post_progress.get("satisfied_count", 0) or 0),
                    }
                    st.repeat_after_success_replanned = False
                elif step_status == "success" and act not in POINTER_ACTIONS and act != "wait":
                    st.last_verified_pointer = None
                    st.repeat_after_success_replanned = False
                combined_obs_err = step_observe_error or post_observe_err
                safe_step_args = (
                    self._sanitize_audit_args(act, args)
                    if (
                        act in ("type_text", "paste_text")
                        and (
                            res.get("error") == "password_prompt_blocked"
                            or _CREDENTIAL_RE.search(f"{thought} {target_label} {args.get('target_field', '')}")
                            or any(k in _SENSITIVE_AUDIT_KEYS and k not in ("text", "message", "follow_text") for k in args)
                        )
                    )
                    else copy.deepcopy(args)
                )
                step_rec = {
                    "step": step_num,
                    "action": act,
                    "tag": tag,
                    "args": safe_step_args,
                    "thought": thought,
                    "tier": risk["tier"],
                    "risk_tier": risk["tier"],
                    "status": step_status,
                    "result": copy.deepcopy(res),
                    "plan_failure_reason": plan_failure_reason,
                    "plan_failure_detail": plan_failure_detail,
                    "observe_error": combined_obs_err,
                    "active_window": after_obs.get("active_window") or obs.get("active_window", ""),
                    "mark_id": mark_id,
                    "target_label": target_label,
                    "element_type": element_type,
                    "window_title": window_title or str(after_obs.get("active_window") or ""),
                    "coord_source": coord_source,
                    "resolved_x": resolved_x,
                    "resolved_y": resolved_y,
                    "node_cursor": copy.deepcopy(node_cursor),
                    "pointer_mismatch": bool(pointer_mismatch),
                    "verification": verification,
                    "screen_changed": screen_changed,
                    "dhash_distance": dhash_distance,
                    "change_ratio": change_ratio,
                    "retry_reason": retry_reason,
                    "reflection": reflection,
                    "repair_attempted": repair_attempted,
                    "repair_target": copy.deepcopy(repair_target),
                    "repair_reason": repair_reason,
                    "goal_check": copy.deepcopy(goal_check_audit),
                    "train_mode": eff_train_mode,
                    "max_steps": st.max_steps,
                    "timing": copy.deepcopy(step_timing),
                    "timestamp": _utc_now_iso(),
                }
                st.steps.append(step_rec)
                st.summary = thought or f"Step {step_num}: {act}"
                self._write_audit(self._build_step_audit_entry(
                    job_id=jid,
                    step=step_num,
                    action=act,
                    args=args,
                    risk_tier=risk["tier"],
                    status=step_rec["status"],
                    verification=verification,
                    coord_source=coord_source,
                    resolved_x=resolved_x,
                    resolved_y=resolved_y,
                    node_cursor=node_cursor,
                    pointer_mismatch=bool(pointer_mismatch),
                    repair_attempted=repair_attempted,
                    repair_target=repair_target,
                    repair_reason=repair_reason,
                    timing=step_timing,
                    plan_failure_reason=plan_failure_reason,
                    plan_failure_detail=plan_failure_detail,
                    observe_error=combined_obs_err,
                    goal_check=goal_check_audit,
                ))

                if on_step_callback:
                    try:
                        on_step_callback(jid, copy.deepcopy(step_rec))
                    except Exception:
                        pass

                current_obs = None if post_observe_err else after_obs

                # Cooperative Pause-After-Current-Step boundary!
                if st.pause_after_step and not self._is_cancelled(st):
                    with st.cond:
                        st.pause_after_step = False
                        st.paused = True
                        st.status = JobStatus.PAUSED.value
                        st.summary = f"Paused after step {step_num} ({act}). Ready for your instruction or Resume."
                    if self.gui and hasattr(self.gui, "release_all_inputs"):
                        try:
                            self.gui.release_all_inputs()
                        except Exception:
                            pass
                    if self.task_client and hasattr(self.task_client, "pause_task"):
                        try:
                            self.task_client.pause_task(jid, after_current_step=False, reason=st.summary)
                        except Exception:
                            pass
                    self._sync_task_client(st)
                    self._write_audit({"event": "paused_after_step", "job_id": jid, "step": step_num})
                    if not self._wait_while_paused(st):
                        break
                    current_obs = None

                # Phase: post-step goal completion check (Part 9.1 + 10.1)
                if (
                    ok
                    and not post_observe_err
                    and not self._is_cancelled(st)
                    and not st.paused
                    and act not in ("needs_help", "done")
                    and not self._detect_password_prompt(after_obs)
                ):
                    post_progress = self._goal_progress_check(clean_goal, after_obs, st.steps)
                    post_win_title = str(after_obs.get("active_window") or window_title or "").strip()
                    if post_progress.get("all_satisfied"):
                        status_tag, verify_reason = self._verify_done_post_condition(
                            clean_goal,
                            after_obs,
                            st,
                            {"action": "done", "summary": f"Goal reached at step {step_num}"},
                            post_condition=eff_post_condition,
                        )
                        if status_tag != "failed":
                            is_v = status_tag == "verified"
                            goal_done_summary = f"Goal reached at step {step_num}: {clean_goal}"
                            return self._finalize_completed_goal(
                                jid=jid,
                                clean_goal=clean_goal,
                                step_num=step_num,
                                st=st,
                                done_summary=goal_done_summary,
                                is_verified=is_v,
                                verify_reason=verify_reason,
                                window_title=post_win_title,
                                step_timing=step_timing,
                                eff_train_mode=eff_train_mode,
                                eff_post_condition=eff_post_condition,
                                save_skill_allowed=is_v,
                                goal_reached_auto=True,
                                thought=f"Goal reached at step {step_num}",
                                on_step_callback=on_step_callback,
                            )
                    elif act != "wait" and post_progress.get("inconclusive") and (step_num % 3 == 0):
                        judge = self._judge_goal_completion(clean_goal, after_obs, st.steps, st)
                        if isinstance(judge, dict) and judge.get("complete") is True:
                            j_reason = str(judge.get("reason") or "Completion judge confirmed goal").strip()
                            judge_summary = f"Unverified completion: {j_reason}"
                            return self._finalize_completed_goal(
                                jid=jid,
                                clean_goal=clean_goal,
                                step_num=step_num,
                                st=st,
                                done_summary=judge_summary,
                                is_verified=False,
                                verify_reason=j_reason,
                                window_title=post_win_title,
                                step_timing=step_timing,
                                eff_train_mode=eff_train_mode,
                                eff_post_condition=eff_post_condition,
                                save_skill_allowed=False,
                                goal_reached_auto=True,
                                thought=f"Completion judge at step {step_num}: {j_reason}",
                                on_step_callback=on_step_callback,
                            )

                # Phase: rolling 6-action loop & stagnation detection (Part 9.2)
                loop_kind_this_step: Optional[str] = None
                if not self._is_cancelled(st) and not st.paused and act not in ("needs_help", "done"):
                    sig = self._build_action_sig(
                        act,
                        args,
                        target_label=target_label,
                        resolved_x=resolved_x,
                        resolved_y=resolved_y,
                    )
                    st.recent_action_sigs = (st.recent_action_sigs + [sig])[-6:]
                    loop_kind = self._detect_action_loop(st.recent_action_sigs)
                    if loop_kind:
                        loop_kind_this_step = loop_kind
                        st.loop_detected_count += 1
                        if not st.loop_replan_injected:
                            st.loop_replan_injected = True
                            loop_warn = "you are repeating; if the goal is already achieved return done, otherwise choose a different strategy"
                            with st.cond:
                                st.steering_queue.append(loop_warn)
                            if loop_warn not in st.failure_lessons:
                                st.failure_lessons.append(loop_warn)
                            self._write_audit({
                                "event": "loop_warning",
                                "job_id": jid,
                                "step": step_num,
                                "loop_kind": loop_kind,
                                "recent_actions": [list(x) for x in st.recent_action_sigs],
                            })
                            self._consult_cloud_coach(
                                st,
                                trigger="loop_warning",
                                obs=after_obs,
                                step_num=step_num,
                                detail=loop_kind,
                            )
                        else:
                            judge = (
                                None
                                if self._detect_password_prompt(after_obs)
                                else self._judge_goal_completion(clean_goal, after_obs, st.steps, st)
                            )
                            if isinstance(judge, dict) and judge.get("complete") is True:
                                j_reason = str(judge.get("reason") or "Completion judge confirmed goal on repeat").strip()
                                return self._finalize_completed_goal(
                                    jid=jid,
                                    clean_goal=clean_goal,
                                    step_num=step_num,
                                    st=st,
                                    done_summary=f"Unverified completion: {j_reason}",
                                    is_verified=False,
                                    verify_reason=j_reason,
                                    window_title=str(after_obs.get("active_window") or window_title or ""),
                                    step_timing=step_timing,
                                    eff_train_mode=eff_train_mode,
                                    eff_post_condition=eff_post_condition,
                                    save_skill_allowed=False,
                                    goal_reached_auto=True,
                                    thought=f"Completion judge on loop at step {step_num}: {j_reason}",
                                    on_step_callback=on_step_callback,
                                )
                            resumed = self._pause_for_needs_help(
                                jid=jid,
                                step_num=step_num,
                                st=st,
                                help_msg="Loop detected: repeated actions without progress.",
                                reason="loop_detected",
                                detail=loop_kind,
                                window_title=str(after_obs.get("active_window") or window_title or ""),
                                step_timing=step_timing,
                                eff_train_mode=eff_train_mode,
                                on_step_callback=on_step_callback,
                            )
                            if not resumed:
                                break
                            st.recent_action_sigs.clear()
                            st.loop_replan_injected = False
                            current_obs = None

                # Record per-step progress snapshot & evaluate dynamic soft/hard budget (Part 9.3)
                snap_sat = 0
                try:
                    snap_sat = int(
                        (self._goal_progress_check(clean_goal, after_obs, st.steps) or {}).get("satisfied_count", 0) or 0
                    )
                except Exception:
                    snap_sat = 0
                st.progress_history.append({
                    "step": step_num,
                    "active_window": str(after_obs.get("active_window") or window_title or "").strip().lower(),
                    "ocr_set": frozenset(
                        str(x).strip().lower()
                        for x in (after_obs.get("ocr_text") or [])
                        if str(x).strip()
                    ),
                    "satisfied_subgoals": snap_sat,
                    "loop_detected": bool(loop_kind_this_step),
                    "changed_flag": bool(win_changed or ocr_changed),
                })

                if consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES and not self._is_cancelled(st):
                    with st.cond:
                        st.paused = True
                        st.status = JobStatus.PAUSED.value
                        st.summary = f"Auto-paused after {consecutive_failures} consecutive errors at step {step_num}."
                    self._sync_task_client(st)
                    if not self._wait_while_paused(st):
                        break
                    consecutive_failures = 0
                    current_obs = None
                elif consecutive_no_change >= self.MAX_CONSECUTIVE_NO_CHANGE and not self._is_cancelled(st):
                    with st.cond:
                        st.paused = True
                        st.status = JobStatus.PAUSED.value
                        st.summary = (
                            f"Auto-paused after {consecutive_no_change} steps produced no visible change at step {step_num}. "
                            "You can steer Libra or Take Over to show the next click."
                        )
                    self._sync_task_client(st)
                    if not self._wait_while_paused(st):
                        break
                    consecutive_no_change = 0
                    current_obs = None
                elif not st.paused:
                    self._sync_task_client(st)

                if (
                    step_num >= current_budget
                    and current_budget < hard_cap
                    and not self._is_cancelled(st)
                    and not st.paused
                    and self._recent_steps_made_progress(st, window=5)
                ):
                    new_budget = min(hard_cap, current_budget + 10)
                    if new_budget > current_budget:
                        current_budget = new_budget
                        st.max_steps = current_budget
                        st.budget_extensions += 1
                        self._sync_task_client(st)
                        self._write_audit({
                            "event": "budget_extended",
                            "job_id": jid,
                            "step": step_num,
                            "new_max_steps": current_budget,
                            "hard_max_steps": hard_cap,
                            "budget_extensions": st.budget_extensions,
                        })

                if self.step_delay_sec > 0 and not self._is_cancelled(st):
                    if st.cancel_event.wait(timeout=self.step_delay_sec):
                        break

            if self._is_cancelled(st):
                st.status = JobStatus.CANCELLED.value
                st.summary = st.summary or "Task cancelled."
                self._record_recalled_skill_failures(st)
                self._sync_task_client(st)
                out = {
                    "job_id": jid,
                    "status": JobStatus.CANCELLED.value,
                    "goal": clean_goal,
                    "train_mode": eff_train_mode,
                    "steps": copy.deepcopy(st.steps),
                    "failure_lessons": list(st.failure_lessons),
                    "summary": st.summary,
                    "result_artifacts": [],
                }
                with self._lock:
                    self._last_run_result = copy.deepcopy(out)
                return out

            st.status = JobStatus.FAILED.value
            st.summary = f"Timed out after reaching step limit ({current_budget}) while working on: {clean_goal}"
            self._record_recalled_skill_failures(st)
            self._sync_task_client(st, error="timed_out")
            self._write_audit({
                "event": "goal_failed",
                "job_id": jid,
                "reason": "timed_out",
                "steps": len(st.steps),
                "max_steps": current_budget,
                "hard_max_steps": hard_cap,
                "budget_extensions": st.budget_extensions,
                "summary": st.summary,
            })
            out = {
                "job_id": jid,
                "status": JobStatus.FAILED.value,
                "timed_out": True,
                "error": "max_steps_exceeded",
                "goal": clean_goal,
                "train_mode": eff_train_mode,
                "max_steps": current_budget,
                "hard_max_steps": hard_cap,
                "budget_extensions": st.budget_extensions,
                "steps": copy.deepcopy(st.steps),
                "failure_lessons": list(st.failure_lessons),
                "summary": st.summary,
                "result_artifacts": [{"type": "step_trace", "count": len(st.steps)}],
            }
            with self._lock:
                self._last_run_result = copy.deepcopy(out)
            return out
        except Exception as exc:
            st.status = JobStatus.FAILED.value
            st.summary = f"Ubuntu task failed: {exc}"
            self._record_recalled_skill_failures(st)
            self._sync_task_client(st, error=str(exc))
            self._write_audit({"event": "goal_failed", "job_id": jid, "error": str(exc)})
            out = {
                "job_id": jid,
                "status": JobStatus.FAILED.value,
                "goal": clean_goal,
                "train_mode": eff_train_mode,
                "steps": copy.deepcopy(st.steps),
                "failure_lessons": list(st.failure_lessons),
                "summary": st.summary,
                "error": str(exc),
                "result_artifacts": [],
            }
            with self._lock:
                self._last_run_result = copy.deepcopy(out)
            return out
        finally:
            if self.gui and hasattr(self.gui, "set_active_job_id"):
                try:
                    self.gui.set_active_job_id(None)
                except Exception:
                    pass
