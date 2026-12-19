"""
Part 10.2 tests:
- Repeat-after-success guard intercepts a second pointer action on the same label
  or within 12 px of the previous verified pointer action when no new sub-goal
  became satisfied
- Calls completion judge before deciding:
  (a) judge complete=True -> finishes unverified (unless deterministic check passes), no 2nd click executed
  (b) judge complete=False -> injects "this target was just clicked successfully; choose a different step" and replans once
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from PIL import Image, ImageDraw

from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from tools.ubuntu_skill_memory import UbuntuSkillMemory


class _RepeatClickGUI:
    is_remote = False

    def __init__(self):
        self.clicks: List[tuple] = []
        self.step = 0
        self.active_window = "YouTube - Google Chrome"

    def set_active_job_id(self, _jid) -> None:
        return None

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return [{"id": "0x1", "title": self.active_window, "wm_class": "google-chrome", "active": True}]

    def capture_screenshot(self, include_cursor: bool = False) -> Image.Image:
        c = 40 + (self.step * 60) % 180
        img = Image.new("RGB", (1280, 720), color=(c, c, 80))
        draw = ImageDraw.Draw(img)
        draw.rectangle([(100, 100), (400, 220)], fill=(c + 20, 120, 60))
        return img

    def click(self, x=None, y=None, **_kw) -> Dict[str, Any]:
        self.step += 1
        self.clicks.append((x, y))
        return {"status": "success", "x": x, "y": y, "cursor_x": x, "cursor_y": y}

    def press_key(self, key: str) -> Dict[str, Any]:
        self.step += 1
        return {"status": "success", "key": key}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _RepeatSpatial:
    def compute_frame_dhash(self, _img) -> str:
        return "dh_repeat"

    def annotate_remote_screen(self, _img) -> Dict[str, Any]:
        return {
            "mark_dict": {
                16: {"name": "Search button", "type": "button", "center_x": 711, "center_y": 157, "bbox": [690, 145, 42, 24]},
                18: {"name": "Go", "type": "button", "center_x": 717, "center_y": 161, "bbox": [700, 145, 34, 24]},
            },
            "ocr_items": [{"text": "YouTube"}, {"text": "Search"}],
            "catalog_text": "[16] Search button @ (711,157)\n[18] Go @ (717,161)",
            "image_b64": "",
            "vision_scale": 1.0,
            "native_size": (1280, 720),
            "vision_size": (1280, 720),
        }


def test_repeat_within_12px_judge_complete_finishes_unverified_without_2nd_click(tmp_path):
    gui = _RepeatClickGUI()
    spatial = _RepeatSpatial()
    skill_mem = UbuntuSkillMemory(db_path=str(tmp_path / "mem.db"), vault_dir=str(tmp_path / "vault"))
    judge_calls: List[int] = []

    class _JudgeCompleteMM:
        def judge_ubuntu_goal_completion(self, goal: str, **_kw) -> Dict[str, Any]:
            judge_calls.append(len(judge_calls) + 1)
            return {"complete": True, "reason": "Results appear loaded"}

    plans = [
        {"thought": "Click Search button", "action": "click_mark", "args": {"mark_id": 16}},
        # Mark 18 is at (717, 161) -> within 12 px of (711, 157)
        {"thought": "Click Go button", "action": "click_mark", "args": {"mark_id": 18}},
    ]

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        model_mgr=_JudgeCompleteMM(),
        skill_memory=skill_mem,
        planner_fn=lambda ctx: plans[ctx["step"] - 1],
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit_complete.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal("job_repeat_done", "finish custom browsing layout", max_steps=5)
    assert len(gui.clicks) == 1
    assert len(judge_calls) == 1
    assert res["status"] == JobStatus.COMPLETED.value
    assert res["verified"] is False
    assert res["learned_skill"] is None


def test_repeat_same_label_judge_incomplete_injects_replan_steering_without_2nd_click(tmp_path):
    gui = _RepeatClickGUI()
    spatial = _RepeatSpatial()
    audit_path = tmp_path / "audit_replan.jsonl"
    seen_steerings: List[List[str]] = []

    class _JudgeIncompleteMM:
        def judge_ubuntu_goal_completion(self, goal: str, **_kw) -> Dict[str, Any]:
            return {"complete": False, "reason": "Still need to type query"}

    call_idx = {"n": 0}

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        call_idx["n"] += 1
        seen_steerings.append(list(ctx.get("steering_instructions") or []))
        if call_idx["n"] == 1:
            return {"thought": "Click Search", "action": "click_mark", "args": {"mark_id": 16}}
        if call_idx["n"] == 2:
            # Same label/coordinates again -> must be blocked and trigger replan note
            return {"thought": "Click Search again", "action": "click_mark", "args": {"mark_id": 16}}
        if call_idx["n"] == 3:
            return {"thought": "Press escape instead", "action": "press_key", "args": {"key": "escape"}}
        return {"thought": "Done", "action": "done", "summary": "Finished after alternative"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        model_mgr=_JudgeIncompleteMM(),
        planner_fn=_planner,
        use_llm_planner=True,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal("job_repeat_replan", "finish custom workflow", max_steps=6)
    assert len(gui.clicks) == 1
    assert call_idx["n"] >= 3
    assert any(
        "this target was just clicked successfully; choose a different step" in s
        for st_list in seen_steerings
        for s in st_list
    )
    assert res["status"] == JobStatus.COMPLETED.value

    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(ev.get("event") == "repeat_after_success_blocked" for ev in audit)
