import json
import logging
import threading
from unittest.mock import MagicMock, patch

import pytest
import requests
from PIL import Image

from core.model_manager import ModelManager
from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from ui.services.remote_node_controller import format_step_feed_detail


def _make_mm(tags_ok=True, models=None):
    tags_resp = MagicMock()
    tags_resp.status_code = 200 if tags_ok else 500
    tags_resp.json.return_value = {"models": [{"name": m} for m in (models or ["qwen3:8b", "qwen2.5vl:7b"])]}
    sess = MagicMock()
    sess.get.return_value = tags_resp
    with patch("core.model_manager.ModelManager.check_gpu_residency", return_value=[]):
        mm = ModelManager(ollama_host="http://127.0.0.1:11434", session=sess)
    return mm, sess


def _make_agent(tmp_path, *, gui=None, spatial=None, model_mgr=None):
    return UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        model_mgr=model_mgr,
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )


def _read_audit(tmp_path):
    p = tmp_path / "audit.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_model_manager_sets_explicit_failure_reasons_and_logs_once(caplog):
    # 1. cancelled
    mm, sess = _make_mm()
    ev = threading.Event()
    ev.set()
    assert mm.plan_ubuntu_vision_step("open browser", cancel_event=ev) is None
    assert mm.last_failure_reason == "cancelled"

    # 2. blocked_by_gaming
    mm, sess = _make_mm()
    with patch.object(mm, "acquire_model", return_value={"status": "blocked_by_gaming"}):
        assert mm.plan_ubuntu_vision_step("open browser") is None
    assert mm.last_failure_reason == "blocked_by_gaming"

    # 3. model_unavailable
    mm, sess = _make_mm(tags_ok=True, models=["nomic-embed-text:latest"])
    assert mm.plan_ubuntu_vision_step("open browser") is None
    assert mm.last_failure_reason == "model_unavailable"

    # 4. http_500 with body snippet
    mm, sess = _make_mm()
    sess.post.return_value = MagicMock(status_code=500, text="VRAM OOM allocating KV cache")
    assert mm.plan_ubuntu_vision_step("open browser") is None
    assert mm.last_failure_reason == "http_500"
    assert "VRAM OOM" in mm.last_failure_detail

    # 5. timeout & logged only ONCE across repeated steps
    mm, sess = _make_mm()
    sess.post.side_effect = requests.exceptions.ReadTimeout("timed out at 20s")
    with caplog.at_level(logging.WARNING, logger="core.model_manager"):
        assert mm.plan_ubuntu_vision_step("open browser") is None
        assert mm.plan_ubuntu_vision_step("open browser") is None
    assert mm.last_failure_reason == "timeout"
    timeout_logs = [r for r in caplog.records if "[timeout]" in r.message]
    assert len(timeout_logs) == 1

    # 6. ollama_unreachable
    mm, sess = _make_mm()
    sess.post.side_effect = requests.exceptions.ConnectionError("Connection refused")
    assert mm.plan_ubuntu_vision_step("open browser") is None
    assert mm.last_failure_reason == "ollama_unreachable"

    # 7. empty_response
    mm, sess = _make_mm()
    empty_resp = MagicMock(status_code=200)
    empty_resp.iter_lines.return_value = [json.dumps({"message": {"content": ""}, "done": True})]
    sess.post.side_effect = None
    sess.post.return_value = empty_resp
    assert mm.plan_ubuntu_vision_step("open browser") is None
    assert mm.last_failure_reason == "empty_response"

    # 8. invalid_json
    mm, sess = _make_mm()
    bad_resp = MagicMock(status_code=200)
    bad_resp.iter_lines.return_value = [json.dumps({"message": {"content": "{not json"}, "done": True})]
    sess.post.return_value = bad_resp
    assert mm.plan_ubuntu_vision_step("open browser") is None
    assert mm.last_failure_reason == "invalid_json"


def test_failure_reason_lands_in_audit_needs_help_and_feed(tmp_path):
    mm, sess = _make_mm()
    sess.post.side_effect = requests.exceptions.ConnectionError("127.0.0.1:11434 refused")

    img = Image.new("RGB", (640, 360), color=(20, 20, 20))
    fake_gui = MagicMock()
    fake_gui.is_remote = True
    fake_gui.get_active_window_title.return_value = "Desktop"
    fake_gui.list_windows.return_value = []
    fake_gui.capture_screenshot.return_value = img
    fake_gui.release_all_inputs.return_value = {"status": "ok"}

    fake_spatial = MagicMock()
    fake_spatial.compute_frame_dhash.return_value = "0" * 16
    fake_spatial.annotate_remote_screen.return_value = {
        "image": img,
        "image_b64": "ZmFrZQ==",
        "mark_dict": {1: {"name": "Browser", "type": "icon", "center_x": 40, "center_y": 40, "bbox": [20, 20, 40, 40]}},
        "ocr_items": [],
        "catalog_text": "[1] Browser (icon) @ (40, 40)",
        "ocr_ms": 1.0,
        "som_ms": 1.0,
        "vision_scale": 1.0,
        "native_size": (640, 360),
        "vision_size": (640, 360),
    }

    agent = _make_agent(tmp_path, gui=fake_gui, spatial=fake_spatial, model_mgr=mm)
    feed_lines = []

    def _on_step(jid, rec):
        feed_lines.append(format_step_feed_detail(rec))
        if rec.get("action") == "needs_help":
            agent.cancel(jid)

    res = agent.run_goal("job_part8_2b_fail", "open web browser", max_steps=4, on_step_callback=_on_step)
    assert res["status"] == JobStatus.CANCELLED.value

    audit = _read_audit(tmp_path)
    step_entries = [e for e in audit if e.get("event") == "step"]
    assert len(step_entries) == 2
    assert step_entries[0]["action"] == "wait"
    assert step_entries[0]["plan_failure_reason"] == "ollama_unreachable"
    assert step_entries[1]["action"] == "needs_help"
    assert step_entries[1]["plan_failure_reason"] == "ollama_unreachable"

    help_events = [e for e in audit if e.get("event") == "needs_help"]
    assert len(help_events) == 1
    assert "ollama_unreachable" in help_events[0]["summary"]
    assert help_events[0]["plan_failure_reason"] == "ollama_unreachable"

    assert any("ollama_unreachable" in line for line in feed_lines)


def test_observe_errors_captured_retried_once_and_never_plan_on_empty_screen(tmp_path):
    img = Image.new("RGB", (640, 360), color=(20, 20, 20))
    fake_gui = MagicMock()
    fake_gui.is_remote = True
    fake_gui.get_active_window_title.return_value = "Desktop"
    fake_gui.list_windows.return_value = []
    fake_gui.capture_screenshot.return_value = img

    fake_spatial = MagicMock()
    fake_spatial.compute_frame_dhash.return_value = "0" * 16
    fake_spatial.annotate_remote_screen.side_effect = RuntimeError("RapidOCR init crashed")

    mm, sess = _make_mm()
    mm.plan_ubuntu_vision_step = MagicMock(side_effect=AssertionError("Planner must NOT be called when OCR/SoM failed"))

    agent = _make_agent(tmp_path, gui=fake_gui, spatial=fake_spatial, model_mgr=mm)
    obs = agent._observe()
    assert "RapidOCR init crashed" in obs["observe_error"]

    # Now run_goal: should retry _observe once (2 calls for step 1), fail step 1 without calling planner
    fake_spatial.annotate_remote_screen.reset_mock()
    feed = []

    def _on_step(jid, rec):
        feed.append(format_step_feed_detail(rec))
        agent.cancel(jid)

    agent.run_goal("job_part8_2b_obs", "open web browser", max_steps=3, on_step_callback=_on_step)
    assert fake_spatial.annotate_remote_screen.call_count == 2  # initial + 1 retry
    assert mm.plan_ubuntu_vision_step.call_count == 0

    audit = _read_audit(tmp_path)
    obs_steps = [e for e in audit if e.get("event") == "step" and e.get("action") == "observe"]
    assert len(obs_steps) == 1
    assert obs_steps[0]["status"] == "error"
    assert "RapidOCR init crashed" in obs_steps[0]["observe_error"]
    assert any("RapidOCR init crashed" in line for line in feed)


def test_non_counting_failures_do_not_burn_two_failure_counter(tmp_path):
    mm, sess = _make_mm()
    mm.acquire_model = MagicMock(return_value={"status": "blocked_by_gaming"})

    agent = _make_agent(tmp_path, model_mgr=mm)
    obs = {"active_window": "Desktop", "windows": [], "ocr_text": [], "marks": {}, "catalog_text": "", "som_image_b64": ""}

    # Gaming block returns needs_help with explicit reason and leaves failure counter at 0
    p1 = agent._plan_next_step("open browser", 1, [], obs, [])
    assert p1["action"] == "needs_help"
    assert p1["plan_failure_reason"] == "blocked_by_gaming"
    assert "game" in p1["summary"].lower()
    assert agent._consecutive_planner_failures == 0

    # Cancelled also does not increment consecutive_planner_failures
    class _StubState:
        consecutive_planner_failures = 0
        cancel_event = threading.Event()
        cancelled = True
    st = _StubState()
    st.cancel_event.set()
    p2 = agent._plan_next_step("open browser", 2, [], obs, [], st=st)
    assert p2["action"] == "wait"
    assert p2["plan_failure_reason"] == "cancelled"
    assert st.consecutive_planner_failures == 0

    # no_planner_configured also does not increment consecutive_planner_failures
    agent_no_mm = _make_agent(tmp_path, model_mgr=None)
    p3 = agent_no_mm._plan_next_step("open browser", 1, [], obs, [])
    assert p3["action"] == "needs_help"
    assert p3["plan_failure_reason"] == "no_planner_configured"
    assert agent_no_mm._consecutive_planner_failures == 0
