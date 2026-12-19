"""
Part 9.2 tests:
- compute_screen_diff with cursor mask boxes ignores moving cursor on otherwise identical frames
- Moving cursor during run_goal yields verification="no_change" instead of false "verified"
- Real UI changes outside cursor boxes yield verification="verified"
- Rolling 6-action loop detection (3+ identical targets & 2/3-action cycles):
  1st detection injects re-plan steering; 2nd detection runs completion judge -> if not complete,
  pauses with needs_help reason="loop_detected"
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw

from core.spatial import compute_screen_diff
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


def _draw_frame_with_cursor(
    cursor_xy: Optional[Tuple[int, int]],
    *,
    extra_box: Optional[Tuple[int, int, int, int, Tuple[int, int, int]]] = None,
) -> Image.Image:
    img = Image.new("RGB", (1280, 720), color=(32, 36, 44))
    draw = ImageDraw.Draw(img)
    # Static UI backdrop
    draw.rectangle([(40, 40), (1240, 110)], fill=(58, 66, 80))
    draw.rectangle([(100, 200), (500, 500)], fill=(45, 52, 64))
    if extra_box is not None:
        bx, by, bw, bh, col = extra_box
        draw.rectangle([(bx, by), (bx + bw, by + bh)], fill=col)
    if cursor_xy is not None:
        cx, cy = cursor_xy
        draw.line([(cx - 8, cy), (cx + 8, cy)], fill=(255, 255, 255), width=2)
        draw.line([(cx, cy - 8), (cx, cy + 8)], fill=(255, 255, 255), width=2)
    return img


class _CursorOnlyMovingGUI:
    is_remote = False

    def __init__(self, *, mutate_outside_cursor: bool = False):
        self.cursor = (100, 100)
        self.step = 0
        self.mutate_outside_cursor = mutate_outside_cursor
        self.active_window = "Desktop"

    def set_active_job_id(self, _jid) -> None:
        return None

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return [{"id": "0x1", "title": self.active_window, "wm_class": "xfdesktop", "active": True}]

    def get_cursor(self) -> Dict[str, int]:
        return {"x": self.cursor[0], "y": self.cursor[1]}

    def capture_screenshot(self, include_cursor: bool = False) -> Image.Image:
        extra = None
        if self.mutate_outside_cursor and self.step > 0:
            col = ((60 + self.step * 55) % 240, 90, 90)
            extra = (700, 350, 240, 140, col)
        return _draw_frame_with_cursor(self.cursor if include_cursor else None, extra_box=extra)

    def click(self, x=None, y=None, **_kw) -> Dict[str, Any]:
        self.step += 1
        self.cursor = (int(x), int(y))
        return {"status": "success", "x": self.cursor[0], "y": self.cursor[1], "cursor_x": self.cursor[0], "cursor_y": self.cursor[1]}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _StaticSpatial:
    def compute_frame_dhash(self, _img) -> str:
        return "static_dhash_0"

    def annotate_remote_screen(self, _img) -> Dict[str, Any]:
        return {
            "mark_dict": {
                1: {"name": "Button A", "type": "button", "center_x": 450, "center_y": 320, "bbox": [410, 300, 80, 40]},
                2: {"name": "Button B", "type": "button", "center_x": 650, "center_y": 320, "bbox": [610, 300, 80, 40]},
            },
            "ocr_items": [{"text": "Button A"}, {"text": "Button B"}],
            "catalog_text": "[1] Button A (button) @ (450,320)\n[2] Button B (button) @ (650,320)",
            "image_b64": "",
            "vision_scale": 1.0,
            "native_size": (1280, 720),
            "vision_size": (1280, 720),
        }


def test_compute_screen_diff_ignores_masked_cursor_movement():
    before = _draw_frame_with_cursor((120, 140))
    after = _draw_frame_with_cursor((820, 520))

    unmasked = compute_screen_diff(before, after)
    assert unmasked["changed"] is True

    masked = compute_screen_diff(
        before,
        after,
        mask_boxes=[(120 - 24, 140 - 24, 48, 48), (820 - 24, 520 - 24, 48, 48)],
    )
    assert masked["changed"] is False
    assert masked["change_ratio"] == 0.0

    # Real change outside cursor boxes must still trigger changed=True
    real_after = _draw_frame_with_cursor((820, 520), extra_box=(700, 350, 220, 120, (200, 120, 40)))
    real_diff = compute_screen_diff(
        before,
        real_after,
        mask_boxes=[(120 - 24, 140 - 24, 48, 48), (820 - 24, 520 - 24, 48, 48)],
    )
    assert real_diff["changed"] is True


def test_moving_cursor_only_step_is_marked_no_change_not_verified(tmp_path):
    gui_noop = _CursorOnlyMovingGUI(mutate_outside_cursor=False)
    agent = UbuntuAutonomousAgent(
        gui_control=gui_noop,
        spatial=_StaticSpatial(),
        planner_fn=lambda ctx: (
            {"action": "click", "args": {"x": 520, "y": 420}, "thought": "Click blank spot"}
            if ctx["step"] == 1
            else {"action": "done", "summary": "stop"}
        ),
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit1.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    res1 = agent.run_goal("job_cursor_noop", "inspect screen", max_steps=3)
    assert res1["steps"][0]["verification"] == "no_change"
    assert res1["steps"][0]["screen_changed"] is False

    gui_real = _CursorOnlyMovingGUI(mutate_outside_cursor=True)
    agent2 = UbuntuAutonomousAgent(
        gui_control=gui_real,
        spatial=_StaticSpatial(),
        planner_fn=lambda ctx: (
            {"action": "click", "args": {"x": 520, "y": 420}, "thought": "Click button"}
            if ctx["step"] == 1
            else {"action": "done", "summary": "stop"}
        ),
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit2.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    res2 = agent2.run_goal("job_cursor_real", "inspect screen", max_steps=3)
    assert res2["steps"][0]["verification"] == "verified"
    assert res2["steps"][0]["screen_changed"] is True


def test_loop_detection_injects_replan_once_then_triggers_judge_and_needs_help(tmp_path):
    audit_path = tmp_path / "audit_loop.jsonl"
    gui = _CursorOnlyMovingGUI(mutate_outside_cursor=True)
    seen_steerings: List[List[str]] = []
    judge_calls: List[int] = []

    class _FakeModelMgr:
        def judge_ubuntu_goal_completion(self, goal: str, **_kw) -> Dict[str, Any]:
            judge_calls.append(len(judge_calls) + 1)
            return {"complete": False, "reason": "Still clicking same button"}

    def _cyclic_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        seen_steerings.append(list(ctx.get("steering_instructions") or []))
        # Alternating 2-step cycle: A, B, A, B, A, B -> triggers cycle at step 4 (replan), then step 5/6 (needs_help)
        mid = 1 if (ctx["step"] % 2 == 1) else 2
        return {"thought": f"Click {mid}", "action": "click_mark", "args": {"mark_id": mid}}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_StaticSpatial(),
        model_mgr=_FakeModelMgr(),
        planner_fn=_cyclic_planner,
        use_llm_planner=True,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    def _on_step(jid: str, rec: Dict[str, Any]) -> None:
        if rec.get("action") == "needs_help":
            agent.cancel(jid)

    res = agent.run_goal("job_loop_1", "finish custom workflow", max_steps=12, on_step_callback=_on_step)

    assert any(
        any("you are repeating" in s.lower() for s in st_list)
        for st_list in seen_steerings
    )
    assert len(judge_calls) >= 1
    help_steps = [s for s in res["steps"] if s.get("action") == "needs_help"]
    assert help_steps
    assert help_steps[-1]["plan_failure_reason"] == "loop_detected"

    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(ev.get("event") == "loop_warning" and ev.get("loop_kind") == "action_cycle" for ev in audit)
    assert any(ev.get("event") == "needs_help" and ev.get("reason") == "loop_detected" for ev in audit)


def test_detect_action_loop_3x_same_target():
    assert UbuntuAutonomousAgent._detect_action_loop([
        ("click", "lbl:search"),
        ("click", "lbl:search"),
    ]) is None
    assert UbuntuAutonomousAgent._detect_action_loop([
        ("click", "lbl:search"),
        ("click", "lbl:search"),
        ("click", "lbl:search"),
    ]) == "repeated_target"
