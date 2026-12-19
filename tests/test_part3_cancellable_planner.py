"""
Part 3 Acceptance & Regression Tests for `core/model_manager.py` and `tools/ubuntu_autonomous_agent.py`.

Covers:
  1. Streaming (`stream=True`, `timeout=(5.0, float(timeout))`) & mid-stream cancellation
     in `ModelManager.plan_ubuntu_vision_step`, plus `load_duration_ms` / `total_duration_ms`
     extraction from the final `done: true` chunk.
  2. `qwen3` fallback (`"think": False`, `options.num_predict == 512`) vs VL model
     (no `"think"`, `options.num_predict == 260`) payload options.
  3. Prompt trimming:
     - `ocr_text` omitted when `catalog_text` has actual UI elements.
     - `ocr_text` retained when `catalog_text` is empty or `"(no UI elements detected)"`.
     - `matched_skills` capped at 2 skills with at most 4 steps each.
     - System prompt explicitly requests `"thought"` of 12 words or fewer.
  4. End-to-end `UbuntuAutonomousAgent.cancel(job_id)` passing `cancel_event` to
     `plan_ubuntu_vision_step` and stopping a running job (during streaming planner,
     `wait` action, or `step_delay_sec`) in `< 1.0s` with `JobStatus.CANCELLED.value`.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.model_manager import ModelManager
from core.remote_task_client import JobStatus
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


def _make_manager(models: List[str] | None = None) -> ModelManager:
    tags_resp = MagicMock(status_code=200)
    tags_resp.json.return_value = {
        "models": [{"name": m} for m in (models or ["qwen3:8b", "qwen2.5vl:7b"])]
    }
    with patch("core.model_manager.requests.get", return_value=tags_resp):
        return ModelManager(ollama_host="http://mock-ollama:11434")


class _StreamingResponse:
    def __init__(self, lines: List[str], status_code: int = 200):
        self._lines = lines
        self.status_code = status_code
        self.closed = False
        self.close_calls = 0
        self.lines_yielded = 0

    def iter_lines(self, decode_unicode: bool = False):
        for line in self._lines:
            self.lines_yielded += 1
            yield line if decode_unicode else line.encode("utf-8")

    def json(self) -> Dict[str, Any]:
        raise AssertionError("Streaming response should not fall back to resp.json()")

    def close(self) -> None:
        self.closed = True
        self.close_calls += 1


class _DummyGUI:
    is_remote = True

    def __init__(self):
        self.active_job_id = None
        self.released = 0

    def set_active_job_id(self, jid):
        self.active_job_id = jid

    def get_active_window_title(self):
        return "Ubuntu Desktop"

    def list_windows(self):
        return [{"id": "0x1", "title": "Ubuntu Desktop", "wm_class": "xfdesktop", "active": True}]

    def capture_screenshot(self):
        return Image.new("RGB", (320, 180), color=(20, 20, 20))

    def release_all_inputs(self):
        self.released += 1
        return {"status": "success"}


# ---------------------------------------------------------------------------
# 1. Streaming & mid-stream cancellation in plan_ubuntu_vision_step
# ---------------------------------------------------------------------------


def test_plan_ubuntu_vision_step_streaming_and_durations():
    mm = _make_manager(["qwen3:8b", "qwen2.5vl:7b"])
    ndjson_lines = [
        json.dumps({"message": {"content": '{"thought": "Click'}, "done": False}),
        "",
        json.dumps({"message": {"content": ' Search button", "action": "click_mark", '}, "done": False}),
        json.dumps({"message": {"content": '"args": {"mark_id": 4}}'}, "done": False}),
        json.dumps({
            "message": {"content": ""},
            "done": True,
            "load_duration": 1_234_567_890,
            "total_duration": 2_500_000_000,
        }),
    ]
    fake_resp = _StreamingResponse(ndjson_lines)
    captured_calls: List[Dict[str, Any]] = []

    def fake_post(url, json=None, stream=False, timeout=None):
        captured_calls.append({"url": url, "json": json, "stream": stream, "timeout": timeout})
        return fake_resp

    with patch("core.model_manager.requests.post", side_effect=fake_post):
        plan = mm.plan_ubuntu_vision_step(
            "Click Search",
            som_image_b64="FAKE_B64",
            catalog_text="[4] Search (button) @ (100, 80)",
            timeout=25.0,
        )

    assert len(captured_calls) == 1
    call = captured_calls[0]
    assert call["stream"] is True
    assert call["timeout"] == (5.0, 25.0)
    assert call["json"]["stream"] is True
    assert fake_resp.closed is True

    assert plan is not None
    assert plan["thought"] == "Click Search button"
    assert plan["action"] == "click_mark"
    assert plan["args"] == {"mark_id": 4}
    assert plan["model_used"] == "qwen2.5vl:7b"
    assert plan["load_duration_ms"] == 1234.57
    assert plan["total_duration_ms"] == 2500.0


def test_plan_ubuntu_vision_step_preset_cancel_skips_http():
    mm = _make_manager(["qwen3:8b", "qwen2.5vl:7b"])
    cancel_ev = threading.Event()
    cancel_ev.set()

    with patch(
        "core.model_manager.requests.post",
        side_effect=AssertionError("requests.post must not be called when cancel_event is pre-set"),
    ):
        res = mm.plan_ubuntu_vision_step(
            "Click Search",
            som_image_b64="FAKE_B64",
            catalog_text="[1] Search (button) @ (10, 10)",
            cancel_event=cancel_ev,
        )

    assert res is None


def test_plan_ubuntu_vision_step_mid_stream_cancellation_closes_response():
    mm = _make_manager(["qwen3:8b", "qwen2.5vl:7b"])
    cancel_ev = threading.Event()
    chunks_read: List[int] = []

    class _MidCancelResponse:
        status_code = 200

        def __init__(self):
            self.closed = False

        def iter_lines(self, decode_unicode: bool = False):
            chunks_read.append(1)
            yield json.dumps({"message": {"content": '{"thought": "Start'}, "done": False})
            # Set cancellation before yielding next chunk
            cancel_ev.set()
            chunks_read.append(2)
            yield json.dumps({"message": {"content": ' mid", "action": "wait", "args": {"seconds": 1}}'}, "done": False})
            chunks_read.append(3)
            yield json.dumps({"message": {"content": ""}, "done": True})

        def json(self):
            raise AssertionError("Should not call json() during mid-stream cancellation")

        def close(self):
            self.closed = True

    fake_resp = _MidCancelResponse()

    def fake_post(url, json=None, stream=False, timeout=None):
        return fake_resp

    with patch("core.model_manager.requests.post", side_effect=fake_post):
        res = mm.plan_ubuntu_vision_step(
            "Click Search",
            som_image_b64="FAKE_B64",
            catalog_text="[1] Search (button) @ (10, 10)",
            cancel_event=cancel_ev,
        )

    assert res is None
    assert fake_resp.closed is True
    assert chunks_read == [1, 2]


# ---------------------------------------------------------------------------
# 2. qwen3 fallback vs VL model payload options
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "available_models,expected_model,expect_think_false,expected_num_predict",
    [
        (["qwen3:8b"], "qwen3:8b", True, 512),
        (["qwen3:8b", "qwen2.5vl:7b"], "qwen2.5vl:7b", False, 260),
    ],
)
def test_qwen3_fallback_vs_vl_payload_options(
    available_models, expected_model, expect_think_false, expected_num_predict
):
    mm = _make_manager(available_models)
    payloads: List[Dict[str, Any]] = []

    def fake_post(url, json=None, stream=False, timeout=None):
        payloads.append(json)
        return _StreamingResponse([
            '{"message": {"content": "{\\"thought\\": \\"Wait\\", \\"action\\": \\"wait\\", \\"args\\": {\\"seconds\\": 1}}"}, "done": true}'
        ])

    with patch("core.model_manager.requests.post", side_effect=fake_post):
        res = mm.plan_ubuntu_vision_step(
            "Check screen",
            som_image_b64="FAKE_B64",
            catalog_text="[1] OK (button) @ (50, 50)",
        )

    assert res is not None
    assert res["model_used"] == expected_model
    assert len(payloads) == 1
    p = payloads[0]
    assert p["model"] == expected_model
    assert "num_predict" not in p
    assert p["options"]["num_predict"] == expected_num_predict
    if expect_think_false:
        assert p.get("think") is False
    else:
        assert "think" not in p


# ---------------------------------------------------------------------------
# 3. Prompt trimming (ocr_text, matched_skills, 12-word thought instruction)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "catalog_text,expect_ocr_retained",
    [
        ("[1] Search (search_box) @ (200, 80)", False),
        ("", True),
        ("   ", True),
        ("(no UI elements detected)", True),
    ],
)
def test_prompt_trimming_ocr_text_matched_skills_and_thought_limit(catalog_text, expect_ocr_retained):
    mm = _make_manager(["qwen3:8b", "qwen2.5vl:7b"])
    payloads: List[Dict[str, Any]] = []

    def fake_post(url, json=None, stream=False, timeout=None):
        payloads.append(json)
        return _StreamingResponse([
            '{"message": {"content": "{\\"thought\\": \\"Done\\", \\"action\\": \\"done\\", \\"summary\\": \\"ok\\"}"}, "done": true}'
        ])

    skills = [
        {
            "title": f"Skill {i}",
            "slug": f"skill_{i}",
            "steps": [{"step": s, "action": "click"} for s in range(1, 8)],
        }
        for i in range(1, 5)
    ]

    with patch("core.model_manager.requests.post", side_effect=fake_post):
        res = mm.plan_ubuntu_vision_step(
            "Run test goal",
            som_image_b64="FAKE_B64",
            catalog_text=catalog_text,
            ocr_text=["Line A", "Line B"],
            matched_skills=skills,
        )

    assert res is not None
    assert len(payloads) == 1
    sys_msg = payloads[0]["messages"][0]["content"]
    user_ctx = json.loads(payloads[0]["messages"][1]["content"])

    # System prompt explicitly requests "thought" of 12 words or fewer
    assert "thought" in sys_msg.lower()
    assert "12 words or fewer" in sys_msg.lower()

    # ocr_text dropped iff catalog_text has real UI elements
    if expect_ocr_retained:
        assert user_ctx.get("ocr_text") == ["Line A", "Line B"]
    else:
        assert "ocr_text" not in user_ctx

    # matched_skills capped at 2 skills with at most 4 steps each
    assert len(user_ctx["matched_skills"]) == 2
    assert [sk["slug"] for sk in user_ctx["matched_skills"]] == ["skill_1", "skill_2"]
    for sk in user_ctx["matched_skills"]:
        assert len(sk["steps"]) == 4


# ---------------------------------------------------------------------------
# 4. End-to-end UbuntuAutonomousAgent.cancel(job_id) stops within < 1.0s
# ---------------------------------------------------------------------------


def test_agent_cancel_interrupts_streaming_planner_within_one_second(tmp_path):
    mm = _make_manager(["qwen3:8b", "qwen2.5vl:7b"])
    gui = _DummyGUI()

    stream_started = threading.Event()

    class _SlowStreamingResp:
        status_code = 200

        def __init__(self):
            self.closed = False
            self.chunks_yielded = 0

        def iter_lines(self, decode_unicode: bool = False):
            self.chunks_yielded += 1
            yield json.dumps({"message": {"content": '{"thought": "Slow'}, "done": False})
            stream_started.set()
            # Simulate a multi-second token stream yielding chunks every 50ms
            for _ in range(100):
                if self.closed:
                    break
                time.sleep(0.05)
                self.chunks_yielded += 1
                yield json.dumps({"message": {"content": "."}, "done": False})
            yield json.dumps({"message": {"content": '", "action": "wait", "args": {"seconds": 1}}'}, "done": False})
            yield json.dumps({"message": {"content": ""}, "done": True})

        def json(self):
            return {}

        def close(self):
            self.closed = True

    fake_resp = _SlowStreamingResp()

    def fake_post(url, json=None, stream=False, timeout=None):
        return fake_resp

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        model_mgr=mm,
        use_llm_planner=True,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    out_box: Dict[str, Any] = {}

    with patch("core.model_manager.requests.post", side_effect=fake_post), \
         patch.object(mm, "plan_ubuntu_vision_step", wraps=mm.plan_ubuntu_vision_step) as plan_spy:
        t = threading.Thread(
            target=lambda: out_box.setdefault("res", agent.run_goal("job_cancel_stream", "Open settings", max_steps=5)),
            daemon=True,
        )
        t.start()

        assert stream_started.wait(timeout=2.0), "Streaming planner did not start in time"
        t0 = time.monotonic()
        cancel_res = agent.cancel("job_cancel_stream")
        t.join(timeout=1.0)
        elapsed = time.monotonic() - t0

    assert not t.is_alive(), "Agent thread did not stop after cancel()"
    assert elapsed < 1.0
    assert cancel_res["status"] == JobStatus.CANCELLED.value
    assert out_box["res"]["status"] == JobStatus.CANCELLED.value
    assert fake_resp.closed is True
    assert fake_resp.chunks_yielded < 20
    assert plan_spy.call_count == 1
    passed_cancel_ev = plan_spy.call_args.kwargs.get("cancel_event")
    assert isinstance(passed_cancel_ev, threading.Event)
    assert passed_cancel_ev.is_set()


def test_agent_cancel_interrupts_wait_action_and_step_delay_within_one_second(tmp_path):
    gui = _DummyGUI()

    # Case A: Interrupt during a long `wait` action (5.0s)
    waiting_started = threading.Event()

    def wait_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        waiting_started.set()
        return {"thought": "Wait 5 seconds", "action": "wait", "args": {"seconds": 5.0}}

    agent_wait = UbuntuAutonomousAgent(
        gui_control=gui,
        planner_fn=wait_planner,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    out_wait: Dict[str, Any] = {}
    t1 = threading.Thread(
        target=lambda: out_wait.setdefault("res", agent_wait.run_goal("job_cancel_wait", "Wait goal", max_steps=3)),
        daemon=True,
    )
    t1.start()

    assert waiting_started.wait(timeout=2.0)
    # Give the loop a tiny moment to enter cancel_event.wait(timeout=5.0)
    time.sleep(0.03)
    t0 = time.monotonic()
    agent_wait.cancel("job_cancel_wait")
    t1.join(timeout=1.0)
    elapsed_wait = time.monotonic() - t0

    assert not t1.is_alive()
    assert elapsed_wait < 1.0
    assert out_wait["res"]["status"] == JobStatus.CANCELLED.value

    # Case B: Interrupt during a long `step_delay_sec` (5.0s)
    step_completed = threading.Event()
    agent_delay = UbuntuAutonomousAgent(
        gui_control=gui,
        planner_fn=lambda ctx: {"thought": "Small wait", "action": "wait", "args": {"seconds": 0.05}},
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=5.0,
        wait_poll_sec=0.01,
    )

    out_delay: Dict[str, Any] = {}
    t2 = threading.Thread(
        target=lambda: out_delay.setdefault(
            "res",
            agent_delay.run_goal(
                "job_cancel_delay",
                "Delay goal",
                max_steps=3,
                on_step_callback=lambda jid, rec: step_completed.set(),
            ),
        ),
        daemon=True,
    )
    t2.start()

    assert step_completed.wait(timeout=2.0)
    time.sleep(0.03)
    t0 = time.monotonic()
    agent_delay.cancel("job_cancel_delay")
    t2.join(timeout=1.0)
    elapsed_delay = time.monotonic() - t0

    assert not t2.is_alive()
    assert elapsed_delay < 1.0
    assert out_delay["res"]["status"] == JobStatus.CANCELLED.value
