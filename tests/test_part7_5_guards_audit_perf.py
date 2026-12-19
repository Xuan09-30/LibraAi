"""
Part 7.5 Acceptance & Regression Tests for Post-Pointer Failure Guards,
Audit & Live Feed Completeness, Step Status Invariants, and Performance/Config.

Covers:
  1. Post-pointer failure guard:
     - After `no_change`, `pointer_mismatch`, or `unresolved` pointer action,
       `type_text`, `paste_text`, `press_key` (`enter`/`return`/`ctrl+enter`),
       and `hotkey` (`ctrl+enter`/`ctrl+return`) are blocked without calling `gui`.
     - 1st block records `failed_attempts` and triggers re-plan; 2nd consecutive
       block triggers `needs_help` (`PAUSED`).
     - Amber/Red approval gates remain intact (blocked steps never bypass gates,
       and unblocked Red `type_text` password / Amber `send_message` still require approval).
  2. Audit data, step status & live feed:
     - Audit JSONL `"event": "step"` records include `args` (with sensitive text
       redacted as `[REDACTED len=...]`), `resolved_x`, `resolved_y`, `coord_source`,
       `node_cursor`, `pointer_mismatch`; `"event": "approval_requested"` also
       redacts sensitive `args`.
     - Pointer steps failing validation/verification (`unresolved`, `pointer_mismatch`,
       `no_change`) NEVER record `status == "success"` (`"error"` or `"no_change"`).
     - `RemoteNodeController._on_step` / `format_step_feed_detail` formats
       `"click (x,y) on '<label>' via mark N"` (never `"at current position"` for
       resolved clicks).
  3. Performance & config override:
     - `ModelManager` uses one pooled `requests.Session` across `/api/tags`,
       `/api/ps`, `/api/chat` calls when unpatched.
     - `resolve_ollama_host` / `ModelManager` / `LocalLLM` default to
       `"http://127.0.0.1:11434"` and respect explicit arg, `OLLAMA_HOST`, and
       `config.json`/`config.local.json` (`ollama.host` / `ollama_host`) in `tmp_path`.
     - `UbuntuAutonomousAgent._plan_next_step` skips `copy.deepcopy` on
       `history`/`matched_skills`/`failed_attempts` when `planner_fn is None`
       (and deep-copies when `planner_fn` is provided).
     - `timing["plan_breakdown"]` contains `prompt_build`, `skill_lookup`,
       `http_wait`, `parse` (`float >= 0.0`) while preserving all Part 6 timing keys.
"""

from __future__ import annotations

import contextlib
import copy
import inspect
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image, ImageDraw

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import core.config_manager as config_manager_mod
import core.model_manager as model_manager_mod
from core.model_manager import DEFAULT_OLLAMA_HOST, ModelManager, resolve_ollama_host
from core.remote_task_client import JobStatus
from core.spatial import SpatialGroundingEngine
from tools.remote_gui_control import RemoteGUIControlAgent
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from ui.services.remote_node_controller import RemoteNodeController, format_step_feed_detail


def _make_frame(variant: int = 0, size: Tuple[int, int] = (640, 360)) -> Image.Image:
    color = (22 + (variant * 55) % 180, 32, 44)
    img = Image.new("RGB", size, color=color)
    draw = ImageDraw.Draw(img)
    draw.rectangle(
        [60, 50 + (variant % 3) * 20, 260, 140 + (variant % 3) * 20],
        fill=(220, 165, 70),
        outline=(255, 255, 255),
        width=2,
    )
    return img


def _read_audit_records(audit_path: Path) -> List[Dict[str, Any]]:
    if not audit_path.exists():
        return []
    return [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class _GuardedFakeGUI:
    """In-memory GUI mock supporting pointer cursor readback, static/changing frames, and call tracking."""

    is_remote = True

    def __init__(
        self,
        *,
        change_on_click: bool = True,
        cursor_override: Optional[Tuple[int, int]] = None,
        screen_size: Tuple[int, int] = (1280, 720),
    ):
        self.change_on_click = change_on_click
        self.cursor_override = cursor_override
        self.screen_size = screen_size
        self.active_job_id: Optional[str] = None
        self.active_window = "App - Ready"
        self.frame_variant = 0
        self.calls: List[Dict[str, Any]] = []
        self.input_calls: List[Dict[str, Any]] = []
        self.released = 0

    def set_active_job_id(self, jid: Optional[str]) -> None:
        self.active_job_id = jid

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return [{"id": "0x1", "title": self.active_window, "wm_class": "app", "active": True}]

    def get_screen_size(self) -> Tuple[int, int]:
        return self.screen_size

    def capture_screenshot(self, include_cursor: bool = False) -> Image.Image:
        return _make_frame(self.frame_variant, size=self.screen_size)

    def _pointer_result(
        self,
        op: str,
        x: Optional[int],
        y: Optional[int],
        *,
        mark_id: Optional[int] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self.calls.append({"op": op, "x": x, "y": y, "mark_id": mark_id})
        if self.change_on_click:
            self.frame_variant += 1
            self.active_window = f"App - After {op} {self.frame_variant}"
        cx, cy = self.cursor_override if self.cursor_override is not None else (x, y)
        res: Dict[str, Any] = {
            "status": "success",
            "action": op,
            "x": x,
            "y": y,
        }
        if cx is not None and cy is not None:
            res["cursor_x"] = int(cx)
            res["cursor_y"] = int(cy)
            res["cursor"] = {"x": int(cx), "y": int(cy)}
        if mark_id is not None:
            res["mark_id"] = mark_id
        if extra:
            res.update(extra)
        return res

    def click(self, x=None, y=None, button="left", clicks=1, move_duration=0.0, hover_delay=0.0, at_current=False):
        return self._pointer_result("click", x, y, extra={"button": button, "clicks": clicks})

    def click_mark(self, mark_id, mark_dict, button="left", clicks=1, move_duration=0.0, hover_delay=0.0):
        target = mark_dict.get(mark_id) if isinstance(mark_dict, dict) else None
        cx = target.get("center_x") if isinstance(target, dict) else None
        cy = target.get("center_y") if isinstance(target, dict) else None
        return self._pointer_result("click_mark", cx, cy, mark_id=mark_id)

    def type_text(self, text: str) -> Dict[str, Any]:
        self.calls.append({"op": "type_text", "text": text})
        self.input_calls.append({"op": "type_text", "text": text})
        self.frame_variant += 1
        return {"status": "success", "action": "type_text"}

    def paste_unicode_text(self, text: str) -> Dict[str, Any]:
        self.calls.append({"op": "paste_text", "text": text})
        self.input_calls.append({"op": "paste_text", "text": text})
        self.frame_variant += 1
        return {"status": "success", "action": "paste_text"}

    def press_key(self, key: str) -> Dict[str, Any]:
        self.calls.append({"op": "press_key", "key": key})
        self.input_calls.append({"op": "press_key", "key": key})
        self.frame_variant += 1
        return {"status": "success", "action": "press_key", "key": key}

    def hotkey(self, *keys: str) -> Dict[str, Any]:
        self.calls.append({"op": "hotkey", "keys": list(keys)})
        self.input_calls.append({"op": "hotkey", "keys": list(keys)})
        self.frame_variant += 1
        return {"status": "success", "action": "hotkey", "keys": list(keys)}

    def launch_app(self, app: str, *, args=None, url=None, focus_if_running=True) -> Dict[str, Any]:
        self.calls.append({"op": "launch_app", "app": app})
        self.frame_variant += 1
        self.active_window = f"{app.title()} Window"
        return {"status": "success", "app": app}

    def release_all_inputs(self) -> Dict[str, Any]:
        self.released += 1
        return {"status": "success"}


class _StaticSpatial:
    def __init__(self, marks: Optional[Dict[int, Dict[str, Any]]] = None, size: Tuple[int, int] = (1280, 720)):
        self.marks = marks if marks is not None else {}
        self.size = size

    def annotate_remote_screen(self, screenshot_img: Image.Image) -> Dict[str, Any]:
        return {
            "image": screenshot_img,
            "image_b64": "FAKE_SOM_B64",
            "mark_dict": dict(self.marks),
            "ocr_items": [],
            "som_path": None,
            "catalog_text": SpatialGroundingEngine.format_marks_catalog(self.marks),
            "ocr_ms": 1.0,
            "som_ms": 1.0,
            "vision_scale": 1.0,
            "native_size": self.size,
            "vision_size": self.size,
        }

    def extract_screen_text_ocr(self, screenshot_img: Any = None) -> List[Dict[str, Any]]:
        return []


class _StreamingResponse:
    def __init__(self, lines: List[str], status_code: int = 200):
        self._lines = lines
        self.status_code = status_code
        self.closed = False

    def iter_lines(self, decode_unicode: bool = False):
        for line in self._lines:
            yield line if decode_unicode else line.encode("utf-8")

    def json(self) -> Dict[str, Any]:
        raise AssertionError("Streaming response should not fall back to resp.json()")

    def close(self) -> None:
        self.closed = True


class _NonStreamJsonResponse:
    def __init__(self, payload: Dict[str, Any], status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.closed = False

    def json(self) -> Dict[str, Any]:
        return dict(self._payload)

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 1. Post-pointer failure guard (blocked actions, re-plan, needs_help, gates)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure_mode", ["no_change", "pointer_mismatch", "unresolved"])
@pytest.mark.parametrize(
    "blocked_plan",
    [
        {"thought": "Type query", "action": "type_text", "args": {"text": "hello world"}},
        {"thought": "Paste query", "action": "paste_text", "args": {"text": "hello world"}},
        {"thought": "Submit enter", "action": "press_key", "args": {"key": "enter"}},
        {"thought": "Submit return", "action": "press_key", "args": {"key": "Return"}},
        {"thought": "Submit ctrl+enter", "action": "press_key", "args": {"key": "ctrl+enter"}},
        {"thought": "Submit hotkey", "action": "hotkey", "args": {"keys": ["Ctrl", "Enter"]}},
    ],
    ids=[
        "type_text",
        "paste_text",
        "press_enter",
        "press_return",
        "press_ctrl_enter",
        "hotkey_ctrl_enter",
    ],
)
def test_post_pointer_failure_guard_blocks_typing_and_submit_replanning_once(
    tmp_path, failure_mode, blocked_plan
):
    audit_path = tmp_path / f"audit_{failure_mode}.jsonl"
    if failure_mode == "no_change":
        gui = _GuardedFakeGUI(change_on_click=False)
    elif failure_mode == "pointer_mismatch":
        gui = _GuardedFakeGUI(change_on_click=True, cursor_override=(950, 650))
    else:
        gui = _GuardedFakeGUI(change_on_click=True)

    seen_contexts: List[Dict[str, Any]] = []

    def planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        seen_contexts.append(ctx)
        step = ctx["step"]
        if step == 1:
            if failure_mode == "unresolved":
                return {"thought": "Click missing coords", "action": "click", "args": {}}
            return {"thought": "Click Search", "action": "click", "args": {"x": 200, "y": 150}}
        if step == 2:
            return copy.deepcopy(blocked_plan)
        if step == 3:
            # Recover via a fresh pointer click that succeeds, clearing last_pointer_outcome
            gui.change_on_click = True
            gui.cursor_override = None
            return {"thought": "Click Search accurately", "action": "click", "args": {"x": 210, "y": 155}}
        return {"thought": "Complete", "action": "done", "summary": "Recovered"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_StaticSpatial(),
        planner_fn=planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        res = agent.run_goal(f"job_guard_{failure_mode}", "Search screen", max_steps=6)

    assert res["status"] == JobStatus.COMPLETED.value
    # Blocked typing/submit action MUST NEVER reach gui
    assert gui.input_calls == []

    # Step 2 must be recorded as blocked error (not success) and trigger re-plan with failed_attempts
    blocked_step = res["steps"][1]
    assert blocked_step["step"] == 2
    assert blocked_step["status"] == "error"
    assert blocked_step["verification"] == "blocked"
    assert "blocked" in blocked_step["retry_reason"].lower()
    assert failure_mode in blocked_step["retry_reason"].lower()

    # Step 3 planner context saw the recorded block in failed_attempts
    assert len(seen_contexts) >= 3
    step3_failures = seen_contexts[2]["failed_attempts"]
    assert any(
        fa.get("action") == blocked_plan["action"]
        and "blocked" in str(fa.get("reason") or "").lower()
        and failure_mode in str(fa.get("reason") or "").lower()
        for fa in step3_failures
    )


def test_post_pointer_failure_guard_triggers_needs_help_on_second_consecutive_block(tmp_path):
    audit_path = tmp_path / "audit_two_blocks.jsonl"
    gui = _GuardedFakeGUI(change_on_click=False)

    def planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        if ctx["step"] == 1:
            return {"thought": "Click input", "action": "click", "args": {"x": 150, "y": 120}}
        if ctx["step"] == 2:
            return {"thought": "Type text", "action": "type_text", "args": {"text": "first blocked"}}
        if ctx["step"] == 3:
            return {"thought": "Submit enter", "action": "press_key", "args": {"key": "enter"}}
        return {"thought": "Done", "action": "done", "summary": "Should not reach before resume"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_StaticSpatial(),
        planner_fn=planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    paused_seen: List[str] = []

    def _on_step(jid: str, rec: Dict[str, Any]) -> None:
        if rec["step"] == 3:
            st = agent.get_job_state(jid)
            if st and st["status"] == JobStatus.PAUSED.value:
                paused_seen.append(st["status"])
            agent.cancel(jid)

    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        res = agent.run_goal(
            "job_two_blocks",
            "Click and type",
            max_steps=6,
            on_step_callback=_on_step,
        )

    assert gui.input_calls == []
    assert paused_seen == [JobStatus.PAUSED.value]
    assert res["status"] == JobStatus.CANCELLED.value
    assert gui.released >= 1

    audit_records = _read_audit_records(audit_path)
    assert any(ev.get("event") == "needs_help" for ev in audit_records)


def test_post_pointer_guard_keeps_amber_and_red_approval_gates_intact(tmp_path):
    audit_path = tmp_path / "audit_gates.jsonl"
    gui = _GuardedFakeGUI(change_on_click=False)
    approvals_seen: List[Dict[str, Any]] = []

    def planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        step = ctx["step"]
        if step == 1:
            # Fails with no_change -> sets last_pointer_outcome = "no_change"
            return {"thought": "Click password box", "action": "click", "args": {"x": 200, "y": 200}}
        if step == 2:
            # Blocked by guard: even Red password type_text must NOT execute or bypass anything
            return {
                "thought": "Type password",
                "action": "type_text",
                "args": {"text": "MySecretPass!", "target_field": "password"},
            }
        if step == 3:
            # Successful click clears last_pointer_outcome
            gui.change_on_click = True
            return {"thought": "Focus password box", "action": "click", "args": {"x": 200, "y": 200}}
        if step == 4:
            # Now unblocked -> Red tier approval gate MUST still fire!
            return {
                "thought": "Type password",
                "action": "type_text",
                "args": {"text": "MySecretPass!", "target_field": "password"},
            }
        if step == 5:
            # Amber send_message MUST still fire approval gate!
            return {
                "thought": "Send chat message",
                "action": "send_message",
                "args": {"app": "discord", "recipient": "Alex", "text": "hello Alex"},
            }
        return {"thought": "Done", "action": "done", "summary": "Completed"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_StaticSpatial(),
        planner_fn=planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    def _on_approval(req: Dict[str, Any]) -> None:
        approvals_seen.append(req)
        threading.Thread(
            target=lambda: agent.approve(req["job_id"], req["approval_id"], True),
            daemon=True,
        ).start()

    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        res = agent.run_goal(
            "job_gates_intact",
            "Enter credentials and send",
            max_steps=8,
            on_approval_callback=_on_approval,
        )

    assert res["status"] == JobStatus.COMPLETED.value
    # Step 2 was blocked before execution
    assert res["steps"][1]["verification"] == "blocked"
    assert res["steps"][1]["status"] == "error"
    # Step 4 (Red) and Step 5 (Amber) both triggered explicit approval gates
    assert [a["tier"] for a in approvals_seen] == ["red", "amber"]
    assert approvals_seen[0]["action"] == "type_text"
    assert approvals_seen[1]["action"] == "send_message"


# ---------------------------------------------------------------------------
# 2. Audit data, step status invariants & live feed formatting
# ---------------------------------------------------------------------------


def test_audit_step_and_approval_records_redact_secrets_and_include_pointer_fields(tmp_path):
    audit_path = tmp_path / "audit_fields.jsonl"
    marks = {
        4: {"name": "Search", "type": "input", "center_x": 520, "center_y": 310, "bbox": [480, 295, 80, 30]},
    }
    gui = _GuardedFakeGUI(change_on_click=True, cursor_override=None)
    spatial = _StaticSpatial(marks=marks)
    approvals_seen: List[Dict[str, Any]] = []

    def planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        s = ctx["step"]
        if s == 1:
            return {"thought": "Click Search mark", "action": "click", "args": {"mark_id": 4}}
        if s == 2:
            return {"thought": "Type secret", "action": "type_text", "args": {"text": "top-secret-pw", "target_field": "password"}}
        if s == 3:
            return {"thought": "Paste note", "action": "paste_text", "args": {"text": "private-note-123"}}
        if s == 4:
            return {"thought": "Send message", "action": "send_message", "args": {"app": "whatsapp", "recipient": "Mom", "text": "call me"}}
        return {"thought": "Done", "action": "done", "summary": "All done"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        planner_fn=planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    def _on_approval(req: Dict[str, Any]) -> None:
        approvals_seen.append(req)
        threading.Thread(
            target=lambda: agent.approve(req["job_id"], req["approval_id"], True),
            daemon=True,
        ).start()

    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        res = agent.run_goal(
            "job_audit_full",
            "Search and message",
            max_steps=8,
            on_approval_callback=_on_approval,
        )

    assert res["status"] == JobStatus.COMPLETED.value

    # Callback previews remain intact for human confirmation UI
    assert any("call me" in a["preview"] for a in approvals_seen)

    records = _read_audit_records(audit_path)
    step_events = [r for r in records if r.get("event") == "step"]
    approval_events = [r for r in records if r.get("event") == "approval_requested"]

    assert len(step_events) == 5
    for ev in step_events:
        for required_key in ("args", "resolved_x", "resolved_y", "coord_source", "node_cursor", "pointer_mismatch"):
            assert required_key in ev, f"Missing audit step key '{required_key}' on action={ev.get('action')}"

    # Step 1: resolved mark click preserves pointer args and cursor metadata
    ev1 = step_events[0]
    assert ev1["action"] == "click"
    assert ev1["args"]["mark_id"] == 4
    assert ev1["resolved_x"] == 520
    assert ev1["resolved_y"] == 310
    assert ev1["coord_source"] == "mark_id"
    assert ev1["node_cursor"] == {"x": 520, "y": 310}
    assert ev1["pointer_mismatch"] is False

    # Steps 2, 3, 4: sensitive text fields MUST be redacted in audit JSONL
    assert step_events[1]["args"]["text"] == f"[REDACTED len={len('top-secret-pw')}]"
    assert step_events[2]["args"]["text"] == f"[REDACTED len={len('private-note-123')}]"
    assert step_events[3]["args"]["text"] == f"[REDACTED len={len('call me')}]"
    assert step_events[3]["args"]["app"] == "whatsapp"
    assert step_events[3]["args"]["recipient"] == "Mom"

    raw_audit_text = audit_path.read_text(encoding="utf-8")
    assert "top-secret-pw" not in raw_audit_text
    assert "private-note-123" not in raw_audit_text
    assert "call me" not in raw_audit_text

    # approval_requested events also redact sensitive args
    assert len(approval_events) == 2
    assert approval_events[0]["args"]["text"] == f"[REDACTED len={len('top-secret-pw')}]"
    assert approval_events[1]["args"]["text"] == f"[REDACTED len={len('call me')}]"


def test_pointer_failures_never_record_success_status(tmp_path):
    audit_path = tmp_path / "audit_status.jsonl"

    # 1. unresolved -> status == "error"
    gui_unres = _GuardedFakeGUI(change_on_click=True)
    agent_unres = UbuntuAutonomousAgent(
        gui_control=gui_unres,
        spatial=_StaticSpatial(),
        planner_fn=lambda ctx: (
            {"thought": "Click empty", "action": "click", "args": {}}
            if ctx["step"] == 1
            else {"thought": "Done", "action": "done", "summary": "ok"}
        ),
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        r_unres = agent_unres.run_goal("job_st_unres", "Click target", max_steps=3)
    assert r_unres["steps"][0]["status"] == "error"
    assert r_unres["steps"][0]["status"] != "success"

    # 2. pointer_mismatch -> status == "error"
    gui_mis = _GuardedFakeGUI(change_on_click=True, cursor_override=(999, 600))
    agent_mis = UbuntuAutonomousAgent(
        gui_control=gui_mis,
        spatial=_StaticSpatial(),
        planner_fn=lambda ctx: (
            {"thought": "Click button", "action": "click", "args": {"x": 100, "y": 100}}
            if ctx["step"] == 1
            else {"thought": "Done", "action": "done", "summary": "ok"}
        ),
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        r_mis = agent_mis.run_goal("job_st_mis", "Click target", max_steps=3)
    assert r_mis["steps"][0]["verification"] == "pointer_mismatch"
    assert r_mis["steps"][0]["status"] == "error"
    assert r_mis["steps"][0]["status"] != "success"

    # 3. no_change -> status == "no_change" (never "success")
    gui_nc = _GuardedFakeGUI(change_on_click=False)
    agent_nc = UbuntuAutonomousAgent(
        gui_control=gui_nc,
        spatial=_StaticSpatial(),
        planner_fn=lambda ctx: (
            {"thought": "Click static", "action": "click", "args": {"x": 120, "y": 140}}
            if ctx["step"] == 1
            else {"thought": "Done", "action": "done", "summary": "ok"}
        ),
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        r_nc = agent_nc.run_goal("job_st_nc", "Click target", max_steps=3)
    assert r_nc["steps"][0]["verification"] == "no_change"
    assert r_nc["steps"][0]["status"] == "no_change"
    assert r_nc["steps"][0]["status"] != "success"

    # Verify audit step records match non-success invariant
    step_events = [r for r in _read_audit_records(audit_path) if r.get("event") == "step" and r.get("action") == "click"]
    assert len(step_events) == 3
    assert [ev["status"] for ev in step_events] == ["error", "error", "no_change"]
    assert all(ev["status"] != "success" for ev in step_events)


def test_format_step_feed_detail_and_controller_on_step_live_feed(tmp_path):
    from PyQt6.QtWidgets import QApplication

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if QApplication.instance() is None:
        QApplication([])

    # Direct formatting unit assertions
    mark_detail = format_step_feed_detail({
        "step": 1,
        "action": "click",
        "resolved_x": 520,
        "resolved_y": 310,
        "target_label": "Search",
        "mark_id": 4,
        "coord_source": "mark_id",
        "pointer_mismatch": False,
        "verification": "verified",
    })
    assert mark_detail == "click (520,310) on 'Search' via mark 4"
    assert "at current position" not in mark_detail.lower()

    vlm_detail = format_step_feed_detail({
        "step": 2,
        "action": "click",
        "resolved_x": 640,
        "resolved_y": 360,
        "target_label": "Play",
        "mark_id": None,
        "coord_source": "scaled_vlm",
        "pointer_mismatch": True,
        "verification": "pointer_mismatch",
    })
    assert vlm_detail == "click (640,360) on 'Play' via scaled_vlm [pointer_mismatch]"
    assert "at current position" not in vlm_detail.lower()

    at_curr_detail = format_step_feed_detail({
        "step": 3,
        "action": "click",
        "resolved_x": None,
        "resolved_y": None,
        "coord_source": "at_current",
    })
    assert "at current position" in at_curr_detail.lower()

    unres_detail = format_step_feed_detail({
        "step": 4,
        "action": "click",
        "coord_source": "unresolved",
    })
    assert "pointer action without coordinates" in unres_detail.lower()

    # End-to-end RemoteNodeController._on_step integration
    cfg_path = tmp_path / "config.local.json"
    cfg_path.write_text(
        json.dumps({"remote_executor": {"enabled": True, "host": "100.64.0.11", "port": 8790, "token": "libra-part75-secret-token"}}),
        encoding="utf-8",
    )
    marks = {
        4: {"name": "Search", "type": "input", "center_x": 520, "center_y": 310, "bbox": [480, 295, 80, 30]},
    }
    gui = _GuardedFakeGUI(change_on_click=True)
    runner = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_StaticSpatial(marks=marks),
        planner_fn=lambda ctx: (
            {"thought": "Click Search button", "action": "click", "args": {"mark_id": 4}}
            if ctx["step"] == 1
            else {"thought": "Finished", "action": "done", "summary": "Done"}
        ),
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "ctrl_audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    ctrl = RemoteNodeController(project_root=str(tmp_path), autonomous_runner=runner, auto_poll=False)
    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        outcome = ctrl.submit_autonomous_task("Click Search", async_call=False)

    assert outcome["status"] == JobStatus.COMPLETED.value
    actions = ctrl.get_recent_actions()
    click_actions = [a for a in actions if a.get("action") == "click"]
    assert len(click_actions) == 1
    assert click_actions[0]["detail"] == "click (520,310) on 'Search' via mark 4"
    assert "at current position" not in click_actions[0]["detail"].lower()

    # Also verify RemoteGUIControlAgent emits explicit coords, never "at current position", for resolved clicks
    recorded_events: List[Dict[str, Any]] = []
    fake_sess = MagicMock()
    fake_sess.request.return_value = MagicMock(
        status_code=200,
        json=lambda: {"status": "success", "x": 520, "y": 310, "cursor_x": 520, "cursor_y": 310},
    )
    rgui = RemoteGUIControlAgent(
        config={"enabled": True, "host": "100.64.0.11", "port": 8790, "token": "libra-part75-secret-token"},
        session=fake_sess,
        on_action_callback=lambda ev: recorded_events.append(ev),
    )
    rgui.click(x=520, y=310)
    assert len(recorded_events) == 1
    assert "(520, 310)" in recorded_events[0]["detail"]
    assert "at current position" not in recorded_events[0]["detail"].lower()


# ---------------------------------------------------------------------------
# 3. Performance & config override
# ---------------------------------------------------------------------------


def test_model_manager_uses_single_pooled_session_across_tags_ps_and_chat(monkeypatch):
    monkeypatch.delenv("LIBRA_TEST_MODE", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    created_sessions: List[MagicMock] = []

    def _make_session():
        sess = MagicMock()

        def _fake_get(url, timeout=None, **kwargs):
            resp = MagicMock(status_code=200)
            if url.endswith("/api/tags"):
                resp.json.return_value = {"models": [{"name": "qwen3:8b"}, {"name": "qwen2.5vl:7b"}]}
            elif url.endswith("/api/ps"):
                resp.json.return_value = {"models": [{"name": "qwen3:8b", "size": 1000, "size_vram": 1000}]}
            else:
                resp.json.return_value = {}
            return resp

        def _fake_post(url, json=None, stream=False, timeout=None, **kwargs):
            content = '{"thought": "Click mark", "action": "click_mark", "args": {"mark_id": 1}}'
            return _StreamingResponse([
                __import__("json").dumps({"message": {"content": content}, "done": False}),
                __import__("json").dumps({"message": {"content": ""}, "done": True, "load_duration": 10_000_000, "total_duration": 20_000_000}),
            ])

        sess.get.side_effect = _fake_get
        sess.post.side_effect = _fake_post
        created_sessions.append(sess)
        return sess

    with patch("core.model_manager.requests.Session", side_effect=_make_session) as sess_cls, \
         patch("core.model_manager.requests.get", side_effect=AssertionError("Module-level requests.get should not be called")), \
         patch("core.model_manager.requests.post", side_effect=AssertionError("Module-level requests.post should not be called")):
        mm = ModelManager(ollama_host="http://127.0.0.1:11434")
        mm.check_gpu_residency(force=True)
        plan = mm.plan_ubuntu_vision_step("Click target", catalog_text="[1] Target")

    assert sess_cls.call_count == 1
    assert len(created_sessions) == 1
    sess = created_sessions[0]
    get_urls = [c.args[0] for c in sess.get.call_args_list]
    post_urls = [c.args[0] for c in sess.post.call_args_list]
    assert any(u.endswith("/api/tags") for u in get_urls)
    assert any(u.endswith("/api/ps") for u in get_urls)
    assert any(u.endswith("/api/chat") for u in post_urls)
    assert plan is not None and plan["action"] == "click_mark"


def test_resolve_ollama_host_precedence_and_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    monkeypatch.setattr(config_manager_mod, "PROJECT_ROOT", str(tmp_path))

    # 1. Default without env or config -> 127.0.0.1:11434 (not localhost)
    assert DEFAULT_OLLAMA_HOST == "http://127.0.0.1:11434"
    assert resolve_ollama_host(project_root=str(tmp_path)) == "http://127.0.0.1:11434"
    assert "localhost" not in resolve_ollama_host(project_root=str(tmp_path))

    # 2. config.json top-level ollama_host
    (tmp_path / "config.json").write_text(
        json.dumps({"ollama_host": "10.0.0.10:11434/"}),
        encoding="utf-8",
    )
    assert resolve_ollama_host(project_root=str(tmp_path)) == "http://10.0.0.10:11434"

    # 3. config.local.json ollama.host overrides config.json
    (tmp_path / "config.local.json").write_text(
        json.dumps({"ollama": {"host": "http://10.0.0.20:11435/"}}),
        encoding="utf-8",
    )
    assert resolve_ollama_host(project_root=str(tmp_path)) == "http://10.0.0.20:11435"

    # Verify ModelManager() picks up config override automatically when unpatched
    sess = MagicMock()
    sess.get.return_value = MagicMock(status_code=200, json=lambda: {"models": []})
    mm_cfg = ModelManager(session=sess)
    assert mm_cfg.ollama_host == "http://10.0.0.20:11435"

    # 4. OLLAMA_HOST env var overrides config files
    monkeypatch.setenv("OLLAMA_HOST", "192.168.1.50:11436/")
    assert resolve_ollama_host(project_root=str(tmp_path)) == "http://192.168.1.50:11436"

    # 5. Explicit argument overrides OLLAMA_HOST & config files
    assert resolve_ollama_host("http://explicit.node:11437/", project_root=str(tmp_path)) == "http://explicit.node:11437"

    # 6. LocalLLM() uses resolve_ollama_host()
    from core.llm import LocalLLM

    assert inspect.signature(LocalLLM.__init__).parameters["host"].default is None
    with contextlib.ExitStack() as stack:
        for attr in (
            "SemanticMemory",
            "HardenedResearchEngine",
            "SafeOSDispatcher",
            "SpatialGroundingEngine",
            "SessionManager",
            "PlacesDiscoveryEngine",
            "SystemMonitor",
            "FileManager",
            "ClipboardAgent",
            "DocumentRAGEngine",
            "SecurityScanner",
            "AutomatedFolderWatchdog",
            "WorkspaceManager",
            "SpotifyAgent",
            "MediaController",
            "BriefingAndWorkspaces",
            "PersonaEngine",
            "SkillForge",
            "HabitLearner",
            "AgentScratchpad",
            "AmbiguityDetector",
            "ExecutionRefiner",
            "SentimentAdapter",
            "ContextDistiller",
            "ArtifactManager",
            "DataScienceAgent",
            "FreeUtilityBelt",
            "ActiveWindowEngine",
            "LibraMCPClient",
            "IdleTaskDaemon",
            "ChromeProfileManager",
            "get_vram_governor",
            "create_gui_control_agent",
        ):
            stack.enter_context(patch(f"core.llm.{attr}"))
        rem_cls = stack.enter_context(patch("core.llm.ReminderEngine"))
        mm_cls = stack.enter_context(patch("core.llm.ModelManager"))
        stack.enter_context(patch("tools.connectors.get_connector_registry"))
        stack.enter_context(patch.object(LocalLLM, "_warmup_model"))
        rem_cls.return_value.check_missed_on_startup.return_value = []
        llm = LocalLLM()
    assert llm.host == "http://192.168.1.50:11436"
    mm_cls.assert_called_once_with(ollama_host="http://192.168.1.50:11436")


def test_plan_next_step_skips_deepcopy_when_planner_fn_is_none(tmp_path):
    gui = _GuardedFakeGUI()
    history = [{"step": 1, "action": "click", "status": "success"}]
    matched_skills = [{"slug": "sk1", "title": "Skill", "steps": ["click Search"]}]
    failed_attempts = [{"action": "click", "reason": "no_change"}]
    obs = {"active_window": "Browser", "windows": [], "ocr_text": [], "marks": {}, "catalog_text": "", "som_image_b64": ""}

    mock_mgr = MagicMock()
    mock_mgr.plan_ubuntu_vision_step.return_value = {"action": "done", "summary": "Completed"}

    agent_no_fn = UbuntuAutonomousAgent(
        gui_control=gui,
        model_mgr=mock_mgr,
        planner_fn=None,
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit_dc1.jsonl"),
    )

    with patch("tools.ubuntu_autonomous_agent.copy.deepcopy", side_effect=copy.deepcopy) as dc_spy:
        plan = agent_no_fn._plan_next_step(
            "Open dashboard",
            2,
            history,
            obs,
            [],
            matched_skills=matched_skills,
            failed_attempts=failed_attempts,
        )
    assert plan["action"] == "done"
    assert dc_spy.call_count == 0
    call_kw = mock_mgr.plan_ubuntu_vision_step.call_args.kwargs
    assert call_kw["history"] is history
    assert call_kw["matched_skills"] is matched_skills
    assert call_kw["failed_attempts"] is failed_attempts

    # When planner_fn IS provided, copy.deepcopy MUST still protect caller lists
    def _mutating_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        ctx["history"].append({"mutated": True})
        ctx["matched_skills"].append({"mutated": True})
        ctx["failed_attempts"].append({"mutated": True})
        return {"action": "done", "summary": "Completed"}

    agent_with_fn = UbuntuAutonomousAgent(
        gui_control=gui,
        planner_fn=_mutating_planner,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_dc2.jsonl"),
    )
    with patch("tools.ubuntu_autonomous_agent.copy.deepcopy", side_effect=copy.deepcopy) as dc_spy2:
        plan2 = agent_with_fn._plan_next_step(
            "Open dashboard",
            2,
            history,
            obs,
            [],
            matched_skills=matched_skills,
            failed_attempts=failed_attempts,
        )
    assert plan2["action"] == "done"
    assert dc_spy2.call_count >= 3
    assert len(history) == 1
    assert len(matched_skills) == 1
    assert len(failed_attempts) == 1


@pytest.mark.parametrize("streaming_mode", [True, False], ids=["streaming", "non_streaming"])
def test_step_timing_includes_plan_breakdown_and_preserves_part6_keys(tmp_path, streaming_mode):
    audit_path = tmp_path / f"audit_breakdown_{streaming_mode}.jsonl"
    sess = MagicMock()
    sess.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {"models": [{"name": "qwen3:8b"}, {"name": "qwen2.5vl:7b"}]},
    )

    call_idx = 0

    def _fake_post_stream(url, json=None, stream=False, timeout=None, **kwargs):
        nonlocal call_idx
        call_idx += 1
        content = (
            '{"thought": "Click Start", "action": "click", "args": {"x": 100, "y": 100}}'
            if call_idx == 1
            else '{"thought": "All set", "action": "done", "summary": "App Ready"}'
        )
        return _StreamingResponse([
            __import__("json").dumps({"message": {"content": content}, "done": False}),
            __import__("json").dumps({
                "message": {"content": ""},
                "done": True,
                "load_duration": 500_000_000,
                "total_duration": 900_000_000,
            }),
        ])

    def _fake_post_json(url, json=None, timeout=None):
        nonlocal call_idx
        call_idx += 1
        content = (
            '{"thought": "Click Start", "action": "click", "args": {"x": 100, "y": 100}}'
            if call_idx == 1
            else '{"thought": "All set", "action": "done", "summary": "App Ready"}'
        )
        return _NonStreamJsonResponse({
            "message": {"content": content},
            "done": True,
            "load_duration": 500_000_000,
            "total_duration": 900_000_000,
        })

    if streaming_mode:
        sess.post.side_effect = _fake_post_stream
    else:
        # Signature without `stream` kwarg to exercise non-streaming JSON branch
        sess.post = _fake_post_json

    mm = ModelManager(ollama_host="http://127.0.0.1:11434", session=sess)
    gui = _GuardedFakeGUI(change_on_click=True)
    spatial = _StaticSpatial()

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        model_mgr=mm,
        use_llm_planner=True,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        res = agent.run_goal("job_plan_breakdown", "Click Start", max_steps=4)

    assert res["status"] == JobStatus.COMPLETED.value
    assert len(res["steps"]) == 2

    part6_keys = (
        "capture",
        "ocr",
        "som",
        "plan",
        "execute",
        "settle",
        "verify",
        "total_ms",
        "load_duration_ms",
        "total_duration_ms",
    )
    breakdown_keys = ("prompt_build", "skill_lookup", "http_wait", "parse")

    for step_rec in res["steps"]:
        timing = step_rec["timing"]
        for k in part6_keys:
            assert k in timing
            assert isinstance(timing[k], (int, float)) and not isinstance(timing[k], bool)
            assert timing[k] >= 0.0
        assert "plan_breakdown" in timing
        pb = timing["plan_breakdown"]
        assert isinstance(pb, dict)
        for bk in breakdown_keys:
            assert bk in pb
            assert isinstance(pb[bk], float)
            assert pb[bk] >= 0.0

    step_events = [r for r in _read_audit_records(audit_path) if r.get("event") == "step"]
    assert len(step_events) == 2
    for ev in step_events:
        assert "plan_breakdown" in ev["timing"]
        for bk in breakdown_keys:
            assert isinstance(ev["timing"]["plan_breakdown"][bk], float)
            assert ev["timing"]["plan_breakdown"][bk] >= 0.0
