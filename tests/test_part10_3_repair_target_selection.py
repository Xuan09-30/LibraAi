"""
Part 10.3 tests:
- _maybe_repair_repeated_failure never selects panel/chrome/desktop menu marks
  (e.g., mark 1 "Applications" at (56, 14) or bottom dock y > screen_h - 44) unless goal mentions them
- Picks nearest alternative mark by distance + label similarity when one exists and records repair_target/repair_reason
- Blacklists failed target and returns "replan" when no safe alternative exists (instead of clicking Applications)
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from PIL import Image

from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


class _RepairGUI:
    is_remote = False

    def __init__(self):
        self.clicks: List[tuple] = []
        self.active_window = "YouTube - Google Chrome"

    def set_active_job_id(self, _jid) -> None:
        return None

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return [{"id": "0x1", "title": self.active_window, "wm_class": "google-chrome", "active": True}]

    def capture_screenshot(self, include_cursor: bool = False) -> Image.Image:
        return Image.new("RGB", (1280, 720), color=(40, 44, 52))

    def click(self, x=None, y=None, **_kw) -> Dict[str, Any]:
        self.clicks.append((x, y))
        return {"status": "success", "x": x, "y": y, "cursor_x": x, "cursor_y": y}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _RepairSpatial:
    def __init__(self, marks: Dict[int, Dict[str, Any]]):
        self.marks = marks

    def compute_frame_dhash(self, _img) -> str:
        return "static_dhash_repair"

    def annotate_remote_screen(self, _img) -> Dict[str, Any]:
        return {
            "mark_dict": dict(self.marks),
            "ocr_items": [{"text": "YouTube"}, {"text": "Applications"}],
            "catalog_text": "\n".join(f"[{k}] {v.get('name')} @ ({v.get('center_x')},{v.get('center_y')})" for k, v in self.marks.items()),
            "image_b64": "",
            "vision_scale": 1.0,
            "native_size": (1280, 720),
            "vision_size": (1280, 720),
        }


def test_repair_never_picks_mark1_applications_and_blacklists_replan(tmp_path):
    # Real pattern: mark 1 is Applications at (56, 14), failed mark 16 is Search at (478, 157), mark 23 is unrelated banner far away
    marks = {
        1: {"id": 1, "name": "Applications", "type": "button", "center_x": 56, "center_y": 14, "bbox": [10, 2, 92, 24]},
        2: {"id": 2, "name": "Panel Dock", "type": "button", "center_x": 640, "center_y": 700, "bbox": [500, 685, 280, 30]},
        16: {"id": 16, "name": "Search", "type": "button", "center_x": 478, "center_y": 157, "bbox": [450, 145, 56, 24]},
        23: {"id": 23, "name": "Try searching to get started", "type": "button", "center_x": 960, "center_y": 540, "bbox": [820, 520, 280, 40]},
    }
    gui = _RepairGUI()
    audit_path = tmp_path / "audit_repair_blacklist.jsonl"
    seen_steerings: List[List[str]] = []
    call_idx = {"n": 0}

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        call_idx["n"] += 1
        seen_steerings.append(list(ctx.get("steering_instructions") or []))
        if call_idx["n"] <= 2:
            # Repeated failed click on mark 16
            return {"thought": "Click Search", "action": "click_mark", "args": {"mark_id": 16}}
        return {"thought": "Done", "action": "done", "summary": "Completed after blacklist"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_RepairSpatial(marks),
        planner_fn=_planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    res = agent.run_goal("job_repair_no_apps", "finish custom screen task", max_steps=5)
    assert res["status"] == JobStatus.COMPLETED.value

    # Only step 1 actually clicked (478, 157); step 2 replanned without clicking Applications (56, 14) or unrelated mark 23
    assert gui.clicks == [(478, 157)]
    assert (56, 14) not in gui.clicks
    assert res["steps"][1]["action"] == "replan"
    assert res["steps"][1]["repair_attempted"] is True
    assert res["steps"][1]["repair_target"] is None
    assert res["steps"][1]["repair_reason"] == "blacklisted_no_safe_alternative"
    assert any(
        "blacklisted on this screen" in s
        for sl in seen_steerings
        for s in sl
    )

    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    replan_ev = [ev for ev in audit if ev.get("event") == "step" and ev.get("action") == "replan"][0]
    assert replan_ev["repair_attempted"] is True
    assert replan_ev["repair_target"] is None
    assert replan_ev["repair_reason"] == "blacklisted_no_safe_alternative"


def test_repair_picks_nearest_similar_non_panel_mark_and_logs_target(tmp_path):
    marks = {
        1: {"id": 1, "name": "Applications", "type": "button", "center_x": 56, "center_y": 14, "bbox": [10, 2, 92, 24]},
        16: {"id": 16, "name": "Search input", "type": "button", "center_x": 478, "center_y": 157, "bbox": [450, 145, 56, 24]},
        17: {"id": 17, "name": "Search query button", "type": "button", "center_x": 510, "center_y": 160, "bbox": [495, 145, 45, 24]},
        25: {"id": 25, "name": "Search help link", "type": "link", "center_x": 1100, "center_y": 600, "bbox": [1050, 585, 80, 30]},
    }
    gui = _RepairGUI()
    audit_path = tmp_path / "audit_repair_near.jsonl"

    plans = [
        {"thought": "Click Search input", "action": "click_mark", "args": {"mark_id": 16}},
        {"thought": "Retry Search input", "action": "click_mark", "args": {"mark_id": 16}},
        {"thought": "Done", "action": "done", "summary": "Clicked nearest mark"},
    ]
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_RepairSpatial(marks),
        planner_fn=lambda ctx: plans[ctx["step"] - 1],
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal("job_repair_near", "finish custom screen task", max_steps=5)
    assert res["steps"][1]["repair_attempted"] is True
    assert res["steps"][1]["mark_id"] == 17  # picked nearby mark 17 instead of mark 1 or far mark 25
    assert res["steps"][1]["repair_target"]["mark_id"] == 17
    assert "nearest_similar_mark" in res["steps"][1]["repair_reason"]

    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    step2_ev = [ev for ev in audit if ev.get("event") == "step" and ev.get("step") == 2][0]
    assert step2_ev["repair_target"]["mark_id"] == 17
    assert "nearest_similar_mark" in step2_ev["repair_reason"]


def test_panel_mark_allowed_only_when_goal_mentions_it():
    apps_mark = {"name": "Applications", "type": "button", "center_x": 56, "center_y": 14}
    assert UbuntuAutonomousAgent._is_panel_or_chrome_mark(apps_mark, "open youtube", screen_h=720) is True
    assert UbuntuAutonomousAgent._is_panel_or_chrome_mark(apps_mark, "click Applications menu", screen_h=720) is False
