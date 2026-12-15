"""
Part 9.1 tests:
- Deterministic _goal_progress_check for sub-goal parsing & matching
- Auto-completion on 'open web browser and search youtube' even if planner never emits 'done'
- VLM completion judge every 3rd step for inconclusive goals -> UNVERIFIED (no skill saved)
- Planner prompt includes subgoal_checklist and completion instruction
"""

from __future__ import annotations

import json
from typing import Any, Dict, List
from unittest.mock import MagicMock

from PIL import Image

from core.model_manager import ModelManager
from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from tools.ubuntu_skill_memory import UbuntuSkillMemory


class _YouTubeMockGUI:
    is_remote = False

    def __init__(self):
        self.step = 0
        self.active_window = "Desktop"
        self.windows: List[Dict[str, Any]] = [{"id": "0x1", "title": "Desktop", "wm_class": "xfdesktop", "active": True}]
        self.ocr_sequence = [
            [{"text": "Applications"}, {"text": "Web Browser"}],
            [{"text": "New Tab"}, {"text": "Search Google"}],
            [{"text": "YouTube"}, {"text": "Trending"}],
            [{"text": "YouTube"}, {"text": "Search"}],
        ]

    def set_active_job_id(self, _jid) -> None:
        return None

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return list(self.windows)

    def capture_screenshot(self, include_cursor: bool = False):
        col = (20 + self.step * 45) % 220
        return Image.new("RGB", (1280, 720), color=(col, col, 60))

    def launch_app(self, app: str, **_kw) -> Dict[str, Any]:
        self.step = max(self.step, 1)
        self.active_window = "New Tab - Google Chrome"
        self.windows = [{"id": "0x2", "title": "New Tab - Google Chrome", "wm_class": "google-chrome", "active": True}]
        return {"status": "success", "app": app}

    def open_url(self, url: str) -> Dict[str, Any]:
        self.step = max(self.step, 2)
        self.active_window = "YouTube - Google Chrome"
        self.windows = [{"id": "0x2", "title": "YouTube - Google Chrome", "wm_class": "google-chrome", "active": True}]
        return {"status": "success", "url": url}

    def click(self, x=None, y=None, **_kw) -> Dict[str, Any]:
        self.step += 1
        if self.step >= 3:
            self.active_window = "YouTube - Google Chrome"
            self.windows = [{"id": "0x2", "title": "YouTube - Google Chrome", "wm_class": "google-chrome", "active": True}]
        return {"status": "success", "x": x, "y": y, "cursor_x": x, "cursor_y": y}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _MockSpatial:
    def __init__(self, gui: _YouTubeMockGUI):
        self.gui = gui

    def compute_frame_dhash(self, _img) -> str:
        return f"hash_{self.gui.step}"

    def annotate_remote_screen(self, img) -> Dict[str, Any]:
        idx = min(self.gui.step, len(self.gui.ocr_sequence) - 1)
        rows = self.gui.ocr_sequence[idx]
        marks = {
            1: {"name": "Search", "type": "input", "center_x": 400, "center_y": 100, "bbox": [300, 80, 200, 40]},
            2: {"name": "Try searching to get started", "type": "text", "center_x": 500, "center_y": 300, "bbox": [400, 280, 200, 40]},
        }
        return {
            "mark_dict": marks,
            "ocr_items": rows,
            "catalog_text": "[1] Search (input) @ (400,100)\n[2] Try searching to get started (text) @ (500,300)",
            "image_b64": "",
            "vision_scale": 1.0,
            "native_size": (1280, 720),
            "vision_size": (1280, 720),
        }


def test_goal_progress_check_subgoal_evaluation():
    agent = UbuntuAutonomousAgent(use_llm_planner=False)

    # Even if Desktop shows "Web Browser" icon + "YouTube" bookmark text, no browser window is open -> not satisfied
    obs_desktop = {
        "active_window": "Desktop",
        "windows": [{"title": "Desktop", "wm_class": "xfdesktop", "active": True}],
        "ocr_text": ["Web Browser", "YouTube"],
    }
    prog0 = agent._goal_progress_check("open web browser and search youtube", obs_desktop, [])
    assert prog0["total"] == 2
    assert prog0["satisfied_count"] == 0
    assert prog0["all_satisfied"] is False

    # Chrome open on New Tab -> browser satisfied (1/2), youtube still false
    obs_chrome = {
        "active_window": "New Tab - Google Chrome",
        "windows": [{"title": "New Tab - Google Chrome", "wm_class": "google-chrome", "active": True}],
        "ocr_text": ["Google", "Search"],
    }
    prog1 = agent._goal_progress_check("open web browser and search youtube", obs_chrome, [])
    assert prog1["satisfied_count"] == 1
    assert prog1["all_satisfied"] is False

    # YouTube open in Chrome -> 2/2 satisfied
    obs_yt = {
        "active_window": "YouTube - Google Chrome",
        "windows": [{"title": "YouTube - Google Chrome", "wm_class": "google-chrome", "active": True}],
        "ocr_text": ["YouTube", "Try searching to get started"],
    }
    prog2 = agent._goal_progress_check("open web browser and search youtube", obs_yt, [])
    assert prog2["satisfied_count"] == 2
    assert prog2["all_satisfied"] is True


def test_open_browser_search_youtube_auto_completes_and_saves_skill(tmp_path):
    gui = _YouTubeMockGUI()
    spatial = _MockSpatial(gui)
    skill_mem = UbuntuSkillMemory(db_path=str(tmp_path / "mem.db"), vault_dir=str(tmp_path / "vault"))
    feed_steps: List[Dict[str, Any]] = []

    def _never_done_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        assert "subgoal_checklist" in ctx
        if ctx["step"] == 1:
            return {"thought": "Open browser", "action": "launch_app", "args": {"app": "chrome"}}
        if ctx["step"] == 2:
            return {"thought": "Open YouTube", "action": "open_url", "args": {"url": "https://www.youtube.com"}}
        return {"thought": "Click Search again", "action": "click_mark", "args": {"mark_id": 1}}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        skill_memory=skill_mem,
        planner_fn=_never_done_planner,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal(
        "job_auto_yt",
        "open web browser and search youtube",
        max_steps=18,
        on_step_callback=lambda _j, rec: feed_steps.append(rec),
    )

    assert res["status"] == JobStatus.COMPLETED.value
    assert res["verified"] is True
    assert res["goal_reached_auto"] is True
    assert "Goal reached at step 2" in res["summary"]
    assert len(res["steps"]) <= 4
    assert res["learned_skill"] is not None
    assert any("Goal reached at step 2" in str(s.get("summary") or "") for s in feed_steps)


def test_inconclusive_goal_triggers_completion_judge_every_3rd_step_unverified(tmp_path):
    gui = _YouTubeMockGUI()
    spatial = _MockSpatial(gui)
    skill_mem = UbuntuSkillMemory(db_path=str(tmp_path / "mem.db"), vault_dir=str(tmp_path / "vault"))
    skill_mem.save_skill = MagicMock(side_effect=AssertionError("Must not save skill on judge unverified completion"))  # type: ignore[method-assign]

    judge_calls: List[int] = []

    class _FakeModelMgr:
        def judge_ubuntu_goal_completion(self, goal: str, **_kw) -> Dict[str, Any]:
            judge_calls.append(len(judge_calls) + 1)
            return {"complete": True, "reason": "Layout appears organized"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        model_mgr=_FakeModelMgr(),
        skill_memory=skill_mem,
        planner_fn=lambda ctx: {"thought": "Adjust item", "action": "click_mark", "args": {"mark_id": 1}},
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal("job_judge_3", "tidy desktop workspace layout", max_steps=10)

    assert len(judge_calls) == 1
    assert res["status"] == JobStatus.COMPLETED.value
    assert res["verified"] is False
    assert res["learned_skill"] is None
    assert res["steps"][-1]["verification"] == "unverified"
    skill_mem.save_skill.assert_not_called()


def test_planner_prompt_includes_subgoal_checklist_and_done_instruction():
    mgr = ModelManager(ollama_host="http://127.0.0.1:11434")
    mgr.is_model_available = lambda _m: True  # type: ignore[method-assign]
    mgr.acquire_model = lambda _p, dry_run=False: {"active_model": "qwen3:8b", "keep_alive": "15m"}  # type: ignore[method-assign]

    captured: Dict[str, Any] = {}

    class _FakeResp:
        status_code = 200

        def json(self):
            return {"message": {"content": json.dumps({"thought": "Done", "action": "done", "summary": "Goal met"})}}

    def _fake_post(_url, json=None, timeout=None):
        captured["payload"] = json
        return _FakeResp()

    mgr._session.post = _fake_post  # type: ignore[method-assign]
    checklist = [{"id": "open:browser", "kind": "open_app", "label": "Open browser", "satisfied": True}]
    plan = mgr.plan_ubuntu_vision_step(
        "open web browser and search youtube",
        subgoal_checklist=checklist,
    )

    assert plan is not None
    assert plan["action"] == "done"
    sys_content = captured["payload"]["messages"][0]["content"]
    user_content = json.loads(captured["payload"]["messages"][1]["content"])
    assert 'return action "done"' in sys_content
    assert user_content["subgoal_checklist"] == checklist
