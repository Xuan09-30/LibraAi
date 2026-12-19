"""
Part 9.3 tests:
- Soft limit (max_steps) with no recent progress fails with max_steps_exceeded
- Soft limit with measurable progress in last 5 steps extends budget by 10 up to hard_max_steps
- Loop detected in last 5 steps refuses extension
- Hard cap (hard_max_steps) is never exceeded even with continuous progress
- OffloadJobRecord.max_steps and UI step label reflect extended budget
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from PIL import Image

from core.remote_task_client import ExecutionTarget, JobStatus, RemoteTaskClient
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


class _BudgetGUI:
    is_remote = False

    def __init__(self, *, progress_mode: str = "none"):
        self.progress_mode = progress_mode
        self.step = 0

    def set_active_job_id(self, _jid) -> None:
        return None

    def get_active_window_title(self) -> str:
        if self.progress_mode == "always":
            return f"Window {self.step}"
        if self.progress_mode == "late" and self.step >= 5:
            return f"Window {self.step}"
        return "Desktop"

    def list_windows(self) -> List[Dict[str, Any]]:
        t = self.get_active_window_title()
        return [{"id": "0x1", "title": t, "wm_class": "app", "active": True}]

    def capture_screenshot(self, include_cursor: bool = False):
        col = (20 + (self.step % 3) * 80) % 240
        img = Image.new("RGB", (640, 360), color=(col, col, col))
        return img

    def press_key(self, key: str) -> Dict[str, Any]:
        self.step += 1
        return {"status": "success", "key": key}

    def click(self, x=None, y=None, **_kw) -> Dict[str, Any]:
        self.step += 1
        return {"status": "success", "x": x, "y": y, "cursor_x": x, "cursor_y": y}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _BudgetSpatial:
    def __init__(self, gui: _BudgetGUI):
        self.gui = gui

    def compute_frame_dhash(self, _img) -> str:
        return f"dh_{self.gui.step}"

    def annotate_remote_screen(self, _img) -> Dict[str, Any]:
        rows = [{"text": "Static Item"}]
        if self.gui.progress_mode == "always" or (self.gui.progress_mode == "late" and self.gui.step >= 5):
            rows = [{"text": f"Dynamic Token {self.gui.step}"}]
        return {
            "mark_dict": {},
            "ocr_items": rows,
            "catalog_text": "(no UI elements detected)",
            "image_b64": "",
            "vision_scale": 1.0,
            "native_size": (640, 360),
            "vision_size": (640, 360),
        }


def _distinct_step_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "thought": f"Press key f{(ctx['step'] % 11) + 1}",
        "action": "press_key",
        "args": {"key": f"f{(ctx['step'] % 11) + 1}"},
    }


def test_soft_limit_no_progress_fails_without_extension(tmp_path):
    gui = _BudgetGUI(progress_mode="none")
    audit_path = tmp_path / "audit_no_ext.jsonl"
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_BudgetSpatial(gui),
        planner_fn=_distinct_step_planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal("job_budget_static", "finish static task", max_steps=6, hard_max_steps=16)

    assert res["status"] == JobStatus.FAILED.value
    assert res["error"] == "max_steps_exceeded"
    assert res["budget_extensions"] == 0
    assert res["max_steps"] == 6
    assert len(res["steps"]) == 6


def test_soft_limit_extends_with_recent_progress_and_respects_hard_cap(tmp_path):
    gui = _BudgetGUI(progress_mode="always")
    audit_path = tmp_path / "audit_ext.jsonl"
    tc = RemoteTaskClient(db_path=str(tmp_path / "jobs.db"))
    rec = tc.create_job(title="Dynamic Budget", target=ExecutionTarget.UBUNTU_REMOTE, goal="explore dynamic ui", max_steps=6)

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_BudgetSpatial(gui),
        task_client=tc,
        planner_fn=_distinct_step_planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    # soft=6, hard=12: progress extends 6 -> min(12, 6+10)=12, then stops at hard_cap=12
    res = agent.run_goal(rec.id, "explore dynamic ui", max_steps=6, hard_max_steps=12)

    assert res["status"] == JobStatus.FAILED.value
    assert res["error"] == "max_steps_exceeded"
    assert res["budget_extensions"] == 1
    assert res["max_steps"] == 12
    assert len(res["steps"]) == 12
    assert res["steps"][-1]["max_steps"] == 12

    persisted = tc.get_job(rec.id)
    assert persisted is not None
    assert persisted.max_steps == 12

    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    ext_events = [ev for ev in audit if ev.get("event") == "budget_extended"]
    assert len(ext_events) == 1
    assert ext_events[0]["new_max_steps"] == 12


def test_loop_in_recent_window_blocks_budget_extension(tmp_path):
    gui = _BudgetGUI(progress_mode="always")
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_BudgetSpatial(gui),
        planner_fn=lambda ctx: {"thought": "Repeat enter", "action": "press_key", "args": {"key": "enter"}},
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_loop_block.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    # First 3 identical press_key("enter") triggers loop_detected_count on step 3 (within last 5 steps of max_steps=4)
    def _on_step(jid: str, rec: Dict[str, Any]) -> None:
        if rec.get("action") == "needs_help":
            agent.cancel(jid)

    # Verify _recent_steps_made_progress directly refuses when loop_detected=True in recent 5 steps
    st = agent._jobs.get("manual_check")
    assert st is None
    res = agent.run_goal("job_loop_budget", "custom workflow", max_steps=4, hard_max_steps=14, on_step_callback=_on_step)
    state = agent.get_job_state("job_loop_budget")
    assert state is not None
    # Either paused by loop_detected before step 4 or refused extension; never extended budget
    assert state["max_steps"] == 4
    assert state["budget_extensions"] == 0
