"""
Part 2 Acceptance & Regression Tests for `tools/ubuntu_autonomous_agent.py`.

Covers:
  1. Removal of `_query_ollama_planner` fallback from `UbuntuAutonomousAgent`.
  2. Cold-load (60.0s) vs warm (40.0s) planner timeouts via `_planner_warm`.
  3. Honest failure escalation: 1st invalid/failed plan -> `"wait"`, 2nd consecutive -> `"needs_help"`,
     and failure-counter reset after a valid plan.
  4. `_build_heuristic_plan` restricted strictly to `parse_messaging_goal` (never fabricating `"done"`).
  5. End-to-end `run_goal` with failing VLM planner stops with `"needs_help"` / non-completed status.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from typing import Any, Dict, List
from unittest.mock import patch

import pytest
from PIL import Image

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


class _DummyGUI:
    is_remote = True

    def __init__(self):
        self.active_job_id = None
        self.released = 0
        self.actions: List[Dict[str, Any]] = []

    def set_active_job_id(self, jid):
        self.active_job_id = jid

    def get_active_window_title(self):
        return "Ubuntu Desktop"

    def list_windows(self):
        return [{"id": "0x1", "title": "Ubuntu Desktop", "wm_class": "xfdesktop", "active": True}]

    def capture_screenshot(self):
        return Image.new("RGB", (320, 180), color=(25, 25, 25))

    def release_all_inputs(self):
        self.released += 1
        return {"status": "success"}


class _RecordingModelManager:
    def __init__(self, responses: List[Any]):
        self._responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def plan_ubuntu_vision_step(self, goal: str, *, timeout: float | None = None, **kwargs: Any) -> Any:
        idx = len(self.calls)
        self.calls.append({"goal": goal, "timeout": timeout, "kwargs": kwargs})
        item = self._responses[idx] if idx < len(self._responses) else None
        if isinstance(item, BaseException):
            raise item
        return item


def _base_obs() -> Dict[str, Any]:
    return {
        "active_window": "Ubuntu Desktop",
        "windows": [],
        "ocr_text": [],
        "marks": {},
        "catalog_text": "",
        "som_image_b64": "",
        "screen_dhash": "",
    }


def test_query_ollama_planner_removed_and_never_invoked(tmp_path):
    assert not hasattr(UbuntuAutonomousAgent, "_query_ollama_planner")

    mm = _RecordingModelManager([None, RuntimeError("planner timeout")])
    agent = UbuntuAutonomousAgent(
        gui_control=_DummyGUI(),
        model_mgr=mm,
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    assert not hasattr(agent, "_query_ollama_planner")

    with patch("requests.post", side_effect=AssertionError("Direct HTTP fallback must not be called")), \
         patch("urllib.request.urlopen", side_effect=AssertionError("Direct urllib fallback must not be called")):
        plan1 = agent._plan_next_step("open settings", 1, [], _base_obs(), [])
        plan2 = agent._plan_next_step("open settings", 2, [], _base_obs(), [])

    assert len(mm.calls) == 2
    assert plan1["action"] == "wait"
    assert plan2["action"] == "needs_help"
    assert plan2["plan_failure_reason"] == "planner_exception"
    assert "planner timeout" in plan2["summary"]


def test_cold_and_warm_planner_timeouts(tmp_path):
    mm = _RecordingModelManager([
        None,
        {"thought": "Click button", "action": "wait", "args": {"seconds": 0.1}},
        {"thought": "Click next", "action": "click", "args": {"x": 10, "y": 20}},
    ])
    agent = UbuntuAutonomousAgent(
        gui_control=_DummyGUI(),
        model_mgr=mm,
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    assert agent._planner_warm is False

    # 1st call fails -> stays cold (timeout=60.0)
    res1 = agent._plan_next_step("open settings", 1, [], _base_obs(), [])
    assert res1["action"] == "wait"
    assert mm.calls[0]["timeout"] == 60.0
    assert agent._planner_warm is False

    # Next call succeeds -> still cold on call (timeout=60.0), then marks _planner_warm=True
    res2 = agent._plan_next_step("open settings", 2, [], _base_obs(), [])
    assert res2["action"] == "wait"
    assert mm.calls[1]["timeout"] == 60.0
    assert agent._planner_warm is True

    # Subsequent call uses warm timeout (40.0)
    res3 = agent._plan_next_step("open settings", 3, [], _base_obs(), [])
    assert res3["action"] == "click"
    assert mm.calls[2]["timeout"] == 40.0


@pytest.mark.parametrize(
    "bad_output",
    [
        None,
        {"thought": "bad", "action": "not_a_real_action"},
        {"thought": "missing action"},
        "invalid string output",
        RuntimeError("connection refused"),
    ],
)
def test_consecutive_planner_failures_wait_then_needs_help_and_reset(tmp_path, bad_output):
    valid_plan = {"thought": "Scroll down", "action": "scroll", "args": {"clicks": -2}}
    mm = _RecordingModelManager([
        bad_output,
        valid_plan,
        bad_output,
        bad_output,
    ])
    agent = UbuntuAutonomousAgent(
        gui_control=_DummyGUI(),
        model_mgr=mm,
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    # Isolated 1st failure -> "wait"
    p1 = agent._plan_next_step("check calendar", 1, [], _base_obs(), [])
    assert p1["action"] == "wait"

    # Valid plan resets consecutive failure counter
    p2 = agent._plan_next_step("check calendar", 2, [], _base_obs(), [])
    assert p2 == valid_plan

    # Subsequent isolated failure -> "wait" again (not immediately needs_help)
    p3 = agent._plan_next_step("check calendar", 3, [], _base_obs(), [])
    assert p3["action"] == "wait"

    # 2nd consecutive failure -> needs_help with explicit failure reason
    p4 = agent._plan_next_step("check calendar", 4, [], _base_obs(), [])
    assert p4["action"] == "needs_help"
    assert p4["plan_failure_reason"] in ("invalid_response", "planner_exception")
    assert "Planner unavailable:" in p4["summary"]


def test_heuristic_plan_messaging_fast_path_and_never_fabricates_done(tmp_path):
    agent = UbuntuAutonomousAgent(
        gui_control=_DummyGUI(),
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    # Messaging fast-path: launch_app -> send_message -> done
    s1 = agent._build_heuristic_plan("open Discord and type hi", 1, [], _base_obs())
    assert s1["action"] == "launch_app"
    assert s1["args"]["app"] == "discord"

    s2 = agent._build_heuristic_plan(
        "open Discord and type hi",
        2,
        [{"action": "launch_app", "status": "success"}],
        _base_obs(),
    )
    assert s2["action"] == "send_message"
    assert s2["args"]["app"] == "discord"
    assert s2["args"]["text"] == "hi"

    s3 = agent._build_heuristic_plan(
        "open Discord and type hi",
        3,
        [
            {"action": "launch_app", "status": "success"},
            {"action": "send_message", "status": "success"},
        ],
        _base_obs(),
    )
    assert s3["action"] == "done"

    # Non-messaging goals must NEVER return "done"
    non_messaging_cases = [
        ("do something arbitrary", []),
        ("open https://example.com", []),
        ("open https://example.com", [{"action": "open_url", "status": "success"}]),
        ("search youtube for python", [{"action": "open_url", "status": "success"}]),
        ("run shell command ls -la", []),
    ]
    for goal, history in non_messaging_cases:
        res = agent._build_heuristic_plan(goal, len(history) + 1, history, _base_obs())
        assert res["action"] == "needs_help"
        assert res["action"] != "done"


def test_run_goal_failing_vlm_stops_with_needs_help_not_done(tmp_path):
    gui = _DummyGUI()
    mm = _RecordingModelManager([
        None,
        RuntimeError("VLM unavailable"),
    ])
    audit_path = str(tmp_path / "audit.jsonl")
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        model_mgr=mm,
        use_llm_planner=True,
        audit_log_path=audit_path,
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    needs_help_seen = threading.Event()
    observed_steps: List[Dict[str, Any]] = []
    result_box: Dict[str, Any] = {}

    def _on_step(jid: str, rec: Dict[str, Any]) -> None:
        observed_steps.append(rec)
        if rec.get("action") == "needs_help":
            needs_help_seen.set()

    def _worker() -> None:
        result_box["out"] = agent.run_goal(
            "job_part2_fail",
            "open https://example.com",
            max_steps=5,
            on_step_callback=_on_step,
        )

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    assert needs_help_seen.wait(timeout=5.0)
    st_paused = agent.get_job_state("job_part2_fail")
    assert st_paused is not None
    assert st_paused["status"] == JobStatus.PAUSED.value
    assert "Planner unavailable" in st_paused["summary"]
    assert gui.released >= 1

    # Cancel so run_goal exits cleanly after entering needs_help pause
    agent.cancel("job_part2_fail")
    t.join(timeout=3.0)
    assert not t.is_alive()

    out = result_box["out"]
    assert out["status"] != JobStatus.COMPLETED.value
    assert out["status"] == JobStatus.CANCELLED.value
    assert [s["action"] for s in observed_steps] == ["wait", "needs_help"]
    assert all(s["action"] != "done" for s in out["steps"])

    # Verify audit log written only to tmp_path and recorded needs_help
    with open(audit_path, "r", encoding="utf-8") as f:
        events = [json.loads(line)["event"] for line in f if line.strip()]
    assert "needs_help" in events
    assert "goal_completed" not in events
