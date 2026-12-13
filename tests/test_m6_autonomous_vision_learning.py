"""
M4 (`M6_Agent`) verification tests:
- ModelManager.plan_ubuntu_vision_step (qwen2.5vl:7b image path + qwen3:8b text fallback + <think> stripping)
- ModelManager.locate_ui_mark(allow_positional_fallback=False)
- UbuntuAutonomousAgent full simulated YouTube hover/search/click-video walkthrough:
  * SoM + OCR grounding catalog & visual diff verification (`verified` vs `no_change`)
  * Trial-and-error reflection & `failed_attempts` feedback + automatic repair on repeated identical failures
  * Automatic skill distillation into UbuntuSkillMemory (SQLite + Markdown) & recall on second run
- Label-aware risk classification (Green / Amber / Red)
- Pause/Resume steering lesson, Take Over before/after demonstration learning, and `needs_help` pause
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from PIL import Image, ImageDraw

from core.memory import SemanticMemory
from core.model_manager import ModelManager
from core.remote_task_client import JobStatus
from core.spatial import SpatialGroundingEngine
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from tools.ubuntu_skill_memory import UbuntuSkillMemory


def _make_yt_frame(stage: str) -> Image.Image:
    """Renders distinct high-contrast synthetic Ubuntu Chrome YouTube frames for perceptual verification."""
    img = Image.new("RGB", (960, 540), color=(24, 22, 20))
    draw = ImageDraw.Draw(img)
    # Browser chrome bar
    draw.rectangle((0, 0, 960, 46), fill=(40, 36, 33))
    # Inactive decorative banner
    draw.rectangle((30, 66, 210, 102), fill=(68, 56, 44), outline=(225, 163, 71), width=2)
    # Search input box
    search_fill = (250, 246, 240) if stage == "search_focused" else (52, 48, 44)
    draw.rectangle((250, 62, 680, 106), fill=search_fill, outline=(225, 163, 71), width=2)

    if stage == "search_results":
        # Two prominent video result cards
        draw.rectangle((80, 150, 440, 340), fill=(190, 95, 42), outline=(241, 237, 232), width=3)
        draw.rectangle((480, 150, 840, 340), fill=(72, 125, 98), outline=(241, 237, 232), width=2)
    elif stage == "video_playing":
        # Full video player region
        draw.rectangle((60, 120, 900, 490), fill=(215, 155, 65), outline=(241, 237, 232), width=4)
        draw.polygon([(445, 265), (445, 345), (525, 305)], fill=(20, 18, 16))
    return img


class _YouTubeSimRemoteGUI:
    is_remote = True

    def __init__(self):
        self.stage = "desktop"
        self.active_window = "Desktop"
        self.active_job_id = None
        self.typed_text = ""
        self.released = 0
        self.actions: List[Dict[str, Any]] = []

    def set_active_job_id(self, jid):
        self.active_job_id = jid

    def get_active_window_title(self):
        return self.active_window

    def list_windows(self):
        return [{"id": "0x1", "title": self.active_window, "wm_class": "google-chrome", "active": True}]

    def capture_screenshot(self):
        return _make_yt_frame(self.stage)

    def open_url(self, url: str):
        self.actions.append({"op": "open_url", "url": url})
        self.stage = "home"
        self.active_window = "YouTube - Google Chrome"
        return {"status": "success", "url": url}

    def hover(self, x: int, y: int, duration: float = 0.35, dwell_sec: float = 0.25):
        self.actions.append({"op": "hover", "x": x, "y": y, "duration": duration})
        return {"status": "success", "x": x, "y": y}

    def hover_mark(self, mark_id: int, mark_dict: Dict[int, Dict[str, Any]], duration: float = 0.35, dwell_sec: float = 0.25):
        if mark_id not in mark_dict:
            return {"status": "error", "mark_id": mark_id, "message": "Mark not found"}
        tgt = mark_dict[mark_id]
        self.actions.append({"op": "hover_mark", "mark_id": mark_id, "name": tgt.get("name"), "duration": duration})
        return {"status": "success", "mark_id": mark_id}

    def click_mark(self, mark_id: int, mark_dict: Dict[int, Dict[str, Any]], move_duration: float = 0.0, hover_delay: float = 0.0, **_kw):
        if mark_id not in mark_dict:
            return {"status": "error", "mark_id": mark_id, "message": "Mark not found"}
        tgt = mark_dict[mark_id]
        name = str(tgt.get("name") or "")
        self.actions.append({"op": "click_mark", "mark_id": mark_id, "name": name, "move_duration": move_duration})
        if "search" in name.lower():
            self.stage = "search_focused"
        elif "python tutorial" in name.lower() or "video" in name.lower():
            self.stage = "video_playing"
        # Intentionally leave stage unchanged if clicking decorative banner -> triggers no_change
        return {"status": "success", "mark_id": mark_id}

    def click(self, x=None, y=None, button="left", clicks=1, move_duration=0.0, hover_delay=0.0):
        self.actions.append({"op": "click", "x": x, "y": y, "move_duration": move_duration})
        return {"status": "success"}

    def type_text(self, text: str):
        self.actions.append({"op": "type_text", "text": text})
        self.typed_text = text
        return {"status": "success", "text": text}

    def press_key(self, key: str):
        self.actions.append({"op": "press_key", "key": key})
        if key == "enter" and "python" in self.typed_text.lower():
            self.stage = "search_results"
        return {"status": "success", "key": key}

    def scroll(self, clicks: int, x=None, y=None):
        self.actions.append({"op": "scroll", "clicks": clicks})
        return {"status": "success"}

    def hotkey(self, *keys):
        self.actions.append({"op": "hotkey", "keys": list(keys)})
        return {"status": "success"}

    def release_all_inputs(self):
        self.released += 1
        return {"status": "success"}


def test_model_manager_plan_ubuntu_vision_step_and_positional_fallback():
    with patch.object(ModelManager, "_fetch_available_models", return_value=["qwen3:8b", "qwen2.5vl:7b"]):
        mm = ModelManager()

    # 1. locate_ui_mark(allow_positional_fallback=False) returns not_found when unreachable
    marks = {1: {"id": 1, "name": "Menu", "center_x": 20, "center_y": 20}}
    nf = mm.locate_ui_mark("Nonexistent Target Button", marks, som_image_path=None, dry_run=False, allow_positional_fallback=False)
    assert nf["status"] == "not_found"
    assert nf["mark_id"] is None

    # 2. VLM qwen2.5vl:7b path attaches som_image_b64 and strips <think> blocks
    captured_payloads: List[Dict[str, Any]] = []

    class _FakeResp:
        status_code = 200

        def json(self):
            return {
                "message": {
                    "content": '<think>Look at [2]</think>\n```json\n{"thought": "Click Search YouTube", "action": "click_mark", "args": {"mark_id": 2}}\n```'
                }
            }

    def fake_post(url, json=None, timeout=None):
        captured_payloads.append(json)
        return _FakeResp()

    with patch("core.model_manager.requests.post", side_effect=fake_post):
        step = mm.plan_ubuntu_vision_step(
            "Open YouTube and search Python projects",
            som_image_b64="AAAA_FAKE_B64",
            catalog_text="[2] Search YouTube (search_box) @ (465, 84)",
            active_window="YouTube - Google Chrome",
            ocr_text=["Search YouTube"],
            train_mode=True,
        )

    assert step is not None
    assert step["action"] == "click_mark"
    assert step["args"]["mark_id"] == 2
    assert step["model_used"] == "qwen2.5vl:7b"
    chat_payloads = [p for p in captured_payloads if isinstance(p, dict) and "messages" in p]
    assert len(chat_payloads) == 1
    assert chat_payloads[0]["model"] == "qwen2.5vl:7b"
    assert chat_payloads[0]["messages"][1]["images"] == ["AAAA_FAKE_B64"]

    # 3. Text/SoM fallback path uses qwen3:8b when vision model is unavailable
    mm.available_models = ["qwen3:8b"]
    mm.current_loaded_model = "qwen3:8b"
    captured_payloads.clear()
    with patch("core.model_manager.requests.post", side_effect=fake_post):
        step_txt = mm.plan_ubuntu_vision_step(
            "Open YouTube and search Python projects",
            som_image_b64="AAAA_FAKE_B64",
            catalog_text="[2] Search YouTube (search_box) @ (465, 84)",
        )
    assert step_txt is not None
    assert step_txt["model_used"] == "qwen3:8b"
    chat_payloads_txt = [p for p in captured_payloads if isinstance(p, dict) and "messages" in p]
    assert len(chat_payloads_txt) == 1
    assert "images" not in chat_payloads_txt[0]["messages"][1]


def test_youtube_walkthrough_trial_and_error_learning_and_recall(tmp_path):
    db_file = tmp_path / "m4_learning.db"
    vault_dir = tmp_path / "vault"
    mem = SemanticMemory(db_path=str(db_file), vault_dir=str(vault_dir))
    sk_mem = UbuntuSkillMemory(memory=mem)
    gui = _YouTubeSimRemoteGUI()
    spatial = SpatialGroundingEngine()

    def fake_ocr(screenshot_img=None, **_kw):
        if gui.stage in ("desktop", "home"):
            return [
                {"text": "YouTube Banner", "bbox": [35, 70, 170, 28], "confidence": 0.96},
                {"text": "Search", "bbox": [260, 68, 400, 32], "confidence": 0.99},
            ]
        if gui.stage == "search_focused":
            return [
                {"text": "YouTube Banner", "bbox": [35, 70, 170, 28], "confidence": 0.96},
                {"text": "Search", "bbox": [260, 68, 400, 32], "confidence": 0.99},
            ]
        if gui.stage == "search_results":
            return [
                {"text": "Python Tutorial for Beginners", "bbox": [90, 160, 340, 170], "confidence": 0.98},
                {"text": "Other Video", "bbox": [490, 160, 340, 170], "confidence": 0.95},
            ]
        return [{"text": "Now Playing Python Tutorial", "bbox": [120, 200, 360, 40], "confidence": 0.99}]

    seen_contexts: List[Dict[str, Any]] = []

    def sim_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        seen_contexts.append(ctx)
        step = ctx["step"]
        marks = ctx.get("marks") or {}
        if step == 1:
            return {"thought": "Open YouTube in Ubuntu Chrome", "action": "open_url", "args": {"url": "https://www.youtube.com"}}
        if step == 2:
            # Deliberately click wrong banner mark first to exercise trial-and-error reflexion
            banner_id = next((mid for mid, m in marks.items() if "banner" in (m.get("name") or "").lower()), 1)
            return {"thought": "Hover & click wrong banner area", "action": "click_mark", "args": {"mark_id": banner_id}}
        if step == 3:
            # Verify failed_attempts from step 2 reached the planner!
            assert len(ctx.get("failed_attempts") or []) == 1
            search_id = next((mid for mid, m in marks.items() if "search" in (m.get("name") or "").lower()), 2)
            return {"thought": "Hover near Search box", "action": "hover", "args": {"mark_id": search_id, "duration": 0.25}}
        if step == 4:
            search_id = next((mid for mid, m in marks.items() if "search" in (m.get("name") or "").lower()), 2)
            return {"thought": "Click Search input box", "action": "click_mark", "args": {"mark_id": search_id}}
        if step == 5:
            return {"thought": "Type search query", "action": "type_text", "args": {"text": "python projects"}}
        if step == 6:
            return {"thought": "Submit YouTube search", "action": "press_key", "args": {"key": "enter"}}
        if step == 7:
            vid_id = next((mid for mid, m in marks.items() if "python tutorial" in (m.get("name") or "").lower()), 1)
            return {"thought": "Click Python Tutorial video", "action": "click_mark", "args": {"mark_id": vid_id}}
        return {"thought": "YouTube video is now playing", "action": "done", "summary": "Opened YouTube, searched python projects, and opened Python Tutorial."}

    with patch.object(spatial, "extract_screen_text_ocr", side_effect=fake_ocr):
        agent = UbuntuAutonomousAgent(
            gui_control=gui,
            spatial=spatial,
            memory=mem,
            skill_memory=sk_mem,
            train_mode=True,
            planner_fn=sim_planner,
            use_llm_planner=False,
            step_delay_sec=0.0,
        )
        res = agent.run_goal("job_yt_learn_1", "Open YouTube and search Python projects", max_steps=12)

    assert res["status"] == JobStatus.COMPLETED.value
    assert res["train_mode"] is True
    # Check missed step telemetry (step 2) vs recovered search click (step 4)
    missed_step = res["steps"][1]
    assert missed_step["verification"] == "no_change"
    assert "no visible change" in missed_step["reflection"].lower()
    assert res["steps"][3]["verification"] == "verified"
    assert res["steps"][6]["verification"] == "verified"

    # Learned skill automatically saved in SQLite + Markdown with failure lessons
    learned = res.get("learned_skill")
    assert learned is not None
    assert learned["source"] == "train_mode"
    assert os.path.exists(learned["markdown_path"])
    assert len(learned["failure_lessons"]) >= 1

    # On a second run with matching goal, UbuntuSkillMemory recalls the learned skill into planner context!
    recalled_seen: List[Dict[str, Any]] = []
    with patch.object(spatial, "extract_screen_text_ocr", side_effect=fake_ocr):
        agent2 = UbuntuAutonomousAgent(
            gui_control=gui,
            spatial=spatial,
            memory=mem,
            skill_memory=sk_mem,
            planner_fn=lambda ctx: recalled_seen.append(ctx) or {"action": "done", "summary": "Done from recall"},
            use_llm_planner=False,
            step_delay_sec=0.0,
        )
        res2 = agent2.run_goal("job_yt_recall_2", "open youtube and search python", max_steps=4)

    assert res2["status"] == JobStatus.COMPLETED.value
    assert len(recalled_seen[0]["matched_skills"]) >= 1
    assert recalled_seen[0]["matched_skills"][0]["slug"] == learned["slug"]

    mem.close()


def test_repeated_identical_failure_auto_repair():
    gui = _YouTubeSimRemoteGUI()
    gui.stage = "home"
    gui.active_window = "YouTube - Google Chrome"
    spatial = SpatialGroundingEngine()

    def fake_ocr(screenshot_img=None, **_kw):
        return [
            {"text": "Banner Ad Button", "bbox": [35, 70, 170, 28], "confidence": 0.95},
            {"text": "Search Box", "bbox": [260, 68, 400, 32], "confidence": 0.99},
        ]

    # Stubborn planner repeats the inactive Banner Ad Button twice on the identical screen
    chosen_bad: Dict[str, int] = {}

    def stubborn_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        if ctx["step"] <= 2:
            if "id" not in chosen_bad:
                chosen_bad["id"] = next(
                    (mid for mid, m in (ctx.get("marks") or {}).items() if "banner" in (m.get("name") or "").lower()),
                    1,
                )
            return {"thought": "Click decoy banner", "action": "click_mark", "args": {"mark_id": chosen_bad["id"]}}
        return {"action": "done", "summary": "Recovered"}

    with patch.object(spatial, "extract_screen_text_ocr", side_effect=fake_ocr):
        agent = UbuntuAutonomousAgent(
            gui_control=gui,
            spatial=spatial,
            planner_fn=stubborn_planner,
            use_llm_planner=False,
            step_delay_sec=0.0,
        )
        res = agent.run_goal("job_repair_1", "Click search", max_steps=5)

    assert res["status"] == JobStatus.COMPLETED.value
    assert res["steps"][0]["verification"] == "no_change"
    assert res["steps"][1]["repair_attempted"] is True
    assert res["steps"][1]["mark_id"] != chosen_bad["id"] or res["steps"][1]["action"] != "click_mark"


def test_label_aware_risk_classification_and_steering_takeover_needs_help(tmp_path):
    # 1. Label-aware Green / Amber / Red risk tiers
    assert UbuntuAutonomousAgent.classify_action_risk("click_mark", {"mark_id": 1}, target_label="Search")["tier"] == "green"
    assert UbuntuAutonomousAgent.classify_action_risk("click_mark", {"mark_id": 2}, target_label="Python Tutorial")["tier"] == "green"
    assert UbuntuAutonomousAgent.classify_action_risk("hover", {"mark_id": 2}, target_label="Send")["tier"] == "green"

    for amber_lbl in ("Send", "Submit Form", "Pay Now"):
        r = UbuntuAutonomousAgent.classify_action_risk("click_mark", {"mark_id": 3}, target_label=amber_lbl)
        assert r["tier"] == "amber" and r["requires_approval"] is True

    r_red_del = UbuntuAutonomousAgent.classify_action_risk("click_mark", {"mark_id": 4}, target_label="Delete Account")
    assert r_red_del["tier"] == "red" and r_red_del["requires_approval"] is True

    r_red_pw = UbuntuAutonomousAgent.classify_action_risk("type_text", {"text": "hunter2"}, target_label="Password Input")
    assert r_red_pw["tier"] == "red" and r_red_pw["requires_approval"] is True

    # 2. Steering, Takeover demonstration, and needs_help auto-pause
    db_file = tmp_path / "m4_coop.db"
    vault_dir = tmp_path / "vault"
    mem = SemanticMemory(db_path=str(db_file), vault_dir=str(vault_dir))
    sk_mem = UbuntuSkillMemory(memory=mem)
    gui = _YouTubeSimRemoteGUI()

    step_counter = {"n": 0}

    def coop_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        step_counter["n"] += 1
        if step_counter["n"] == 1:
            return {"action": "needs_help", "thought": "CAPTCHA or login needed", "summary": "Please log in cleanly."}
        return {"action": "done", "thought": "Continuing after help", "summary": "Finished after owner help."}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        memory=mem,
        skill_memory=sk_mem,
        planner_fn=coop_planner,
        use_llm_planner=False,
        wait_poll_sec=0.01,
        step_delay_sec=0.0,
    )

    out_holder: Dict[str, Any] = {}
    t = threading.Thread(
        target=lambda: out_holder.setdefault("res", agent.run_goal("job_help_1", "Open Discord and check DMs", max_steps=6)),
        daemon=True,
    )
    t.start()

    # Wait until needs_help pauses job cleanly
    deadline = time.time() + 3.0
    while time.time() < deadline:
        st = agent.get_job_state("job_help_1")
        if st and st["status"] == JobStatus.PAUSED.value:
            break
        time.sleep(0.02)
    assert agent.get_job_state("job_help_1")["status"] == JobStatus.PAUSED.value
    assert gui.released >= 1

    # Takeover demonstration + Resume steering both record lessons into UbuntuSkillMemory
    agent.takeover("job_help_1", active=True)
    gui.active_window = "Discord - Signed In"
    agent.takeover("job_help_1", active=False, handoff_note="Completed 2FA login")
    agent.resume("job_help_1", instruction="Always click server sidebar first")

    t.join(timeout=3.0)
    assert out_holder["res"]["status"] == JobStatus.COMPLETED.value

    skills = sk_mem.list_skills("discord")
    assert len(skills) >= 1
    tips_joined = " | ".join(skills[0]["fallback_tips"])
    assert "Completed 2FA login" in tips_joined
    assert "Always click server sidebar first" in tips_joined

    mem.close()
