"""
Part 6 Acceptance & Regression Tests for per-stage timing in `tools/ubuntu_autonomous_agent.py`,
Ollama duration propagation via `core/model_manager.py`, and `scripts/summarize_step_timing.py`.

All tests write audit logs strictly to `tmp_path` and never modify `logs/ubuntu_agent_audit.jsonl`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image, ImageDraw

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.model_manager import ModelManager
from core.remote_task_client import JobStatus
from core.spatial import SpatialGroundingEngine
from scripts.summarize_step_timing import main as summarize_main
from scripts.summarize_step_timing import summarize_timing_file
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent

REQUIRED_TIMING_PHASES = (
    "capture",
    "ocr",
    "som",
    "plan",
    "execute",
    "settle",
    "verify",
)


def _make_frame(variant: int = 0) -> Image.Image:
    color = (25 + (variant * 60) % 180, 30, 40)
    img = Image.new("RGB", (640, 360), color=color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([60, 50 + variant * 20, 280, 130 + variant * 20], fill=(220, 170, 80), outline=(255, 255, 255), width=2)
    return img


class _FakeTimingGUI:
    is_remote = True

    def __init__(self, *, capture_delay_sec: float = 0.0):
        self.capture_delay_sec = capture_delay_sec
        self.stage = 1
        self.capture_calls = 0
        self.active_window = "App - Initial"

    def set_active_job_id(self, jid: Optional[str]) -> None:
        self.active_job_id = jid

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return [{"id": "0x1", "title": self.active_window, "wm_class": "app", "active": True}]

    def capture_screenshot(self) -> Image.Image:
        self.capture_calls += 1
        if self.capture_delay_sec > 0:
            time.sleep(self.capture_delay_sec)
        return _make_frame(0 if self.stage == 1 else 1)

    def click(self, x=None, y=None, **_kw) -> Dict[str, Any]:
        self.stage = 2
        self.active_window = "App - Completed"
        return {"status": "success", "x": x, "y": y}

    def release_all_inputs(self) -> Dict[str, Any]:
        return {"status": "success"}


class _StreamingResponse:
    def __init__(self, lines: List[str], status_code: int = 200):
        self._lines = lines
        self.status_code = status_code
        self.closed = False

    def iter_lines(self, decode_unicode: bool = False):
        for line in self._lines:
            yield line if decode_unicode else line.encode("utf-8")

    def json(self) -> Dict[str, Any]:
        raise AssertionError("Streaming response should not fall back to resp.json()")

    def close(self) -> None:
        self.closed = True


class _NonStreamJsonResponse:
    def __init__(self, payload: Dict[str, Any], status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.closed = False

    def json(self) -> Dict[str, Any]:
        return dict(self._payload)

    def close(self) -> None:
        self.closed = True


def _make_model_manager() -> ModelManager:
    tags_resp = MagicMock(status_code=200)
    tags_resp.json.return_value = {"models": [{"name": "qwen3:8b"}, {"name": "qwen2.5vl:7b"}]}
    with patch("core.model_manager.requests.get", return_value=tags_resp):
        return ModelManager(ollama_host="http://mock-ollama:11434")


def _assert_valid_timing_dict(timing: Any) -> None:
    assert isinstance(timing, dict)
    for key in (*REQUIRED_TIMING_PHASES, "total_ms"):
        assert key in timing, f"Missing timing key: {key}"
        val = timing[key]
        assert isinstance(val, (int, float)) and not isinstance(val, bool)
        assert val >= 0.0


def _read_audit_records(audit_path: Path) -> List[Dict[str, Any]]:
    return [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# 1. End-to-end run_goal timing on step_rec and audit.jsonl
# ---------------------------------------------------------------------------


def test_run_goal_records_all_timing_phases_and_zero_capture_on_reused_step(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    gui = _FakeTimingGUI(capture_delay_sec=0.005)
    spatial = SpatialGroundingEngine()

    def fake_ocr(screenshot_img=None):
        if gui.stage == 1:
            return [{"text": "Start", "bbox": (40, 30, 80, 24), "center_x": 80, "center_y": 42, "score": 0.99}]
        return [{"text": "App Completed", "bbox": (40, 30, 140, 24), "center_x": 110, "center_y": 42, "score": 0.99}]

    def sim_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        if ctx["step"] == 1:
            return {"thought": "Click Start", "action": "click", "args": {"x": 120, "y": 80}}
        if ctx["step"] == 2:
            return {"thought": "Wait briefly", "action": "wait", "args": {"seconds": 0.05}}
        return {"thought": "Finish", "action": "done", "summary": "Completed task"}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        planner_fn=sim_planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    with patch.object(spatial, "extract_screen_text_ocr", side_effect=fake_ocr), \
         patch("tools.ubuntu_autonomous_agent.time.sleep"):
        res = agent.run_goal("job_timing_multi", "Click Start and verify App Completed", max_steps=5)

    assert res["status"] == JobStatus.COMPLETED.value
    assert len(res["steps"]) == 3

    for step_rec in res["steps"]:
        _assert_valid_timing_dict(step_rec.get("timing"))

    # Step 1 performed pre-step capture; Steps 2 and 3 reused the post-action observation
    assert res["steps"][0]["timing"]["capture"] > 0.0
    assert res["steps"][1]["timing"]["capture"] == 0.0
    assert res["steps"][2]["timing"]["capture"] == 0.0

    # Step 1 ran OCR + SoM during both initial and post-action observations
    assert res["steps"][0]["timing"]["ocr"] >= 0.0
    assert res["steps"][0]["timing"]["som"] >= 0.0

    audit_records = _read_audit_records(audit_path)
    step_events = [rec for rec in audit_records if rec.get("event") == "step"]
    assert len(step_events) == 3
    for ev in step_events:
        _assert_valid_timing_dict(ev.get("timing"))
    assert step_events[1]["timing"]["capture"] == 0.0
    assert step_events[2]["timing"]["capture"] == 0.0


def test_run_goal_needs_help_records_timing_in_step_and_audit(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    gui = _FakeTimingGUI()
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        planner_fn=lambda ctx: {"thought": "Uncertain UI state", "action": "needs_help", "summary": "Need owner guidance"},
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal(
        "job_timing_help",
        "Inspect screen",
        max_steps=3,
        on_step_callback=lambda jid, rec: agent.cancel(jid) if rec.get("action") == "needs_help" else None,
    )

    assert res["status"] == JobStatus.CANCELLED.value
    assert len(res["steps"]) == 1
    assert res["steps"][0]["action"] == "needs_help"
    _assert_valid_timing_dict(res["steps"][0].get("timing"))

    audit_records = _read_audit_records(audit_path)
    step_events = [rec for rec in audit_records if rec.get("event") == "step"]
    assert len(step_events) == 1
    assert step_events[0]["action"] == "needs_help"
    _assert_valid_timing_dict(step_events[0].get("timing"))


# ---------------------------------------------------------------------------
# 2. Ollama load_duration & total_duration propagation into audit.jsonl
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("streaming_mode", [True, False], ids=["streaming_final_chunk", "json_response"])
def test_ollama_durations_propagate_to_step_and_audit_timing(tmp_path, streaming_mode):
    audit_path = tmp_path / "audit.jsonl"
    mm = _make_model_manager()
    gui = _FakeTimingGUI()
    spatial = SpatialGroundingEngine()

    load_ns = 1_500_000_000   # 1500.0 ms
    total_ns = 2_750_000_000  # 2750.0 ms
    call_count = 0

    def fake_post_stream(url, json=None, stream=False, timeout=None):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            content = '{"thought": "Click target", "action": "click", "args": {"x": 100, "y": 90}}'
        else:
            content = '{"thought": "All set", "action": "done", "summary": "App Completed"}'
        return _StreamingResponse([
            __import__("json").dumps({"message": {"content": content}, "done": False}),
            __import__("json").dumps({
                "message": {"content": ""},
                "done": True,
                "load_duration": load_ns,
                "total_duration": total_ns,
            }),
        ])

    def fake_post_json(url, json=None, timeout=None):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            content = '{"thought": "Click target", "action": "click", "args": {"x": 100, "y": 90}}'
        else:
            content = '{"thought": "All set", "action": "done", "summary": "App Completed"}'
        return _NonStreamJsonResponse({
            "message": {"content": content},
            "done": True,
            "load_duration": load_ns,
            "total_duration": total_ns,
        })

    post_impl = fake_post_stream if streaming_mode else fake_post_json

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        model_mgr=mm,
        use_llm_planner=True,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    with patch("core.model_manager.requests.post", side_effect=post_impl), \
         patch.object(spatial, "extract_screen_text_ocr", return_value=[{"text": "App Completed"}]), \
         patch("tools.ubuntu_autonomous_agent.time.sleep"):
        res = agent.run_goal("job_ollama_dur", "Click target and verify App Completed", max_steps=4)

    assert res["status"] == JobStatus.COMPLETED.value
    assert len(res["steps"]) == 2
    for step_rec in res["steps"]:
        timing = step_rec["timing"]
        _assert_valid_timing_dict(timing)
        assert timing["load_duration_ms"] == 1500.0
        assert timing["total_duration_ms"] == 2750.0

    audit_records = _read_audit_records(audit_path)
    step_events = [rec for rec in audit_records if rec.get("event") == "step"]
    assert len(step_events) == 2
    for ev in step_events:
        _assert_valid_timing_dict(ev["timing"])
        assert ev["timing"]["load_duration_ms"] == 1500.0
        assert ev["timing"]["total_duration_ms"] == 2750.0


# ---------------------------------------------------------------------------
# 3. scripts/summarize_step_timing.py on copy of real trace, legacy/empty, and synthetic
# ---------------------------------------------------------------------------


def test_summarize_step_timing_on_temp_copy_of_real_audit_log(tmp_path, capsys):
    real_audit = Path(PROJECT_ROOT) / "logs" / "ubuntu_agent_audit.jsonl"
    assert real_audit.is_file(), f"Expected existing trace at {real_audit}"
    orig_bytes = real_audit.read_bytes()

    # Copy existing trace to temp path — never mutate the real log
    copy_path = tmp_path / "ubuntu_agent_audit_copy.jsonl"
    shutil.copy2(real_audit, copy_path)

    rc = summarize_main([str(copy_path)])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out.strip() != ""
    assert real_audit.read_bytes() == orig_bytes

    # Also test a second temp copy with agent-generated timed records appended
    agent_audit = tmp_path / "agent_timed.jsonl"
    gui = _FakeTimingGUI()
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        planner_fn=lambda ctx: (
            {"thought": "Click", "action": "click", "args": {"x": 50, "y": 50}}
            if ctx["step"] == 1
            else {"thought": "Done", "action": "done", "summary": "Completed"}
        ),
        use_llm_planner=False,
        audit_log_path=str(agent_audit),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    with patch("tools.ubuntu_autonomous_agent.time.sleep"):
        agent.run_goal("job_copy_append", "Open app", max_steps=3)

    combined_copy = tmp_path / "ubuntu_agent_audit_with_timed.jsonl"
    shutil.copy2(real_audit, combined_copy)
    with open(combined_copy, "a", encoding="utf-8") as fh:
        fh.write(agent_audit.read_text(encoding="utf-8"))

    rc_combined = summarize_main([str(combined_copy)])
    out_combined = capsys.readouterr().out
    assert rc_combined == 0
    assert "Avg (ms)" in out_combined
    assert "P95 (ms)" in out_combined
    for phase in REQUIRED_TIMING_PHASES:
        assert phase in out_combined
    assert real_audit.read_bytes() == orig_bytes


def test_summarize_step_timing_handles_legacy_and_empty_traces_without_error(tmp_path):
    script_path = Path(PROJECT_ROOT) / "scripts" / "summarize_step_timing.py"

    # Empty trace
    empty_trace = tmp_path / "empty.jsonl"
    empty_trace.write_text("", encoding="utf-8")

    proc_empty = subprocess.run(
        [sys.executable, str(script_path), str(empty_trace)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_empty.returncode == 0
    assert "No timed step records found" in proc_empty.stdout

    # Legacy trace with 0 timed records + malformed line
    legacy_trace = tmp_path / "legacy.jsonl"
    legacy_trace.write_text(
        "\n".join([
            json.dumps({"event": "goal_started", "job_id": "j1", "goal": "test"}),
            json.dumps({"event": "step", "job_id": "j1", "step": 1, "action": "click", "status": "success"}),
            "{not valid json",
        ]) + "\n",
        encoding="utf-8",
    )

    proc_legacy = subprocess.run(
        [sys.executable, str(script_path), str(legacy_trace)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_legacy.returncode == 0
    assert "No timed step records found" in proc_legacy.stdout


def test_summarize_step_timing_cli_computes_exact_count_avg_and_p95(tmp_path):
    script_path = Path(PROJECT_ROOT) / "scripts" / "summarize_step_timing.py"
    trace_path = tmp_path / "synthetic_timed.jsonl"

    # 5 synthetic step records with exact, easily verified values:
    # capture = [0, 10, 20, 30, 40] -> count=5, avg=20.00, p95 (rank=0.95*4=3.8) = 30 + 0.8*10 = 38.00
    # plan    = [100, 200, 300, 400, 500] -> count=5, avg=300.00, p95 = 400 + 0.8*100 = 480.00
    records = []
    for i in range(5):
        records.append({
            "event": "step",
            "job_id": "job_syn",
            "step": i + 1,
            "action": "click",
            "timing": {
                "capture": float(i * 10),
                "ocr": 5.0,
                "som": 2.0,
                "plan": float((i + 1) * 100),
                "execute": 15.0,
                "settle": 25.0,
                "verify": 3.0,
                "total_ms": float(i * 10 + (i + 1) * 100 + 50),
                "load_duration_ms": 1000.0 if i == 0 else 0.0,
                "total_duration_ms": float((i + 1) * 200),
            },
        })
    # Include a non-timed event to ensure it is safely skipped
    records.insert(0, {"event": "goal_started", "job_id": "job_syn", "goal": "synthetic"})
    trace_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    summary = summarize_timing_file(trace_path)
    assert summary["timed_records"] == 5
    assert summary["phases"]["capture"]["count"] == 5
    assert summary["phases"]["capture"]["avg"] == 20.0
    assert summary["phases"]["capture"]["p95"] == 38.0
    assert summary["phases"]["plan"]["avg"] == 300.0
    assert summary["phases"]["plan"]["p95"] == 480.0
    assert summary["phases"]["load_duration_ms"]["avg"] == 200.0
    assert summary["phases"]["load_duration_ms"]["p95"] == 800.0

    proc = subprocess.run(
        [sys.executable, str(script_path), str(trace_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    stdout = proc.stdout
    assert "timed_records=5" in stdout
    assert "capture" in stdout and "20.00" in stdout and "38.00" in stdout
    assert "plan" in stdout and "300.00" in stdout and "480.00" in stdout
    assert "load_duration_ms" in stdout and "800.00" in stdout
    assert "total_duration_ms" in stdout
