"""
Part 4 Acceptance & Regression Tests for `core/spatial.py`, `tools/ubuntu_autonomous_agent.py`,
and `core/model_manager.py`.

Covers:
  1. Single OCR pass on downscaled (<= 1280x720) image + native coordinate scale-back (2.0x for 2560x1440)
     in both `annotate_remote_screen` and `capture_and_annotate`.
  2. Passing `ocr_items` into `detect_ui_elements` and `capture_and_annotate` skips recomputing OCR
     (`extract_screen_text_ocr` called 0 times).
  3. In-memory PIL Image return from `capture_and_annotate(mode="som", save_path=None)` with zero disk writes
     to `assets/screen_som.png`, explicit `save_path` disk write returning `(save_path, mark_dict)`,
     in-memory JPEG encoding in `annotate_remote_screen`, and PIL Image support in `locate_ui_mark`.
  4. `_capture_settled(timeout=1.5, interval=0.25)` immediate `None` return without sleeping, polling until
     `compute_screen_diff(prev, curr)["change_ratio"] < 0.002`, and early abort via `cancel_event`.
  5. Single post-action observation reuse in `run_goal` across a 2-step + `done` run (no duplicate
     `capture_screenshot`, `annotate_remote_screen`, or OCR at the start of step 2).
  6. Direct dHash computation in `_observe()` without calling `compute_screen_diff(screenshot, screenshot)`,
     while populating `obs["screen_dhash"]`.
  7. Removal of the `"League of Legends"` mock-frame fallback: `grab_fast_frame()` returns `None` and
     `capture_and_annotate()` returns `(None, {})` when capture fails.
"""

from __future__ import annotations

import base64
import io
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image, ImageDraw

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.model_manager import ModelManager
from core.remote_task_client import JobStatus
from core.spatial import SpatialGroundingEngine, compute_screen_diff
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


def _make_2560x1440_frame() -> Image.Image:
    img = Image.new("RGB", (2560, 1440), color=(24, 22, 20))
    draw = ImageDraw.Draw(img)
    draw.rectangle([400, 240, 1200, 340], fill=(45, 40, 36), outline=(225, 163, 71), width=4)
    draw.rectangle([400, 500, 1000, 760], fill=(38, 34, 30), outline=(200, 180, 150), width=4)
    return img


def _make_settled_frames() -> Tuple[Image.Image, Image.Image]:
    frame_a = Image.new("RGB", (640, 360), color=(24, 22, 20))
    draw_a = ImageDraw.Draw(frame_a)
    draw_a.rectangle([80, 60, 320, 120], fill=(52, 48, 44), outline=(225, 163, 71), width=2)

    frame_b = Image.new("RGB", (640, 360), color=(24, 22, 20))
    draw_b = ImageDraw.Draw(frame_b)
    draw_b.rectangle([80, 60, 320, 120], fill=(240, 235, 225), outline=(225, 163, 71), width=2)
    draw_b.rectangle([100, 180, 500, 300], fill=(180, 95, 45), outline=(241, 237, 232), width=3)
    return frame_a, frame_b


# ---------------------------------------------------------------------------
# 1. Single OCR pass on downscaled (<= 1280x720) image + 2.0x scale-back
# ---------------------------------------------------------------------------


def test_single_ocr_on_downscaled_image_and_native_scale_back():
    engine = SpatialGroundingEngine()
    img_2k = _make_2560x1440_frame()
    ocr_call_sizes: List[Tuple[int, int]] = []

    def fake_ocr(screenshot_img=None):
        assert screenshot_img is not None
        ocr_call_sizes.append(screenshot_img.size)
        return [
            {
                "text": "Submit Order",
                "bbox": (200, 120, 180, 40),
                "center_x": 290,
                "center_y": 140,
                "score": 0.99,
            }
        ]

    # A. annotate_remote_screen
    with patch.object(engine, "extract_screen_text_ocr", side_effect=fake_ocr):
        res = engine.annotate_remote_screen(img_2k)

    assert len(ocr_call_sizes) == 1
    assert ocr_call_sizes[0][0] <= 1280 and ocr_call_sizes[0][1] <= 720
    assert ocr_call_sizes[0] == (1280, 720)

    assert len(res["ocr_items"]) == 1
    ocr_item = res["ocr_items"][0]
    assert ocr_item["bbox"] == (400, 240, 360, 80)
    assert ocr_item["center_x"] == 580
    assert ocr_item["center_y"] == 280

    matched_marks = [m for m in res["mark_dict"].values() if "Submit Order" in (m.get("name") or "")]
    assert matched_marks, f"Expected 'Submit Order' mark in {res['mark_dict']}"
    m = matched_marks[0]
    # Center should be scaled 2.0x into 2560x1440 native space (within fused contour or OCR box)
    assert 400 <= m["center_x"] <= 1200
    assert 240 <= m["center_y"] <= 340
    if m["source"] == "ocr":
        assert m["bbox"] == (400, 240, 360, 80)
        assert (m["center_x"], m["center_y"]) == (580, 280)

    # B. capture_and_annotate (without pre-supplied ocr_items)
    ocr_call_sizes.clear()
    with patch.object(engine, "extract_screen_text_ocr", side_effect=fake_ocr):
        som_img, mark_dict = engine.capture_and_annotate(
            mode="som",
            screenshot_img=img_2k,
            is_remote=True,
        )

    assert isinstance(som_img, Image.Image)
    assert som_img.size == (1280, 720)
    assert len(ocr_call_sizes) == 1
    assert ocr_call_sizes[0] == (1280, 720)
    matched_marks_ca = [mk for mk in mark_dict.values() if "Submit Order" in (mk.get("name") or "")]
    assert matched_marks_ca
    assert 400 <= matched_marks_ca[0]["center_x"] <= 1200
    assert 240 <= matched_marks_ca[0]["center_y"] <= 340


# ---------------------------------------------------------------------------
# 2. Passing ocr_items skips recomputing OCR
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "supplied_ocr",
    [
        [
            {
                "text": "Search Box",
                "bbox": (100, 80, 220, 34),
                "center_x": 210,
                "center_y": 97,
                "score": 0.98,
            }
        ],
        [],
    ],
)
def test_passing_ocr_items_skips_extract_screen_text_ocr(supplied_ocr):
    engine = SpatialGroundingEngine()
    frame, _ = _make_settled_frames()

    with patch.object(
        engine,
        "extract_screen_text_ocr",
        side_effect=AssertionError("extract_screen_text_ocr must not be called when ocr_items is passed"),
    ):
        elems = engine.detect_ui_elements(
            screenshot_img=frame,
            is_remote=True,
            ocr_items=supplied_ocr,
        )
        som_img, mark_dict = engine.capture_and_annotate(
            mode="som",
            screenshot_img=frame,
            is_remote=True,
            ocr_items=supplied_ocr,
        )

    assert isinstance(som_img, Image.Image)
    if supplied_ocr:
        assert any("Search Box" in (e.get("name") or "") for e in elems)
        assert any("Search Box" in (mk.get("name") or "") for mk in mark_dict.values())


# ---------------------------------------------------------------------------
# 3. In-memory PIL Image return, conditional save_path, memory JPEG encode
# ---------------------------------------------------------------------------


def test_capture_and_annotate_in_memory_vs_save_path_and_jpeg_memory(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRA_ASSETS_DIR", str(tmp_path / "assets"))
    engine = SpatialGroundingEngine()
    frame, _ = _make_settled_frames()
    saved_targets: List[Any] = []
    orig_img_save = Image.Image.save

    def spy_save(self_img, fp, *args, **kwargs):
        saved_targets.append(fp)
        return orig_img_save(self_img, fp, *args, **kwargs)

    with patch.object(engine, "extract_screen_text_ocr", return_value=[]), \
         patch.object(Image.Image, "save", spy_save):
        # save_path=None -> PIL Image in memory, zero disk writes
        som_img, marks = engine.capture_and_annotate(
            mode="som",
            screenshot_img=frame,
            is_remote=True,
            save_path=None,
        )
        assert isinstance(som_img, Image.Image)
        assert isinstance(marks, dict)
        assert saved_targets == []
        assert not (tmp_path / "assets" / "screen_som.png").exists()

        # annotate_remote_screen -> encodes JPEG purely into BytesIO without disk writes
        ann = engine.annotate_remote_screen(frame)
        assert ann["som_path"] is None
        assert isinstance(ann["image"], Image.Image)
        assert ann["image_b64"]
        assert all(isinstance(fp, io.BytesIO) for fp in saved_targets)
        decoded = Image.open(io.BytesIO(base64.b64decode(ann["image_b64"])))
        assert decoded.format == "JPEG"
        assert "ocr_ms" in ann and "som_ms" in ann

        # save_path explicitly provided -> writes PNG to that path and returns (save_path, mark_dict)
        saved_targets.clear()
        explicit_path = str(tmp_path / "som.png")
        out_path, out_marks = engine.capture_and_annotate(
            mode="som",
            screenshot_img=frame,
            is_remote=True,
            save_path=explicit_path,
        )
        assert out_path == explicit_path
        assert os.path.isfile(explicit_path)
        assert isinstance(out_marks, dict)
        assert saved_targets == [explicit_path]

    # ModelManager.locate_ui_mark accepts in-memory PIL Image for som_image_path
    tags_resp = MagicMock(status_code=200)
    tags_resp.json.return_value = {"models": [{"name": "qwen2.5vl:7b"}]}
    with patch("core.model_manager.requests.get", return_value=tags_resp):
        mm = ModelManager(ollama_host="http://mock-ollama:11434")

    vlm_resp = MagicMock(status_code=200)
    vlm_resp.json.return_value = {"message": {"content": '{"mark_id": 1, "reason": "matched"}'}}
    with patch("core.model_manager.requests.post", return_value=vlm_resp) as post_mock:
        loc = mm.locate_ui_mark(
            "Unlabeled target widget",
            {1: {"mark_id": 1, "name": "", "center_x": 100, "center_y": 100}},
            som_image_path=som_img,
        )
    assert loc["status"] == "located"
    assert loc["mark_id"] == 1
    assert loc["method"] == "vlm_grounding"
    assert post_mock.call_count == 1


# ---------------------------------------------------------------------------
# 4. _capture_settled(timeout=1.5, interval=0.25)
# ---------------------------------------------------------------------------


def test_capture_settled_none_polling_and_cancel(tmp_path):
    # A. Initial capture returns None -> immediately returns None without sleeping
    gui_none = MagicMock()
    gui_none.capture_screenshot.return_value = None
    agent_none = UbuntuAutonomousAgent(
        gui_control=gui_none,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
    )
    with patch("tools.ubuntu_autonomous_agent.time.sleep", side_effect=AssertionError("must not sleep when initial capture is None")):
        t0 = time.monotonic()
        res_none = agent_none._capture_settled(timeout=1.5, interval=0.25)
        elapsed = time.monotonic() - t0
    assert res_none is None
    assert gui_none.capture_screenshot.call_count == 1
    assert elapsed < 0.1

    # B. Polls until compute_screen_diff(prev, curr)["change_ratio"] < 0.002
    frame_a, frame_b = _make_settled_frames()
    frame_b_settled = frame_b.copy()
    seq = [frame_a, frame_b, frame_b_settled]
    gui_poll = MagicMock()
    gui_poll.capture_screenshot.side_effect = seq
    agent_poll = UbuntuAutonomousAgent(
        gui_control=gui_poll,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
    )
    sleep_calls: List[float] = []
    with patch("tools.ubuntu_autonomous_agent.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
        settled = agent_poll._capture_settled(timeout=1.5, interval=0.25)

    assert settled is frame_b_settled
    assert gui_poll.capture_screenshot.call_count == 3
    assert len(sleep_calls) == 2

    # C. Respects cancel_event to abort early
    gui_changing = MagicMock()
    gui_changing.capture_screenshot.side_effect = [frame_a, frame_b, frame_a, frame_b]
    agent_cancel = UbuntuAutonomousAgent(
        gui_control=gui_changing,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
    )
    cancel_ev = threading.Event()
    timer = threading.Timer(0.05, cancel_ev.set)
    timer.start()
    try:
        t0 = time.monotonic()
        aborted_img = agent_cancel._capture_settled(timeout=5.0, interval=1.0, cancel_event=cancel_ev)
        elapsed_cancel = time.monotonic() - t0
    finally:
        timer.cancel()

    assert aborted_img is frame_a
    assert elapsed_cancel < 0.5
    assert gui_changing.capture_screenshot.call_count == 1


# ---------------------------------------------------------------------------
# 5. Single post-action observation reuse in run_goal (2-step + done)
# ---------------------------------------------------------------------------


def test_run_goal_reuses_post_action_observation_without_second_capture_or_ocr(tmp_path):
    frame_1, frame_2 = _make_settled_frames()
    frame_2_settled = frame_2.copy()

    class _StepSimGUI:
        is_remote = True

        def __init__(self):
            self.stage = 1
            self.capture_calls = 0
            self.win_title = "App - Step 1"

        def set_active_job_id(self, jid):
            pass

        def get_active_window_title(self):
            return self.win_title

        def list_windows(self):
            return [{"id": "0x1", "title": self.win_title, "wm_class": "app", "active": True}]

        def capture_screenshot(self):
            self.capture_calls += 1
            if self.stage == 1:
                return frame_1
            # First post-action capture vs settled poll
            return frame_2 if self.capture_calls == 2 else frame_2_settled

        def click(self, x=None, y=None, **_kw):
            self.stage = 2
            self.win_title = "App - Step 2 Ready"
            return {"status": "success", "x": x, "y": y}

    gui = _StepSimGUI()
    spatial = SpatialGroundingEngine()

    def fake_ocr(screenshot_img=None):
        if gui.stage == 1:
            return [{"text": "Initial Button", "bbox": (45, 35, 110, 22), "center_x": 100, "center_y": 46, "score": 0.99}]
        return [{"text": "Step 2 Done Screen", "bbox": (55, 95, 180, 26), "center_x": 145, "center_y": 108, "score": 0.99}]

    seen_contexts: List[Dict[str, Any]] = []

    def sim_planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        seen_contexts.append(ctx)
        if ctx["step"] == 1:
            return {"thought": "Click target", "action": "click", "args": {"x": 200, "y": 90}}
        return {"thought": "Finish task", "action": "done", "summary": "Completed step 2"}

    with patch.object(spatial, "extract_screen_text_ocr", side_effect=fake_ocr) as ocr_spy, \
         patch.object(spatial, "annotate_remote_screen", wraps=spatial.annotate_remote_screen) as ann_spy:
        agent = UbuntuAutonomousAgent(
            gui_control=gui,
            spatial=spatial,
            planner_fn=sim_planner,
            use_llm_planner=False,
            audit_log_path=str(tmp_path / "audit.jsonl"),
            step_delay_sec=0.0,
        )
        with patch("tools.ubuntu_autonomous_agent.time.sleep"):
            res = agent.run_goal("job_reuse_1", "Click target and verify Step 2 Done Screen", max_steps=4)

    assert res["status"] == JobStatus.COMPLETED.value
    assert len(seen_contexts) == 2
    # Step 2 planner received the reused post-action observation from step 1
    assert seen_contexts[1]["active_window"] == "App - Step 2 Ready"
    assert any("Step 2 Done Screen" in t for t in seen_contexts[1]["ocr_text"])

    # Exact call counts:
    # - capture_screenshot: 1 initial (step 1) + 2 post-action settle = 3 (0 at start of step 2)
    # - annotate_remote_screen: 1 initial (step 1) + 1 post-action = 2 (0 at start of step 2)
    # - extract_screen_text_ocr: 1 initial + 1 post-action = 2 (0 at start of step 2)
    assert gui.capture_calls == 3
    assert ann_spy.call_count == 2
    assert ocr_spy.call_count == 2


# ---------------------------------------------------------------------------
# 6. Direct dhash computation in _observe() without compute_screen_diff(s, s)
# ---------------------------------------------------------------------------


def test_observe_computes_dhash_directly_without_compute_screen_diff(tmp_path):
    frame_1, _ = _make_settled_frames()
    gui = MagicMock()
    gui.get_active_window_title.return_value = "Ubuntu Desktop"
    gui.list_windows.return_value = []
    gui.capture_screenshot.return_value = frame_1

    spatial = SpatialGroundingEngine()
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
    )

    with patch.object(spatial, "extract_screen_text_ocr", return_value=[]), \
         patch(
             "tools.ubuntu_autonomous_agent.compute_screen_diff",
             side_effect=AssertionError("_observe must not call compute_screen_diff(screenshot, screenshot)"),
         ):
        obs = agent._observe()

    expected_dhash = SpatialGroundingEngine._compute_dhash_str(frame_1)
    assert obs["screen_dhash"] == expected_dhash
    assert len(obs["screen_dhash"]) == 16


# ---------------------------------------------------------------------------
# 7. Removed "League of Legends" mock-frame fallback
# ---------------------------------------------------------------------------


def test_removed_mock_frame_fallback_returns_none_and_empty_dict():
    engine = SpatialGroundingEngine()
    assert not hasattr(engine, "_create_mock_desktop_frame")

    # Force all capture backends to fail / be unavailable
    engine.remote_frame_provider = lambda: None
    with patch("core.spatial.MSS_AVAILABLE", False), \
         patch("core.spatial.ImageGrab.grab", side_effect=RuntimeError("display unavailable")):
        assert engine.grab_fast_frame() is None

        som_res, som_marks = engine.capture_and_annotate(mode="som")
        assert som_res is None
        assert som_marks == {}

        crop_res, crop_marks = engine.capture_and_annotate(mode="crop")
        assert crop_res is None
        assert crop_marks == {}

    # Explicit remote provider raising an exception also returns None
    def _boom():
        raise ConnectionError("remote offline")

    engine.remote_frame_provider = _boom
    assert engine.grab_fast_frame() is None
