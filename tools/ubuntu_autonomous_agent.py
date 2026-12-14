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
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.remote_task_client import JobStatus
from core.spatial import SpatialGroundingEngine, compute_screen_diff
from tools.computer_use_agent import AutonomousComputerUseAgent


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_AUDIT_LOG_PATH = os.path.join(PROJECT_ROOT, "logs", "ubuntu_agent_audit.jsonl")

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
_DESTRUCTIVE_RE = re.compile(
    r"\b(?:rm\s+-rf|mkfs|dd\s+if=|shutdown|reboot|poweroff|format\s+|sudo\s+rm|wipe|erase\s+(?:all|disk|data|account)|delete\s+(?:all|account|repo|files)|drop\s+table)\b",
    re.IGNORECASE,
)
_AMBER_LABEL_RE = re.compile(
    r"\b(?:send(?:\s+(?:message|reply|email|mail))?|submit(?:\s+form)?|post(?:\s+(?:reply|comment|update))?|publish|pay\s+now|confirm\s+purchase|checkout|place\s+order|buy\s+now)\b",
    re.IGNORECASE,
)
_KNOWN_POST_CONDITION_APPS: Dict[str, Tuple[str, ...]] = {
    "discord": ("discord",),
    "whatsapp": ("whatsapp",),
    "youtube": ("youtube",),
    "chrome": ("chrome", "chromium"),
    "github": ("github",),
    "google": ("google",),
    "files": ("files", "thunar", "nautilus", "dolphin", "pcmanfm", "file manager"),
    "terminal": ("terminal", "xfce4-terminal", "gnome-terminal", "konsole", "xterm", "bash", "zsh"),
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
    summary: str = ""
    matched_skills: List[Dict[str, Any]] = field(default_factory=list)
    failed_attempts: List[Dict[str, Any]] = field(default_factory=list)
    failure_lessons: List[str] = field(default_factory=list)
    takeover_before_summary: str = ""
    last_obs_summary: str = ""
    consecutive_planner_failures: int = 0
    skill_decay_recorded: bool = False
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
        train_mode: bool = False,
        planner_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        ollama_host: str = "http://localhost:11434",
        planner_model: str = "qwen3:8b",
        use_llm_planner: bool = True,
        audit_log_path: Optional[str] = None,
        wait_poll_sec: float = 0.05,
        step_delay_sec: float = 0.15,
    ):
        self.gui = gui_control
        self.spatial = spatial
        self.model_mgr = model_mgr
        self.task_client = task_client
        self.connector_registry = connector_registry
        self.memory = memory
        self.skill_memory = skill_memory
        self.train_mode = bool(train_mode)
        self.planner_fn = planner_fn
        self.ollama_host = ollama_host.rstrip("/")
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
        mark_dict: Dict[int, Dict[str, Any]] = {}
        catalog_text = ""
        som_image_b64 = ""
        screen_dhash = ""
        obs_timings: Dict[str, float] = {"capture": 0.0, "ocr": 0.0, "som": 0.0}

        if active_window is not None:
            active_title = self.sanitize_screen_text(active_window)
        elif self.gui and hasattr(self.gui, "get_active_window_title"):
            try:
                active_title = self.sanitize_screen_text(self.gui.get_active_window_title() or "")
            except Exception:
                pass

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
            except Exception:
                pass

        if screenshot is None and not skip_capture and self.gui and hasattr(self.gui, "capture_screenshot"):
            with _timed_phase(obs_timings, "capture"):
                try:
                    screenshot = self.gui.capture_screenshot()
                except Exception:
                    screenshot = None

        if screenshot is not None:
            try:
                if self.spatial and hasattr(self.spatial, "compute_frame_dhash"):
                    screen_dhash = str(self.spatial.compute_frame_dhash(screenshot) or "")
                else:
                    screen_dhash = str(SpatialGroundingEngine._compute_dhash_str(screenshot) or "")
            except Exception:
                screen_dhash = ""

        if self.spatial and screenshot is not None:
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
                        for row in (ann.get("ocr_items") or [])[:35]:
                            txt = self.sanitize_screen_text(row.get("text", "")) if isinstance(row, dict) else self.sanitize_screen_text(str(row))
                            if txt:
                                ocr_items.append(txt)
                        used_annotated = True
                except Exception:
                    pass

            if not used_annotated:
                raw_ocr_rows: List[Dict[str, Any]] = []
                if hasattr(self.spatial, "extract_screen_text_ocr"):
                    with _timed_phase(obs_timings, "ocr"):
                        try:
                            raw_ocr_rows = self.spatial.extract_screen_text_ocr(screenshot) or []
                            for row in raw_ocr_rows[:35]:
                                txt = self.sanitize_screen_text(row.get("text", ""))
                                if txt:
                                    ocr_items.append(txt)
                        except Exception:
                            pass
                if hasattr(self.spatial, "capture_and_annotate"):
                    with _timed_phase(obs_timings, "som"):
                        try:
                            ca_kw = _filter_kwargs_for_callable(
                                self.spatial.capture_and_annotate,
                                {"mode": "som", "screenshot_img": screenshot, "ocr_items": raw_ocr_rows},
                            )
                            _, mark_dict = self.spatial.capture_and_annotate(**ca_kw)
                        except Exception:
                            pass

            if not catalog_text and mark_dict and hasattr(self.spatial, "format_marks_catalog"):
                try:
                    catalog_text = str(self.spatial.format_marks_catalog(mark_dict) or "")
                except Exception:
                    pass

        return {
            "active_window": active_title,
            "windows": win_list,
            "screenshot": screenshot,
            "ocr_text": ocr_items,
            "marks": mark_dict,
            "catalog_text": catalog_text,
            "som_image_b64": som_image_b64,
            "screen_dhash": screen_dhash,
            "obs_timing": {
                "capture": obs_timings["capture"],
                "ocr": obs_timings["ocr"],
                "som": obs_timings["som"],
            },
        }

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
        try:
            prev = self.gui.capture_screenshot()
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
                curr = self.gui.capture_screenshot()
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

        if "mark_id" in args and args.get("mark_id") is not None:
            try:
                mark_id = int(args["mark_id"])
                target_key = f"mark:{mark_id}"
                if mark_id in marks and not target_label:
                    target_label = str(marks[mark_id].get("name") or "").strip()
            except (ValueError, TypeError):
                mark_id = None
        elif args.get("x") is not None and args.get("y") is not None:
            try:
                px = int(args["x"])
                py = int(args["y"])
                target_key = f"xy:{px // 12},{py // 12}"
                if not target_label and marks:
                    for mid, mdata in marks.items():
                        bx, by, bw, bh = mdata.get("bbox", (0, 0, 0, 0))
                        if bx <= px <= (bx + bw) and by <= py <= (by + bh):
                            mark_id = int(mid)
                            target_label = str(mdata.get("name") or "").strip()
                            break
            except (ValueError, TypeError):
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

    def _maybe_repair_repeated_failure(
        self,
        plan: Dict[str, Any],
        obs: Dict[str, Any],
        st: _JobControlState,
    ) -> Tuple[Dict[str, Any], bool]:
        """
        Detects when the planner repeats an identical action+target on an unchanged
        screen that already produced `no_change` or `error`, and substitutes a safe repair step.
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
            for meta_k in ("load_duration_ms", "total_duration_ms", "model_used"):
                if meta_k in plan:
                    repaired[meta_k] = plan[meta_k]
            return repaired

        # 1. If a foreign modal/popup took window focus vs previous verified step, try dismissing with Ctrl+W/Esc
        prev_wins = [h.get("active_window") for h in st.steps if h.get("status") == "success" and h.get("active_window")]
        cur_win = str(obs.get("active_window") or "").strip()
        if prev_wins and cur_win and cur_win != prev_wins[-1] and any(k in cur_win.lower() for k in ("popup", "untitled", "ad", "sign in", "consent")):
            return (
                _with_plan_meta({
                    "thought": f"Closing unexpected popup window '{cur_win}' after repeated failure.",
                    "action": "hotkey",
                    "args": {"keys": ["ctrl", "w"]},
                }),
                True,
            )

        # 2. Try an alternate unused SoM mark with similar semantic label or role
        if marks:
            tried_marks = {
                fa.get("target_key")
                for fa in st.failed_attempts
                if fa.get("screen_dhash") == dhash
            }
            orig_type = str(marks.get(mark_id, {}).get("type") or "") if mark_id is not None else ""
            orig_tokens = {w for w in re.findall(r"[a-z0-9]{2,}", target_label.lower())}
            best_alt: Optional[Tuple[int, int, Dict[str, Any]]] = None
            for cand_id, cand in marks.items():
                if f"mark:{cand_id}" in tried_marks:
                    continue
                c_name = str(cand.get("name") or "").lower()
                c_tokens = {w for w in re.findall(r"[a-z0-9]{2,}", c_name)}
                score = len(orig_tokens & c_tokens) * 3
                if orig_type and cand.get("type") == orig_type:
                    score += 1
                if score > 0 and (best_alt is None or score > best_alt[0]):
                    best_alt = (score, int(cand_id), cand)
            if best_alt is not None:
                _, alt_id, alt_data = best_alt
                return (
                    _with_plan_meta({
                        "thought": f"Retrying alternate SoM element [{alt_id}] '{alt_data.get('name', '')}' after '{target_label}' had no screen change.",
                        "action": "click_mark",
                        "args": {"mark_id": alt_id},
                    }),
                    True,
                )

        # 3. Slight coordinate offset retry if we know coordinates
        cx: Optional[int] = None
        cy: Optional[int] = None
        if mark_id is not None and mark_id in marks:
            cx = int(marks[mark_id].get("center_x", 0))
            cy = int(marks[mark_id].get("center_y", 0))
        elif args.get("x") is not None and args.get("y") is not None:
            cx = int(args["x"])
            cy = int(args["y"])

        if cx is not None and cy is not None:
            offset_key = f"xy:{(cx + 18) // 12},{(cy + 8) // 12}"
            if not any(fa.get("screen_dhash") == dhash and fa.get("target_key") == offset_key for fa in st.failed_attempts):
                return (
                    _with_plan_meta({
                        "thought": f"Trying slight cursor offset ({cx + 18}, {cy + 8}) after no change at ({cx}, {cy}).",
                        "action": "click",
                        "args": {"x": cx + 18, "y": cy + 8, "move_duration": 0.25, "hover_delay": 0.1},
                    }),
                    True,
                )

        # 4. Last automatic repair: scroll to reveal elements cleanly
        return (
            _with_plan_meta({
                "thought": "Scrolling slightly to bring interactive UI targets into view after repeated misses.",
                "action": "scroll",
                "args": {"clicks": -3},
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
            "train_mode": bool(train_mode),
        }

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

        if self.planner_fn is not None:
            planned = self.planner_fn(plan_ctx)
            if isinstance(planned, dict) and planned.get("action"):
                _reset_failures()
                return planned

        # Fast-path deterministic messaging goals without waiting on LLM roundtrip when no custom steering/skill changed goal
        if not steering and not matched_skills and self.parse_messaging_goal(goal) is not None:
            _reset_failures()
            return self._build_heuristic_plan(goal, step_idx, history, obs)

        if self.use_llm_planner:
            if st is not None and self._is_cancelled(st):
                return {"action": "wait", "args": {"seconds": 0.0}}
            plan_timeout = 60.0 if not self._planner_warm else 20.0
            vlm_plan = None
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
                        "timeout": plan_timeout,
                    }
                    if st is not None:
                        candidate_kwargs["cancel_event"] = st.cancel_event
                    call_kwargs = _filter_kwargs_for_callable(
                        self.model_mgr.plan_ubuntu_vision_step,
                        candidate_kwargs,
                    )
                    vlm_plan = self.model_mgr.plan_ubuntu_vision_step(goal, **call_kwargs)
                except Exception:
                    vlm_plan = None

            if st is not None and self._is_cancelled(st):
                return {"action": "wait", "args": {"seconds": 0.0}}

            if isinstance(vlm_plan, dict) and vlm_plan.get("action") in ALLOWED_AUTONOMOUS_ACTIONS:
                self._planner_warm = True
                _reset_failures()
                return vlm_plan

            failures = _record_failure()
            if failures == 1:
                return {
                    "thought": "Planner unavailable; waiting briefly to retry.",
                    "action": "wait",
                    "args": {"seconds": 1.0},
                }
            return {
                "action": "needs_help",
                "summary": "Planner unavailable or returned invalid output",
            }

        return self._build_heuristic_plan(goal, step_idx, history, obs)

    # ------------------------------------------------------------------
    # Action Execution on Ubuntu Hands
    # ------------------------------------------------------------------

    def _resolve_mark_xy(self, mark_id: Any, obs: Dict[str, Any]) -> Tuple[Optional[int], Optional[int], str]:
        try:
            mid = int(mark_id)
        except (ValueError, TypeError):
            return None, None, ""
        marks = obs.get("marks") if isinstance(obs.get("marks"), dict) else {}
        target = marks.get(mid)
        if not target:
            return None, None, ""
        return target.get("center_x"), target.get("center_y"), str(target.get("name") or "")

    def _execute_action(
        self,
        action: str,
        args: Dict[str, Any],
        obs: Dict[str, Any],
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        if self.gui is None:
            return {"status": "error", "message": "Remote Ubuntu GUI agent is not connected."}

        act = str(action or "").strip().lower()
        params = args if isinstance(args, dict) else {}
        is_remote = bool(getattr(self.gui, "is_remote", False))
        default_move_dur = 0.28 if is_remote else 0.0
        default_hover_dly = 0.08 if is_remote else 0.0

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
            x, y = params.get("x"), params.get("y")
            if (x is None or y is None) and params.get("mark_id") is not None:
                x, y, _ = self._resolve_mark_xy(params.get("mark_id"), obs)
            if x is None or y is None:
                return {"status": "error", "message": "move requires valid x, y or mark_id."}
            dur = float(params.get("duration", 0.3))
            if hasattr(self.gui, "move"):
                return self.gui.move(int(x), int(y), duration=dur)
            return {"status": "error", "message": "Remote GUI agent does not support move."}

        if act == "hover":
            if params.get("mark_id") is not None and hasattr(self.gui, "hover_mark"):
                mid = int(params["mark_id"])
                dur = float(params.get("duration", 0.35))
                dwell = float(params.get("dwell_sec", 0.25))
                return self.gui.hover_mark(mid, obs.get("marks") or {}, duration=dur, dwell_sec=dwell)
            x, y = params.get("x"), params.get("y")
            if (x is None or y is None) and params.get("mark_id") is not None:
                x, y, _ = self._resolve_mark_xy(params.get("mark_id"), obs)
            if x is None or y is None:
                return {"status": "error", "message": "hover requires valid x, y or mark_id."}
            dur = float(params.get("duration", 0.35))
            dwell = float(params.get("dwell_sec", 0.25))
            if hasattr(self.gui, "hover"):
                return self.gui.hover(int(x), int(y), duration=dur, dwell_sec=dwell)
            if hasattr(self.gui, "move"):
                return self.gui.move(int(x), int(y), duration=dur)
            return {"status": "success", "action": "hover", "fallback": "noop"}

        if act == "click":
            cand = {
                "x": params.get("x"),
                "y": params.get("y"),
                "button": str(params.get("button") or "left"),
                "clicks": int(params.get("clicks", 1)),
                "move_duration": float(params.get("move_duration", default_move_dur)),
                "hover_delay": float(params.get("hover_delay", default_hover_dly)),
            }
            kw = _filter_kwargs_for_callable(self.gui.click, cand)
            return self.gui.click(**kw)

        if act == "double_click":
            x, y = params.get("x"), params.get("y")
            if (x is None or y is None) and params.get("mark_id") is not None:
                x, y, _ = self._resolve_mark_xy(params.get("mark_id"), obs)
            move_dur = float(params.get("move_duration", default_move_dur))
            hover_dly = float(params.get("hover_delay", default_hover_dly))
            if hasattr(self.gui, "double_click"):
                cand = {"x": x, "y": y, "button": str(params.get("button") or "left"), "move_duration": move_dur, "hover_delay": hover_dly}
                kw = _filter_kwargs_for_callable(self.gui.double_click, cand)
                return self.gui.double_click(**kw)
            cand = {"x": x, "y": y, "button": str(params.get("button") or "left"), "clicks": 2, "move_duration": move_dur, "hover_delay": hover_dly}
            kw = _filter_kwargs_for_callable(self.gui.click, cand)
            return self.gui.click(**kw)

        if act == "right_click":
            x, y = params.get("x"), params.get("y")
            if (x is None or y is None) and params.get("mark_id") is not None:
                x, y, _ = self._resolve_mark_xy(params.get("mark_id"), obs)
            move_dur = float(params.get("move_duration", default_move_dur))
            hover_dly = float(params.get("hover_delay", default_hover_dly))
            if hasattr(self.gui, "right_click"):
                cand = {"x": x, "y": y, "move_duration": move_dur, "hover_delay": hover_dly}
                kw = _filter_kwargs_for_callable(self.gui.right_click, cand)
                return self.gui.right_click(**kw)
            cand = {"x": x, "y": y, "button": "right", "clicks": 1, "move_duration": move_dur, "hover_delay": hover_dly}
            kw = _filter_kwargs_for_callable(self.gui.click, cand)
            return self.gui.click(**kw)

        if act == "drag":
            if hasattr(self.gui, "drag"):
                return self.gui.drag(
                    int(params.get("x1", 0)),
                    int(params.get("y1", 0)),
                    int(params.get("x2", 0)),
                    int(params.get("y2", 0)),
                    duration=float(params.get("duration", 0.3)),
                    button=str(params.get("button") or "left"),
                )
            return {"status": "error", "message": "Remote GUI agent does not support drag."}

        if act == "click_mark":
            mid = int(params.get("mark_id", 0))
            marks = obs.get("marks") or {}
            cand = {
                "button": str(params.get("button") or "left"),
                "clicks": int(params.get("clicks", 1)),
                "move_duration": float(params.get("move_duration", default_move_dur)),
                "hover_delay": float(params.get("hover_delay", default_hover_dly)),
            }
            if hasattr(self.gui, "click_mark"):
                kw = _filter_kwargs_for_callable(self.gui.click_mark, cand)
                return self.gui.click_mark(mid, marks, **kw)
            cx, cy, _ = self._resolve_mark_xy(mid, obs)
            if cx is None or cy is None:
                return {"status": "error", "message": f"Mark [{mid}] not found in Set-of-Mark index."}
            click_kw = _filter_kwargs_for_callable(self.gui.click, {"x": cx, "y": cy, **cand})
            return self.gui.click(**click_kw)

        if act == "type_text":
            return self.gui.type_text(str(params.get("text") or ""))

        if act == "paste_text":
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
            self.task_client.update_job(
                st.job_id,
                status=st.status,
                steps=copy.deepcopy(st.steps),
                current_step=st.current_step,
                pause_after_step=st.pause_after_step,
                pending_approval=copy.deepcopy(st.pending_approval),
                summary=st.summary,
                **extra,
            )
        except Exception:
            pass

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
        self._write_audit({"event": "approval_requested", "job_id": st.job_id, **approval_req})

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
    ) -> Dict[str, Any]:
        phases = ("capture", "ocr", "som", "plan", "execute", "settle", "verify")
        out: Dict[str, Any] = {
            phase: round(float(timings.get(phase, 0.0)), 2)
            for phase in phases
        }
        out["total_ms"] = round((time.perf_counter() - step_t0) * 1000.0, 2)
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
        if self.skill_memory and hasattr(self.skill_memory, "retrieve_matching_skills"):
            try:
                for sk in self.skill_memory.retrieve_matching_skills(clean_goal, limit=3) or []:
                    if not any(existing.get("slug") == sk.get("slug") for existing in recalled_skills):
                        recalled_skills.append(sk)
            except Exception:
                pass

        st = _JobControlState(
            job_id=jid,
            goal=clean_goal,
            status=JobStatus.RUNNING.value,
            pause_after_step=bool(pause_after_step),
            pre_approval_grant=copy.deepcopy(pre_approval_grant) if isinstance(pre_approval_grant, dict) else None,
            unattended=bool(unattended),
            train_mode=eff_train_mode,
            max_steps=bounded_max,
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
            "max_steps": bounded_max,
            "unattended": unattended,
            "train_mode": eff_train_mode,
        })
        self._sync_task_client(st)

        consecutive_failures = 0
        consecutive_no_change = 0
        final_summary = ""
        current_obs: Optional[Dict[str, Any]] = None

        try:
            for step_num in range(1, bounded_max + 1):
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
                if current_obs is None:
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
                st.last_obs_summary = (
                    f"win={obs.get('active_window') or 'desktop'}; "
                    f"ocr={', '.join((obs.get('ocr_text') or [])[:4])}"
                )

                # Phase: plan
                if self._is_cancelled(st):
                    break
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
                if self._is_cancelled(st):
                    break

                act = str(plan.get("action") or "done").strip().lower()
                args = plan.get("args") if isinstance(plan.get("args"), dict) else {}
                thought = str(plan.get("thought") or "").strip()
                tag = plan.get("tag")
                mark_id, target_label, target_key = self._resolve_target_label_and_key(act, args, obs)
                element_type = self._resolve_element_type(mark_id, args, obs)
                window_title = str(obs.get("active_window") or "").strip()

                if act not in ALLOWED_AUTONOMOUS_ACTIONS:
                    step_timing = self._build_step_timing(timings, plan, step_t0)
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
                    self._write_audit({
                        "event": "step",
                        "job_id": jid,
                        "step": step_num,
                        "action": act,
                        "risk_tier": "green",
                        "status": "error",
                        "verification": "error",
                        "repair_attempted": repair_attempted,
                        "timing": copy.deepcopy(step_timing),
                    })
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
                    help_msg = str(plan.get("summary") or thought or f"Libra needs your help to continue: {clean_goal}").strip()
                    step_timing = self._build_step_timing(timings, plan, step_t0)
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
                        "mark_id": mark_id,
                        "target_label": target_label,
                        "element_type": element_type,
                        "window_title": window_title,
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
                    self._write_audit({
                        "event": "step",
                        "job_id": jid,
                        "step": step_num,
                        "action": "needs_help",
                        "risk_tier": "green",
                        "status": "paused",
                        "verification": "skipped",
                        "repair_attempted": repair_attempted,
                        "timing": copy.deepcopy(step_timing),
                    })
                    self._write_audit({"event": "needs_help", "job_id": jid, "step": step_num, "summary": help_msg})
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
                    final_summary = str(plan.get("summary") or thought or f"Completed: {clean_goal}").strip()
                    with _timed_phase(timings, "verify"):
                        status_tag, verify_reason = self._verify_done_post_condition(
                            clean_goal,
                            obs,
                            st,
                            plan,
                            post_condition=eff_post_condition,
                        )
                    step_timing = self._build_step_timing(timings, plan, step_t0)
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
                        self._write_audit({
                            "event": "step",
                            "job_id": jid,
                            "step": step_num,
                            "action": "done",
                            "risk_tier": "green",
                            "status": "error",
                            "verification": "error",
                            "repair_attempted": repair_attempted,
                            "timing": copy.deepcopy(step_timing),
                        })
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
                    step_rec = {
                        "step": step_num,
                        "action": "done",
                        "args": copy.deepcopy(args),
                        "thought": thought,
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
                        "verification": "verified" if is_verified else "unverified",
                        "screen_changed": False,
                        "dhash_distance": 0,
                        "change_ratio": 0.0,
                        "retry_reason": "" if is_verified else verify_reason,
                        "reflection": "" if is_verified else verify_reason,
                        "repair_attempted": repair_attempted,
                        "train_mode": eff_train_mode,
                        "timing": copy.deepcopy(step_timing),
                        "timestamp": _utc_now_iso(),
                    }
                    st.steps.append(step_rec)
                    st.status = JobStatus.COMPLETED.value
                    st.summary = done_summary

                    # Persist distilled workflow as a reusable Ubuntu UI skill ONLY when verified
                    saved_skill: Optional[Dict[str, Any]] = None
                    if is_verified:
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
                    self._write_audit({
                        "event": "step",
                        "job_id": jid,
                        "step": step_num,
                        "action": "done",
                        "risk_tier": "green",
                        "status": "success",
                        "verification": step_rec["verification"],
                        "repair_attempted": repair_attempted,
                        "timing": copy.deepcopy(step_timing),
                    })
                    self._write_audit({
                        "event": "goal_completed",
                        "job_id": jid,
                        "steps": step_num,
                        "verified": is_verified,
                        "verification": step_rec["verification"],
                        "summary": done_summary,
                    })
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
                        "summary": done_summary,
                        "result_artifacts": [{"type": "step_trace", "count": len(st.steps)}],
                    }
                    with self._lock:
                        self._last_run_result = copy.deepcopy(out)
                    return out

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
                            step_timing = self._build_step_timing(timings, plan, step_t0)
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
                            self._write_audit({
                                "event": "step",
                                "job_id": jid,
                                "step": step_num,
                                "action": act,
                                "risk_tier": risk["tier"],
                                "status": "rejected",
                                "verification": "skipped",
                                "repair_attempted": repair_attempted,
                                "timing": copy.deepcopy(step_timing),
                            })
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
                    res = self._execute_action(act, args, obs, cancel_event=st.cancel_event)
                if self._is_cancelled(st):
                    break
                ok = res.get("status") != "error"

                # Phase: settle + post-action observation (captured once, reused on next iteration)
                if self._is_cancelled(st):
                    break
                if act == "wait":
                    after_img = None
                    if self.gui and hasattr(self.gui, "capture_screenshot"):
                        with _timed_phase(timings, "settle"):
                            try:
                                after_img = self.gui.capture_screenshot()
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
                            diff = compute_screen_diff(obs.get("screenshot"), after_obs.get("screenshot"))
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
                        consecutive_failures = 0
                        consecutive_no_change = 0
                    else:
                        verification = "verified"
                        consecutive_failures = 0
                        consecutive_no_change = 0

                step_timing = self._build_step_timing(timings, plan, step_t0)
                step_rec = {
                    "step": step_num,
                    "action": act,
                    "tag": tag,
                    "args": copy.deepcopy(args),
                    "thought": thought,
                    "tier": risk["tier"],
                    "risk_tier": risk["tier"],
                    "status": "success" if ok else "error",
                    "result": copy.deepcopy(res),
                    "active_window": after_obs.get("active_window") or obs.get("active_window", ""),
                    "mark_id": mark_id,
                    "target_label": target_label,
                    "element_type": element_type,
                    "window_title": window_title or str(after_obs.get("active_window") or ""),
                    "verification": verification,
                    "screen_changed": screen_changed,
                    "dhash_distance": dhash_distance,
                    "change_ratio": change_ratio,
                    "retry_reason": retry_reason,
                    "reflection": reflection,
                    "repair_attempted": repair_attempted,
                    "train_mode": eff_train_mode,
                    "timing": copy.deepcopy(step_timing),
                    "timestamp": _utc_now_iso(),
                }
                st.steps.append(step_rec)
                st.summary = thought or f"Step {step_num}: {act}"
                self._write_audit({
                    "event": "step",
                    "job_id": jid,
                    "step": step_num,
                    "action": act,
                    "risk_tier": risk["tier"],
                    "status": step_rec["status"],
                    "verification": verification,
                    "repair_attempted": repair_attempted,
                    "timing": copy.deepcopy(step_timing),
                })

                if on_step_callback:
                    try:
                        on_step_callback(jid, copy.deepcopy(step_rec))
                    except Exception:
                        pass

                current_obs = after_obs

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
                elif consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES and not self._is_cancelled(st):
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
                else:
                    self._sync_task_client(st)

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
            st.summary = f"Timed out after reaching step limit ({bounded_max}) while working on: {clean_goal}"
            self._record_recalled_skill_failures(st)
            self._sync_task_client(st, error="timed_out")
            self._write_audit({
                "event": "goal_failed",
                "job_id": jid,
                "reason": "timed_out",
                "steps": len(st.steps),
                "max_steps": bounded_max,
                "summary": st.summary,
            })
            out = {
                "job_id": jid,
                "status": JobStatus.FAILED.value,
                "timed_out": True,
                "error": "max_steps_exceeded",
                "goal": clean_goal,
                "train_mode": eff_train_mode,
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
