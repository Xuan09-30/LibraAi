"""
Part 10.1 tests:
- Extended sub-goal parser for:
  "search (for) X", "go inside the search box and search for X",
  "click (on) X", "open X", "play X", "go to X"
- Search requires results indicator / submission (unsubmitted text does not false-complete)
- Post-submit polling waits for delayed page load and auto-completes without extra steps
- Every audit step record includes a "goal_check" dict showing per-subgoal satisfied true/false
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from PIL import Image, ImageDraw

from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


class _DelayedWebGUI:
    is_remote = False

    def __init__(self, *, delayed_polls: int = 0):
        self.phase = "youtube_home"
        self.typed_text = ""
        self.delayed_polls = delayed_polls
        self._poll_calls = 0
        self.clicks: List[tuple] = []

    def set_active_job_id(self, _jid) -> None:
        return None

    def get_active_window_title(self) -> str:
        if self.phase == "youtube_results":
            return "roblox videos - YouTube - Google Chrome"
        if self.phase == "github":
            return "GitHub - Google Chrome"
        if self.phase == "playing":
            return "Lofi Hip Hop Radio - YouTube - Google Chrome"
        return "YouTube - Google Chrome"

    def list_windows(self) -> List[Dict[str, Any]]:
        return [{"id": "0x1", "title": self.get_active_window_title(), "wm_class": "google-chrome", "active": True}]

    def capture_screenshot(self, include_cursor: bool = False) -> Image.Image:
        if self.phase == "youtube_submitted_loading":
            self._poll_calls += 1
            if self._poll_calls >= self.delayed_polls:
                self.phase = "youtube_results"
        color = {
            "youtube_home": (30, 30, 45),
            "youtube_focused": (70, 70, 95),
            "youtube_typed": (110, 110, 140),
            "youtube_submitted_loading": (130, 130, 155),
            "youtube_results": (210, 220, 235),
            "github": (15, 25, 35),
            "playing": (120, 40, 140),
        }.get(self.phase, (30, 30, 45))
        img = Image.new("RGB", (1280, 720), color=color)
        if self.phase == "youtube_results":
            draw = ImageDraw.Draw(img)
            draw.rectangle([(40, 120), (600, 320)], fill=(240, 240, 240))
        return img

    def click(self, x=None, y=None, **_kw) -> Dict[str, Any]:
        self.clicks.append((x, y))
        if self.phase == "youtube_home":
            self.phase = "youtube_focused"
        elif self.phase == "youtube_typed":
            self.phase = "youtube_submitted_loading" if self.delayed_polls > 0 else "youtube_results"
        return {"status": "success", "x": x, "y": y, "cursor_x": x, "cursor_y": y}

    def type_text(self, text: str) -> Dict[str, Any]:
        self.typed_text = text
        self.phase = "youtube_typed"
        return {"status": "success"}

    def open_url(self, url: str) -> Dict[str, Any]:
        if "github" in url.lower():
            self.phase = "github"
        elif "youtube" in url.lower():
            self.phase = "youtube_home"
        return {"status": "success", "url": url}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _WebSpatial:
    def __init__(self, gui: _DelayedWebGUI):
        self.gui = gui

    def compute_frame_dhash(self, _img) -> str:
        return f"dh_{self.gui.phase}_{self.gui._poll_calls}"

    def annotate_remote_screen(self, _img) -> Dict[str, Any]:
        if self.gui.phase == "youtube_typed":
            ocr = [{"text": self.gui.typed_text}, {"text": "Search"}]
        elif self.gui.phase == "youtube_results":
            ocr = [{"text": "YouTube"}, {"text": "roblox videos"}, {"text": "Top Roblox Games"}]
        elif self.gui.phase == "github":
            ocr = [{"text": "GitHub"}, {"text": "Dashboard"}]
        elif self.gui.phase == "playing":
            ocr = [{"text": "Lofi Hip Hop Radio"}, {"text": "Playing"}]
        else:
            ocr = [{"text": "YouTube"}, {"text": "Search"}]
        return {
            "mark_dict": {
                16: {"name": "Search", "type": "button", "center_x": 478, "center_y": 157, "bbox": [450, 145, 56, 24]},
                18: {"name": "Search button", "type": "button", "center_x": 711, "center_y": 157, "bbox": [690, 145, 42, 24]},
            },
            "ocr_items": ocr,
            "catalog_text": "[16] Search (button) @ (478,157)\n[18] Search button (button) @ (711,157)",
            "image_b64": "",
            "vision_scale": 1.0,
            "native_size": (1280, 720),
            "vision_size": (1280, 720),
        }


@pytest.mark.parametrize(
    "goal,expected_kinds",
    [
        ("search for roblox videos", ["search"]),
        ("go inside the youtube search box and search for roblox videos", ["navigate", "search"]),
        ("click on youtube", ["navigate"]),
        ("open terminal", ["open_app"]),
        ("play lofi hip hop", ["play"]),
        ("go to github.com", ["navigate"]),
    ],
)
def test_extended_subgoal_parser_phrasings(goal, expected_kinds):
    agent = UbuntuAutonomousAgent(use_llm_planner=False)
    sgs = agent._parse_goal_subgoals(goal)
    assert [sg["kind"] for sg in sgs] == expected_kinds


def test_unsubmitted_search_text_does_not_pass_until_submitted():
    agent = UbuntuAutonomousAgent(use_llm_planner=False)
    obs_typed = {
        "active_window": "YouTube - Google Chrome",
        "windows": [{"title": "YouTube - Google Chrome", "wm_class": "google-chrome", "active": True}],
        "url": "https://www.youtube.com",
        "ocr_text": ["YouTube", "roblox videos", "Search"],
    }
    hist_after_type = [
        {"step": 1, "action": "click_mark", "status": "success", "target_label": "Search"},
        {"step": 2, "action": "type_text", "status": "success", "args": {"text": "roblox videos"}},
    ]
    prog_before = agent._goal_progress_check(
        "go inside the youtube search box and search for roblox videos",
        obs_typed,
        hist_after_type,
    )
    assert prog_before["total"] == 2
    assert prog_before["all_satisfied"] is False
    assert prog_before["subgoals"][0]["satisfied"] is True  # youtube
    assert prog_before["subgoals"][1]["satisfied"] is False  # unsubmitted search

    # After clicking Search / results loading
    obs_results = {
        "active_window": "roblox videos - YouTube - Google Chrome",
        "windows": [{"title": "roblox videos - YouTube - Google Chrome", "wm_class": "google-chrome", "active": True}],
        "url": "https://www.youtube.com/results?search_query=roblox+videos",
        "ocr_text": ["YouTube", "roblox videos", "3.2M views"],
    }
    hist_submitted = hist_after_type + [
        {"step": 3, "action": "click_mark", "status": "success", "target_label": "Search button"},
    ]
    prog_after = agent._goal_progress_check(
        "go inside the youtube search box and search for roblox videos",
        obs_results,
        hist_submitted,
    )
    assert prog_after["all_satisfied"] is True


def test_search_job_with_delayed_load_polls_and_completes_with_audit_goal_check(tmp_path):
    gui = _DelayedWebGUI(delayed_polls=4)
    spatial = _WebSpatial(gui)
    audit_path = tmp_path / "audit_10_1.jsonl"

    plans = [
        {"thought": "Focus search box", "action": "click_mark", "args": {"mark_id": 16}},
        {"thought": "Type query", "action": "type_text", "args": {"text": "roblox videos"}},
        {"thought": "Click Search button", "action": "click_mark", "args": {"mark_id": 18}},
        # Should never reach step 4 because delayed polling after step 3 detects results
        {"thought": "Click Search button again", "action": "click_mark", "args": {"mark_id": 18}},
    ]

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        planner_fn=lambda ctx: plans[ctx["step"] - 1],
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
        submit_poll_timeout_sec=0.6,
        submit_poll_interval_sec=0.05,
    )

    res = agent.run_goal(
        "job_624_repro",
        "go inside the youtube search box and search for roblox videos",
        max_steps=8,
    )

    assert res["status"] == JobStatus.COMPLETED.value
    assert res["goal_reached_auto"] is True
    assert "Goal reached at step 3" in res["summary"]
    assert len(gui.clicks) == 2  # step 1 (focus) + step 3 (search), no duplicate step 4 click

    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    step_events = [ev for ev in audit if ev.get("event") == "step"]
    assert len(step_events) >= 3
    for ev in step_events:
        assert "goal_check" in ev
        assert isinstance(ev["goal_check"]["subgoals"], list)
    # Step 3 audit goal_check must show both sub-goals satisfied
    step3_ev = [ev for ev in step_events if ev.get("step") == 3 and ev.get("action") == "click_mark"][0]
    assert step3_ev["goal_check"]["all_satisfied"] is True


def test_click_on_youtube_completes_on_first_satisfied_step(tmp_path):
    gui = _DelayedWebGUI(delayed_polls=0)
    spatial = _WebSpatial(gui)
    plans = [
        {"thought": "Click YouTube bookmark", "action": "click_mark", "args": {"mark_id": 16}},
        {"thought": "Click URL bar", "action": "click", "args": {"x": 201, "y": 105}},
    ]
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        planner_fn=lambda ctx: plans[ctx["step"] - 1],
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_click_yt.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    res = agent.run_goal("job_972_repro", "click on youtube", max_steps=6)
    assert res["status"] == JobStatus.COMPLETED.value
    assert res["verified"] is True
    assert res["goal_reached_auto"] is True
    assert len(gui.clicks) == 1
