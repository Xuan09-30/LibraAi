"""
Day 2 regression tests:
  1. Post-step early exit terminates immediately when `goal_check.all_satisfied == True`,
     even when the step that finished waiting was a timeout-fallback `wait` (`job_8fa2839963` repro).
  2. Pre-plan early exit terminates immediately on step > 1 when the goal is already satisfied
     in the new observation (without invoking the planner again), while keeping the password-prompt
     safety guard higher priority.
  3. Warm Ollama planner timeout bumped from 20.0s to 40.0s (and `ModelManager.plan_ubuntu_vision_step`
     default `timeout` bumped from 18.0s to 40.0s), keeping cold-load timeout at 60.0s.
"""

from __future__ import annotations

import inspect
import json
from typing import Any, Dict, List

from PIL import Image

from core.model_manager import ModelManager
from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


class _LateBrowserGUI:
    is_remote = False

    def __init__(self, *, open_on_wait: bool = True, unlock_prompt_on_step2: bool = False):
        self.open_on_wait = open_on_wait
        self.unlock_prompt_on_step2 = unlock_prompt_on_step2
        self.phase = "desktop"
        self.clicks: List[tuple] = []

    def set_active_job_id(self, _jid) -> None:
        return None

    def get_active_window_title(self) -> str:
        if self.phase == "browser_unlock":
            return "Unlock Keyring - Google Chrome"
        if self.phase == "browser":
            return "New Tab - Google Chrome"
        return "Desktop"

    def list_windows(self) -> List[Dict[str, Any]]:
        if self.phase in ("browser", "browser_unlock"):
            return [{"id": "0x2", "title": self.get_active_window_title(), "wm_class": "google-chrome", "active": True}]
        return [{"id": "0x1", "title": "Desktop", "wm_class": "xfdesktop", "active": True}]

    def capture_screenshot(self, include_cursor: bool = False) -> Image.Image:
        color = (200, 210, 230) if self.phase.startswith("browser") else (25, 25, 35)
        return Image.new("RGB", (1280, 720), color=color)

    def click(self, x=None, y=None, **_kw) -> Dict[str, Any]:
        self.clicks.append((x, y))
        return {"status": "success", "x": x, "y": y, "cursor_x": x, "cursor_y": y}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _LateBrowserSpatial:
    def __init__(self, gui: _LateBrowserGUI):
        self.gui = gui

    def compute_frame_dhash(self, _img) -> str:
        return f"dh_{self.gui.phase}"

    def annotate_remote_screen(self, _img) -> Dict[str, Any]:
        if self.gui.phase == "browser_unlock":
            ocr = [{"text": "Unlock Login Keyring"}, {"text": "Password"}]
        elif self.gui.phase == "browser":
            ocr = [{"text": "Google"}, {"text": "Search"}]
        else:
            ocr = [{"text": "Applications"}, {"text": "Web Browser"}]
        return {
            "mark_dict": {
                17: {"name": "Web Browser", "type": "icon", "center_x": 669, "center_y": 696, "bbox": [650, 680, 38, 32]},
            },
            "ocr_items": ocr,
            "catalog_text": "[17] Web Browser (icon) @ (669,696)",
            "image_b64": "",
            "vision_scale": 1.0,
            "native_size": (1280, 720),
            "vision_size": (1280, 720),
        }


class _TimeoutOnStep2ModelManager:
    def __init__(self, gui: _LateBrowserGUI):
        self.gui = gui
        self.calls: List[Dict[str, Any]] = []
        self.last_failure_reason = ""
        self.last_failure_detail = ""

    def plan_ubuntu_vision_step(self, goal: str, *, timeout: float | None = None, **kwargs: Any):
        self.calls.append({"goal": goal, "timeout": timeout})
        if len(self.calls) == 1:
            return {"thought": "Click browser icon", "action": "click", "args": {"mark_id": 17}}
        # Simulate step 2 warm timeout during which Chrome finishes opening
        self.gui.phase = "browser"
        self.last_failure_reason = "timeout"
        self.last_failure_detail = "ReadTimeout"
        return None


def test_wait_step_exits_immediately_when_goal_satisfied(tmp_path):
    """Reproduces job_8fa2839963: wait fallback on step 2 observes browser open and must exit immediately."""
    import threading

    gui = _LateBrowserGUI()
    spatial = _LateBrowserSpatial(gui)
    mm = _TimeoutOnStep2ModelManager(gui)
    audit_path = tmp_path / "audit_wait_exit.jsonl"

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        model_mgr=mm,
        use_llm_planner=True,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    result_box: Dict[str, Any] = {}

    def _run() -> None:
        result_box["out"] = agent.run_goal("job_8fa2839963_repro", "open web browser", max_steps=6)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=3.0)
    if t.is_alive():
        agent.cancel("job_8fa2839963_repro")
        t.join(timeout=2.0)

    res = result_box["out"]

    assert res["status"] == JobStatus.COMPLETED.value
    assert res["verified"] is True
    assert res["goal_reached_auto"] is True
    assert "Goal reached at step 2" in res["summary"]
    assert len(mm.calls) == 2
    assert mm.calls[0]["timeout"] == 60.0
    assert mm.calls[1]["timeout"] == 40.0

    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    step2 = [ev for ev in audit if ev.get("event") == "step" and ev.get("step") == 2 and ev.get("action") == "wait"][0]
    assert step2["goal_check"]["all_satisfied"] is True


def test_pre_plan_exits_on_step_gt_1_when_goal_already_satisfied(tmp_path):
    """If goal becomes satisfied between step 1 and step 2 (e.g., after pause/resume), exit before planning step 2."""
    gui = _LateBrowserGUI()
    spatial = _LateBrowserSpatial(gui)
    planner_calls: List[int] = []

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        planner_calls.append(ctx["step"])
        if ctx["step"] == 1:
            return {"thought": "Click browser", "action": "click", "args": {"mark_id": 17}}
        raise AssertionError("Planner must not be called on step 2 when goal is already satisfied")

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        planner_fn=_planner,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_preplan.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    orig_observe = agent._observe
    obs_count = {"n": 0}

    # Inject a transient observe_error on post-step 1 so step 2 must re-observe fresh state
    # where the browser is now open.
    def _observe_with_stale_post(*args, **kwargs):
        obs_count["n"] += 1
        if obs_count["n"] == 2:
            out = orig_observe(*args, **kwargs)
            out["observe_error"] = "transient"
            return out
        if obs_count["n"] == 3:
            gui.phase = "browser"
        return orig_observe(*args, **kwargs)

    agent._observe = _observe_with_stale_post  # type: ignore[method-assign]
    res = agent.run_goal("job_preplan", "open web browser", max_steps=5)

    assert res["status"] == JobStatus.COMPLETED.value
    assert res["verified"] is True
    assert res["goal_reached_auto"] is True
    assert planner_calls == [1]


def test_model_manager_plan_ubuntu_vision_step_default_timeout():
    sig = inspect.signature(ModelManager.plan_ubuntu_vision_step)
    default_timeout = sig.parameters["timeout"].default
    assert 35.0 <= float(default_timeout) <= 40.0
