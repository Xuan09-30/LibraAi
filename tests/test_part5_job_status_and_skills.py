"""
Part 5 acceptance & regression tests:
- JobStatus.FAILED / timed_out on max_steps exhaustion (never COMPLETED) + skill decay
- Concrete post-condition check on action == "done" (verified / failed / unverified)
- Skill decay via record_attempt(..., success=False) on aborted/cancelled runs
- record_steering_lesson() and record_takeover_lesson() never increment success_count
- Semantic target descriptors in saved skills with raw mark_id and (x, y) stripped
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest
from PIL import Image

from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from tools.ubuntu_skill_memory import UbuntuSkillMemory


class _FakeGUI:
    """Minimal in-memory GUI stub for Part 5 tests."""

    is_remote = False

    def __init__(
        self,
        *,
        active_window: str = "Desktop",
        windows: Optional[List[Dict[str, Any]]] = None,
        with_screenshot: bool = True,
    ):
        self.active_window = active_window
        self.windows = windows if windows is not None else [{"id": "0x1", "title": active_window, "active": True}]
        self.with_screenshot = with_screenshot
        self.actions: List[Dict[str, Any]] = []
        self._scene_idx = 0

    def set_active_job_id(self, jid: Optional[str]) -> None:
        self.active_job_id = jid

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return list(self.windows)

    def capture_screenshot(self) -> Optional[Image.Image]:
        if not self.with_screenshot:
            return None
        base = 24 + (self._scene_idx * 70) % 180
        img = Image.new("RGB", (640, 360), color=(base, base, base))
        return img

    def launch_app(self, app: str, *, args=None, url=None, focus_if_running: bool = True) -> Dict[str, Any]:
        self._scene_idx += 1
        self.actions.append({"op": "launch_app", "app": app, "url": url})
        return {"status": "success", "app": app}

    def click(self, x=None, y=None, button="left", clicks=1, **_kw) -> Dict[str, Any]:
        self._scene_idx += 1
        self.actions.append({"op": "click", "x": x, "y": y})
        return {"status": "success"}

    def drag(self, x1, y1, x2, y2, **_kw) -> Dict[str, Any]:
        self._scene_idx += 1
        self.actions.append({"op": "drag", "x1": x1, "y1": y1, "x2": x2, "y2": y2})
        return {"status": "success"}

    def type_text(self, text: str) -> Dict[str, Any]:
        self._scene_idx += 1
        self.actions.append({"op": "type_text", "text": text})
        return {"status": "success"}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _FakeSpatial:
    """In-memory spatial grounding stub returning deterministic OCR + SoM marks."""

    def __init__(self, ocr_rows: Optional[List[Dict[str, Any]]] = None, marks: Optional[Dict[int, Dict[str, Any]]] = None):
        self.ocr_rows = ocr_rows if ocr_rows is not None else []
        self.marks = marks if marks is not None else {}

    def extract_screen_text_ocr(self, screenshot_img=None) -> List[Dict[str, Any]]:
        return list(self.ocr_rows)

    def capture_and_annotate(self, mode="som", screenshot_img=None, ocr_items=None):
        return screenshot_img, dict(self.marks)

    def format_marks_catalog(self, marks: Dict[int, Dict[str, Any]]) -> str:
        if not marks:
            return "(no UI elements detected)"
        return "\n".join(f"[{mid}] {m.get('type', 'button')}: {m.get('name', '')}" for mid, m in marks.items())


def _make_skill_memory(tmp_path) -> UbuntuSkillMemory:
    return UbuntuSkillMemory(
        db_path=str(tmp_path / "mem.db"),
        vault_dir=str(tmp_path / "vault"),
    )


def test_max_steps_exhaustion_marks_failed_timed_out_and_decays_recalled_skill(tmp_path):
    skill_mem = _make_skill_memory(tmp_path)
    seeded = skill_mem.save_skill(
        goal="Open Discord and check unread messages",
        title="Discord Check",
        steps=[{"step": 1, "action": "launch_app", "args": {"app": "discord"}}],
        target_app="discord",
        success=True,
    )
    assert seeded["success_count"] == 1
    assert seeded["fail_count"] == 0

    audit_path = tmp_path / "audit.jsonl"
    gui = _FakeGUI(active_window="Desktop")
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        skill_memory=skill_mem,
        planner_fn=lambda ctx: {"thought": "Waiting on Discord", "action": "wait", "args": {"seconds": 0.05}},
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal("job_timeout_1", "Open Discord and check unread messages", max_steps=2)

    assert res["status"] == JobStatus.FAILED.value
    assert res["status"] == "failed"
    assert res["status"] != JobStatus.COMPLETED.value
    assert res["timed_out"] is True
    assert res["error"] == "max_steps_exceeded"
    assert len(res["steps"]) == 2

    state = agent.get_job_state("job_timeout_1")
    assert state is not None
    assert state["status"] == JobStatus.FAILED.value

    decayed = skill_mem.get_skill(seeded["slug"])
    assert decayed is not None
    assert decayed["fail_count"] == 1
    assert decayed["success_count"] == 1

    audit_events = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(ev.get("event") == "goal_failed" and ev.get("reason") == "timed_out" for ev in audit_events)


@pytest.mark.parametrize(
    "case",
    [
        {
            "name": "explicit_title_and_ocr_pass",
            "goal": "Open dashboard settings",
            "active_window": "Settings - Control Center",
            "ocr_rows": [{"text": "Workspace Ready"}],
            "post_condition": {"expected_title": "Settings", "expected_ocr": "Workspace Ready"},
            "expected_status": JobStatus.COMPLETED.value,
            "expected_verified": True,
            "expected_done_verification": "verified",
            "expect_skill_saved": True,
            "expect_fail_decay": False,
        },
        {
            "name": "explicit_post_condition_mismatch",
            "goal": "Open dashboard settings",
            "active_window": "Desktop",
            "ocr_rows": [{"text": "Applications Menu"}],
            "post_condition": {"expected_title": "Settings", "expected_ocr": "Workspace Ready"},
            "expected_status": JobStatus.FAILED.value,
            "expected_verified": False,
            "expected_done_verification": "error",
            "expect_skill_saved": False,
            "expect_fail_decay": True,
        },
        {
            "name": "known_app_mismatch_still_desktop",
            "goal": "open Discord",
            "active_window": "Desktop",
            "ocr_rows": [{"text": "Trash"}],
            "post_condition": None,
            "expected_status": JobStatus.FAILED.value,
            "expected_verified": False,
            "expected_done_verification": "error",
            "expect_skill_saved": False,
            "expect_fail_decay": True,
        },
    ],
    ids=lambda c: c["name"],
)
def test_done_post_condition_verified_and_failed(tmp_path, case):
    skill_mem = _make_skill_memory(tmp_path)
    recalled = skill_mem.save_skill(
        goal=case["goal"],
        title=f"Seeded {case['name']}",
        steps=[{"step": 1, "action": "click", "args": {"button": "left"}, "target_label": "Target"}],
        success=True,
    )
    orig_save_skill = skill_mem.save_skill
    save_calls: List[Dict[str, Any]] = []

    def _spy_save_skill(*args, **kwargs):
        save_calls.append({"args": args, "kwargs": kwargs})
        return orig_save_skill(*args, **kwargs)

    skill_mem.save_skill = _spy_save_skill  # type: ignore[method-assign]

    gui = _FakeGUI(active_window=case["active_window"], with_screenshot=True)
    spatial = _FakeSpatial(ocr_rows=case["ocr_rows"])

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        if ctx["step"] == 1:
            return {"thought": "Perform action", "action": "click", "args": {"x": 120, "y": 80, "target_label": "Target"}}
        return {"thought": "Finished goal", "action": "done", "summary": "Completed task"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        skill_memory=skill_mem,
        planner_fn=_planner,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal(
        f"job_{case['name']}",
        case["goal"],
        matched_skill=recalled,
        post_condition=case["post_condition"],
        max_steps=4,
    )

    assert res["status"] == case["expected_status"]
    assert res["verified"] is case["expected_verified"]
    done_step = res["steps"][-1]
    assert done_step["action"] == "done"
    assert done_step["verification"] == case["expected_done_verification"]

    after_skill = skill_mem.get_skill(recalled["slug"])
    assert after_skill is not None
    if case["expect_skill_saved"]:
        assert len(save_calls) == 1
        assert res["learned_skill"] is not None
    else:
        assert save_calls == []
        assert res["learned_skill"] is None

    if case["expect_fail_decay"]:
        assert after_skill["fail_count"] == 1
    else:
        assert after_skill["fail_count"] == 0


def test_done_inconclusive_evidence_marks_unverified_and_does_not_save_skill(tmp_path):
    skill_mem = _make_skill_memory(tmp_path)
    skill_mem.save_skill = MagicMock(side_effect=AssertionError("save_skill must not be called when unverified"))  # type: ignore[method-assign]

    gui = _FakeGUI(active_window="Desktop", windows=[], with_screenshot=False)

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        if ctx["step"] == 1:
            return {"thought": "Brief pause", "action": "wait", "args": {"seconds": 0.05}}
        return {"thought": "Done", "action": "done", "summary": "Task finished"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        skill_memory=skill_mem,
        planner_fn=_planner,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal("job_unverified_1", "adjust workspace layout", max_steps=3)

    assert res["status"] == JobStatus.COMPLETED.value
    assert res["verified"] is False
    assert res["learned_skill"] is None
    done_step = res["steps"][-1]
    assert done_step["action"] == "done"
    assert done_step["verification"] == "unverified"
    skill_mem.save_skill.assert_not_called()


def test_cancelled_run_decays_recalled_skill_score(tmp_path):
    skill_mem = _make_skill_memory(tmp_path)
    bad_skill = skill_mem.save_skill(
        goal="Open YouTube and search jazz music",
        title="YouTube Jazz Search",
        steps=[{"step": 1, "action": "open_url", "args": {"url": "https://www.youtube.com"}}],
        target_app="youtube",
        target_domain="youtube.com",
        success=True,
    )
    before_matches = skill_mem.retrieve_matching_skills("Open YouTube and search jazz music", limit=2)
    assert len(before_matches) == 1
    score_before = before_matches[0]["score"]

    gui = _FakeGUI(active_window="Desktop")
    step1_started = threading.Event()
    result_box: Dict[str, Any] = {}

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        step1_started.set()
        return {"thought": "Wait before next action", "action": "wait", "args": {"seconds": 2.0}}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        skill_memory=skill_mem,
        planner_fn=_planner,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    t = threading.Thread(
        target=lambda: result_box.update(
            res=agent.run_goal("job_cancel_decay", "Open YouTube and search jazz music", max_steps=5)
        ),
        daemon=True,
    )
    t.start()
    assert step1_started.wait(timeout=2.0)
    time.sleep(0.05)
    agent.cancel("job_cancel_decay")
    t.join(timeout=3.0)
    assert not t.is_alive()

    assert result_box["res"]["status"] == JobStatus.CANCELLED.value

    decayed = skill_mem.get_skill(bad_skill["slug"])
    assert decayed is not None
    assert decayed["fail_count"] == 1
    assert decayed["success_count"] == 1

    after_matches = skill_mem.retrieve_matching_skills("Open YouTube and search jazz music", limit=2)
    assert len(after_matches) == 1
    assert after_matches[0]["score"] < score_before


def test_steering_and_takeover_lessons_do_not_increment_success_count(tmp_path):
    skill_mem = _make_skill_memory(tmp_path)

    # 1. Existing skill slug: success_count stays unchanged across steering and takeover lessons
    existing = skill_mem.save_skill(
        goal="Open Discord and check unread DMs",
        title="Discord Unread DMs",
        slug="discord_unread_dms",
        steps=[{"step": 1, "action": "launch_app", "args": {"app": "discord"}}],
        target_app="discord",
        success=True,
    )
    assert existing["success_count"] == 1

    steered_existing = skill_mem.record_steering_lesson(
        "Open Discord and check unread DMs",
        "Click Direct Messages icon on top left",
        step_context={"action": "click_mark", "target_label": "Direct Messages"},
        slug="discord_unread_dms",
    )
    assert steered_existing["success_count"] == 1
    assert steered_existing["fail_count"] == 0

    taken_existing = skill_mem.record_takeover_lesson(
        "Open Discord and check unread DMs",
        before_summary="win=Desktop",
        after_summary="win=Discord - Direct Messages",
        owner_note="Focused Discord and selected Direct Messages",
        slug="discord_unread_dms",
    )
    assert taken_existing["success_count"] == 1
    assert taken_existing["fail_count"] == 0
    assert any("Direct Messages icon" in t for t in taken_existing["fallback_tips"])
    assert any("manual takeover" in t.lower() for t in taken_existing["fallback_tips"])

    # 2. New skill slugs created directly via steering / takeover start with success_count == 0
    new_steered = skill_mem.record_steering_lesson(
        "Open Spotify and play chill mix",
        "Wait for Spotify home cards to load",
        slug="spotify_steering_new",
    )
    assert new_steered["source"] == "steering"
    assert new_steered["success_count"] == 0
    assert new_steered["fail_count"] == 0

    new_taken = skill_mem.record_takeover_lesson(
        "Open Blender and render preview",
        before_summary="win=Desktop",
        after_summary="win=Blender",
        owner_note="Dismissed splash dialog",
        slug="blender_takeover_new",
    )
    assert new_taken["source"] == "takeover"
    assert new_taken["success_count"] == 0
    assert new_taken["fail_count"] == 0


def test_saved_skills_store_semantic_descriptors_and_strip_mark_id_and_pixels(tmp_path):
    skill_mem = _make_skill_memory(tmp_path)

    # A. Direct save_skill sanitization check
    direct = skill_mem.save_skill(
        goal="Open GitHub and drag panel",
        slug="github_semantic_direct",
        steps=[
            {
                "step": 1,
                "action": "click_mark",
                "mark_id": 7,
                "args": {"mark_id": 7, "x": 450, "y": 190, "button": "left"},
                "target_label": "Repositories",
                "element_type": "link",
                "window_title": "GitHub - Google Chrome",
            },
            {
                "step": 2,
                "action": "drag",
                "args": {"x1": 100, "y1": 200, "x2": 300, "y2": 400, "duration": 0.4},
                "target_label": "Split Divider",
                "element_type": "handle",
                "window_title": "GitHub - Google Chrome",
            },
        ],
    )
    for st in direct["steps"]:
        assert "mark_id" not in st
        for forbidden_key in ("mark_id", "x", "y", "x1", "y1", "x2", "y2"):
            assert forbidden_key not in st["args"]
    assert direct["steps"][0]["target_label"] == "Repositories"
    assert direct["steps"][0]["element_type"] == "link"
    assert direct["steps"][0]["window_title"] == "GitHub - Google Chrome"
    assert direct["steps"][0]["args"]["button"] == "left"
    assert direct["steps"][1]["args"]["duration"] == 0.4

    # B. End-to-end UbuntuAutonomousAgent run_goal -> skill_memory.save_skill
    marks = {
        4: {
            "id": 4,
            "name": "User Settings",
            "type": "button",
            "center_x": 320,
            "center_y": 240,
            "bbox": (300, 220, 40, 40),
        }
    }
    gui = _FakeGUI(active_window="Discord - Home", with_screenshot=True)
    spatial = _FakeSpatial(ocr_rows=[{"text": "User Settings"}, {"text": "Discord"}], marks=marks)

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        if ctx["step"] == 1:
            return {"thought": "Click User Settings", "action": "click_mark", "args": {"mark_id": 4}}
        if ctx["step"] == 2:
            return {
                "thought": "Drag slider",
                "action": "drag",
                "args": {"x1": 10, "y1": 20, "x2": 90, "y2": 20, "target_label": "Volume Slider", "element_type": "slider"},
            }
        return {"thought": "Done", "action": "done", "summary": "Adjusted Discord settings"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        skill_memory=skill_mem,
        planner_fn=_planner,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal("job_semantic_1", "Open Discord and adjust settings", max_steps=5)
    assert res["status"] == JobStatus.COMPLETED.value
    assert res["verified"] is True
    learned = res["learned_skill"]
    assert learned is not None
    assert len(learned["steps"]) == 2

    step1, step2 = learned["steps"]
    assert step1["action"] == "click_mark"
    assert step1["target_label"] == "User Settings"
    assert step1["element_type"] == "button"
    assert step1["window_title"] == "Discord - Home"

    assert step2["action"] == "drag"
    assert step2["target_label"] == "Volume Slider"
    assert step2["element_type"] == "slider"
    assert step2["window_title"] == "Discord - Home"

    for st in learned["steps"]:
        assert "mark_id" not in st
        for forbidden_key in ("mark_id", "x", "y", "x1", "y1", "x2", "y2"):
            assert forbidden_key not in (st.get("args") or {})
