"""
Part 7.2 Acceptance & Regression Tests for pointer resolution, VLM scale-back,
planner-output normalization, defect fixes, and skill-replay prompts.

Covers:
  1. No-coords pointer actions (click, double_click, right_click, hover, move, drag,
     unknown mark_id) are NEVER dispatched to `gui`.
  2. Resolution order: numeric x/y -> mark_id (CURRENT obs["marks"]) -> target_label
     (obs["marks"] / obs["ocr_items"]) -> bbox centre, with screen-bounds clamping.
  3. Scale-back from <=1280x720 SoM image space (e.g. 2560x1440 with vision_scale=0.5)
     to native screen pixels, plus `coord_space="native"` / repair offset non-double-scaling.
  4. Unresolved pointer plans record `"pointer action without coordinates"` in
     `failed_attempts`, re-plan once with that failure in context, and trigger
     `needs_help` pause on the 2nd consecutive unresolved pointer failure.
  5. `at_current=True` allows omitting coordinates on click/double_click/right_click/
     hover/move, but NOT on drag.
  6. Defect fixes: drag with missing/`None` coords never defaults to 0 or crashes;
     hover/click_mark with non-int `mark_id` never crashes; RemoteGUIControlAgent
     hover_mark/click_mark with `center_x=None`/`center_y=None` never crashes or sends `None`.
  7. Planner-output normalization hoists top-level `x`, `y`, `mark_id`, `target_label`,
     `bbox` into `args` and normalizes uppercase/whitespace `action`.
  8. Skill-replay prompt in `ModelManager.plan_ubuntu_vision_step` presents descriptive
     text hints only (no copyable coordinate-less click JSON), instructs VLM to return
     `mark_id`, and preserves `len(steps) <= 4`.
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
from PIL import Image, ImageDraw

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.model_manager import ModelManager
from core.remote_task_client import JobStatus
from core.spatial import SpatialGroundingEngine
from tools.remote_gui_control import RemoteGUIControlAgent
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


class _RecordingPointerGUI:
    """In-memory GUI mock recording all pointer & control calls."""

    is_remote = True

    def __init__(self, screen_size: tuple[int, int] = (1920, 1080), *, fail_on_pointer: bool = False):
        self.screen_size = screen_size
        self.fail_on_pointer = fail_on_pointer
        self.active_job_id: Optional[str] = None
        self.active_window = "Test Window"
        self.pointer_calls: List[Dict[str, Any]] = []
        self.other_calls: List[Dict[str, Any]] = []
        self.released = 0
        self.step_count = 0
        self.frame_version = 0

    def set_active_job_id(self, jid: Optional[str]) -> None:
        self.active_job_id = jid

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return [{"id": "0x1", "title": self.active_window, "wm_class": "app", "active": True}]

    def get_screen_size(self) -> tuple[int, int]:
        return self.screen_size

    def capture_screenshot(self) -> Image.Image:
        # Distinct frames per pointer action so post-action diff succeeds cleanly
        # while _capture_settled() settles in 1 poll.
        self.step_count += 1
        img = Image.new("RGB", self.screen_size, color=(20 + (self.frame_version * 35) % 150, 24, 30))
        draw = ImageDraw.Draw(img)
        draw.rectangle([80, 60, 320, 160], fill=(225, 163, 71), outline=(255, 255, 255), width=2)
        return img

    def _record_pointer(self, op: str, **kwargs: Any) -> Dict[str, Any]:
        if self.fail_on_pointer:
            raise AssertionError(f"Pointer GUI method {op}({kwargs}) must NOT be called!")
        self.frame_version += 1
        entry = {"op": op, **kwargs}
        self.pointer_calls.append(entry)
        self.active_window = f"After {op}"
        return {"status": "success", "action": op, **kwargs}

    def click(self, x=None, y=None, button="left", clicks=1, move_duration=0.0, hover_delay=0.0, at_current=False):
        return self._record_pointer(
            "click",
            x=x,
            y=y,
            button=button,
            clicks=clicks,
            at_current=at_current,
        )

    def double_click(self, x=None, y=None, button="left", move_duration=0.0, hover_delay=0.0, at_current=False):
        return self._record_pointer(
            "double_click",
            x=x,
            y=y,
            button=button,
            at_current=at_current,
        )

    def right_click(self, x=None, y=None, move_duration=0.0, hover_delay=0.0, at_current=False):
        return self._record_pointer("right_click", x=x, y=y, at_current=at_current)

    def hover(self, x=None, y=None, duration=0.35, dwell_sec=0.25, at_current=False):
        return self._record_pointer("hover", x=x, y=y, at_current=at_current)

    def hover_mark(self, mark_id, mark_dict, duration=0.35, dwell_sec=0.25):
        target = mark_dict.get(mark_id) if isinstance(mark_dict, dict) else None
        cx = target.get("center_x") if isinstance(target, dict) else None
        cy = target.get("center_y") if isinstance(target, dict) else None
        return self._record_pointer("hover_mark", mark_id=mark_id, x=cx, y=cy)

    def move(self, x=None, y=None, duration=0.3, at_current=False):
        return self._record_pointer("move", x=x, y=y, at_current=at_current)

    def drag(self, x1=None, y1=None, x2=None, y2=None, duration=0.3, button="left"):
        return self._record_pointer("drag", x1=x1, y1=y1, x2=x2, y2=y2, button=button)

    def click_mark(self, mark_id, mark_dict, button="left", clicks=1, move_duration=0.0, hover_delay=0.0):
        target = mark_dict.get(mark_id) if isinstance(mark_dict, dict) else None
        cx = target.get("center_x") if isinstance(target, dict) else None
        cy = target.get("center_y") if isinstance(target, dict) else None
        return self._record_pointer("click_mark", mark_id=mark_id, x=cx, y=cy, button=button, clicks=clicks)

    def release_all_inputs(self) -> Dict[str, Any]:
        self.released += 1
        return {"status": "success"}


class _StaticSpatial:
    """Deterministic spatial mock supplying controlled marks, OCR items, and scale metadata."""

    def __init__(
        self,
        *,
        marks: Optional[Dict[int, Dict[str, Any]]] = None,
        ocr_items: Optional[List[Dict[str, Any]]] = None,
        vision_scale: float = 1.0,
        native_size: Optional[tuple[int, int]] = None,
        vision_size: Optional[tuple[int, int]] = None,
    ):
        self.marks = marks if marks is not None else {}
        self.ocr_items = ocr_items if ocr_items is not None else []
        self.vision_scale = vision_scale
        self.native_size = native_size
        self.vision_size = vision_size
        self.on_annotate: Optional[Any] = None

    def annotate_remote_screen(self, screenshot_img: Image.Image) -> Dict[str, Any]:
        if callable(self.on_annotate):
            self.on_annotate(self)
        ns = self.native_size or screenshot_img.size
        vs = self.vision_size or (
            int(round(ns[0] * self.vision_scale)),
            int(round(ns[1] * self.vision_scale)),
        )
        return {
            "image": screenshot_img,
            "image_b64": "FAKE_SOM_B64",
            "mark_dict": dict(self.marks),
            "ocr_items": list(self.ocr_items),
            "som_path": None,
            "catalog_text": SpatialGroundingEngine.format_marks_catalog(self.marks),
            "ocr_ms": 1.0,
            "som_ms": 1.0,
            "vision_scale": self.vision_scale,
            "native_size": ns,
            "vision_size": vs,
        }

    def extract_screen_text_ocr(self, screenshot_img: Any = None) -> List[Dict[str, Any]]:
        return list(self.ocr_items)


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


def _make_model_manager(models: Optional[List[str]] = None) -> ModelManager:
    tags_resp = MagicMock(status_code=200)
    tags_resp.json.return_value = {
        "models": [{"name": m} for m in (models or ["qwen3:8b", "qwen2.5vl:7b"])]
    }
    with patch("core.model_manager.requests.get", return_value=tags_resp):
        return ModelManager(ollama_host="http://mock-ollama:11434")


def _make_agent(
    tmp_path,
    *,
    gui: Any,
    spatial: Any = None,
    planner_fn: Any = None,
    model_mgr: Any = None,
    use_llm_planner: bool = False,
) -> UbuntuAutonomousAgent:
    return UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        planner_fn=planner_fn,
        model_mgr=model_mgr,
        use_llm_planner=use_llm_planner,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )


# ---------------------------------------------------------------------------
# 1. No-coords pointer actions are NEVER sent to gui
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "action,args",
    [
        ("click", {}),
        ("double_click", {}),
        ("right_click", {}),
        ("hover", {}),
        ("move", {}),
        ("drag", {}),
        ("drag", {"x1": 100, "y1": 200}),
        ("click", {"mark_id": 999}),
        ("click_mark", {"mark_id": 999}),
        ("hover", {"mark_id": 999}),
    ],
)
def test_no_coords_pointer_action_never_sent_to_gui(tmp_path, action, args):
    gui = _RecordingPointerGUI(fail_on_pointer=True)
    spatial = _StaticSpatial(
        marks={1: {"mark_id": 1, "name": "Submit", "center_x": 300, "center_y": 200, "bbox": (260, 180, 80, 40)}}
    )

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        if ctx["step"] == 1:
            return {"thought": "Missing coords", "action": action, "args": dict(args)}
        return {"thought": "Finish", "action": "done", "summary": "Recovered"}

    agent = _make_agent(tmp_path, gui=gui, spatial=spatial, planner_fn=_planner)
    res = agent.run_goal("job_no_coords", "Click target", max_steps=4)

    assert gui.pointer_calls == []
    assert res["steps"][0]["status"] == "error"
    assert res["steps"][0]["retry_reason"] == "pointer action without coordinates"

    # Direct _execute_action guard must also refuse to call gui
    obs = {"marks": spatial.marks, "ocr_items": [], "native_size": (1920, 1080), "vision_scale": 1.0}
    direct = agent._execute_action(action, dict(args), obs)
    assert direct["status"] == "error"
    assert gui.pointer_calls == []


# ---------------------------------------------------------------------------
# 2. Resolution order & screen-bounds clamping
# ---------------------------------------------------------------------------


def test_pointer_resolution_order_and_screen_bounds_clamping(tmp_path):
    gui = _RecordingPointerGUI(screen_size=(1920, 1080))
    spatial = _StaticSpatial(
        marks={
            2: {"mark_id": 2, "name": "Search Box", "center_x": 450, "center_y": 120, "bbox": (350, 100, 200, 40)},
            5: {"mark_id": 5, "name": "Play Video", "center_x": 820, "center_y": 640, "bbox": (770, 620, 100, 40)},
        },
        ocr_items=[
            {"text": "Sign In", "bbox": (1500, 40, 120, 36), "center_x": 1560, "center_y": 58},
        ],
        vision_scale=1.0,
        native_size=(1920, 1080),
        vision_size=(1920, 1080),
    )

    # Plan sequence exercises each precedence tier and clamping
    plans = [
        # 1. Explicit numeric x/y outranks mark_id, target_label, and bbox
        {
            "action": "click",
            "args": {"x": 111, "y": 222, "mark_id": 2, "target_label": "Play Video", "bbox": [900, 900, 40, 40]},
        },
        # 2. mark_id outranks target_label and bbox when x/y omitted (and uses CURRENT obs["marks"])
        {
            "action": "click",
            "args": {"mark_id": 5, "target_label": "Search Box", "bbox": [10, 10, 20, 20]},
        },
        # 3. target_label matches obs["marks"] before ocr_items / bbox
        {
            "action": "click",
            "args": {"target_label": "search box", "bbox": [10, 10, 20, 20]},
        },
        # 4. target_label falls back to obs["ocr_items"] when absent from marks
        {
            "action": "click",
            "args": {"target_label": "Sign In", "bbox": [10, 10, 20, 20]},
        },
        # 5. bbox centre fallback (list form)
        {
            "action": "click",
            "args": {"bbox": [100, 200, 60, 40]},
        },
        # 6. Out-of-bounds numeric x/y clamped to [0..1919, 0..1079]
        {
            "action": "click",
            "args": {"x": 5000, "y": -40},
        },
        {"action": "done", "summary": "All resolution tiers checked"},
    ]

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        # Simulate mark 5 shifting in CURRENT obs before step 2
        if ctx["step"] == 2:
            assert gui.pointer_calls[-1]["x"] == 111
            assert gui.pointer_calls[-1]["y"] == 222
        idx = ctx["step"] - 1
        return plans[idx] if idx < len(plans) else {"action": "done", "summary": "done"}

    def _shift_marks_on_step2(sp: _StaticSpatial) -> None:
        if gui.step_count >= 1:
            sp.marks[5] = {
                "mark_id": 5,
                "name": "Play Video",
                "center_x": 999,
                "center_y": 777,
                "bbox": (949, 757, 100, 40),
            }

    spatial.on_annotate = _shift_marks_on_step2
    agent = _make_agent(tmp_path, gui=gui, spatial=spatial, planner_fn=_planner)
    res = agent.run_goal("job_resolve_order", "Exercise resolution priority", max_steps=10)

    assert res["status"] == JobStatus.COMPLETED.value
    coords = [(c["x"], c["y"]) for c in gui.pointer_calls]
    assert coords == [
        (111, 222),     # 1. numeric x/y wins
        (999, 777),     # 2. mark_id from CURRENT obs["marks"] (after shift)
        (450, 120),     # 3. target_label matched in marks
        (1560, 58),     # 4. target_label matched in ocr_items
        (130, 220),     # 5. bbox centre (100+60/2, 200+40/2)
        (1919, 0),      # 6. clamped to (1920-1, 0)
    ]


# ---------------------------------------------------------------------------
# 3. Scale-back from <=1280x720 SoM space & coord_space="native"
# ---------------------------------------------------------------------------


def test_spatial_annotate_and_vlm_scale_back_and_native_no_double_scale(tmp_path):
    # Verify SpatialGroundingEngine.annotate_remote_screen emits scale metadata
    engine = SpatialGroundingEngine()
    hi_res = Image.new("RGB", (2560, 1440), color=(30, 35, 45))
    with patch.object(engine, "extract_screen_text_ocr", return_value=[]):
        ann = engine.annotate_remote_screen(hi_res, max_size=(1280, 720))

    assert ann["vision_scale"] == pytest.approx(0.5, abs=1e-4)
    assert ann["native_size"] == (2560, 1440)
    assert ann["vision_size"] == (1280, 720)

    # Empty screenshot branch also returns safe metadata defaults
    empty_ann = engine.annotate_remote_screen(None)
    assert empty_ann["vision_scale"] == 1.0
    assert empty_ann["native_size"] == (0, 0)

    # Now verify agent scales raw VLM (640, 360) -> (1280, 720) and skips double-scale for coord_space="native"
    gui = _RecordingPointerGUI(screen_size=(2560, 1440))
    spatial = _StaticSpatial(
        marks={},
        ocr_items=[],
        vision_scale=0.5,
        native_size=(2560, 1440),
        vision_size=(1280, 720),
    )

    plans = [
        # Raw VLM coordinates in 1280x720 SoM space -> must scale back x2 to (1280, 720)
        {"action": "click", "args": {"x": 640, "y": 360}},
        # Explicit coord_space="native" -> must NOT scale (640, 360) again
        {"action": "click", "args": {"x": 640, "y": 360, "coord_space": "native"}},
        # VLM bbox in 1280x720 SoM space -> centre (200+40/2=220, 100+20/2=110) scales to (440, 220)
        {"action": "click", "args": {"bbox": [200, 100, 40, 20]}},
        {"action": "done", "summary": "Scale-back verified"},
    ]
    agent = _make_agent(
        tmp_path,
        gui=gui,
        spatial=spatial,
        planner_fn=lambda ctx: plans[ctx["step"] - 1],
    )
    res = agent.run_goal("job_scale_back", "Verify VLM scale-back", max_steps=6)

    assert res["status"] == JobStatus.COMPLETED.value
    assert [(c["x"], c["y"]) for c in gui.pointer_calls] == [
        (1280, 720),
        (640, 360),
        (440, 220),
    ]


def test_repair_offset_retry_does_not_double_scale_on_scaled_display(tmp_path):
    """Part 6 repeated-failure offset retry (cx+18, cy+8) uses native pixels and must not be scaled again."""
    gui = _RecordingPointerGUI(screen_size=(2560, 1440))
    # Force identical screenshots and unchanged active window on step 1 so click produces no_change
    fixed_img = Image.new("RGB", (2560, 1440), color=(40, 40, 40))
    gui.capture_screenshot = lambda: fixed_img
    gui.get_active_window_title = lambda: "Test Window"
    gui.list_windows = lambda: [{"id": "0x1", "title": "Test Window", "wm_class": "app", "active": True}]

    spatial = _StaticSpatial(
        marks={1: {"mark_id": 1, "name": "Next", "center_x": 500, "center_y": 400, "bbox": (460, 380, 80, 40)}},
        vision_scale=0.5,
        native_size=(2560, 1440),
        vision_size=(1280, 720),
    )

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        if ctx["step"] in (1, 2):
            return {"action": "click_mark", "args": {"mark_id": 1}}
        return {"action": "done", "summary": "Done"}

    agent = _make_agent(tmp_path, gui=gui, spatial=spatial, planner_fn=_planner)
    agent.run_goal("job_repair_native", "Click Next", max_steps=4)

    assert len(gui.pointer_calls) == 2
    assert gui.pointer_calls[0]["op"] == "click_mark"
    # Step 2 repeated identical failure -> repair emits native offset (500+18, 400+8) = (518, 408)
    # Without coord_space="native", (518, 408) <= (1280, 720) would wrongly double to (1036, 816)!
    assert gui.pointer_calls[1]["op"] == "click"
    assert (gui.pointer_calls[1]["x"], gui.pointer_calls[1]["y"]) == (518, 408)


# ---------------------------------------------------------------------------
# 4. Unresolved pointer plan: failed_attempts, 1 re-plan, 2nd -> needs_help
# ---------------------------------------------------------------------------


def test_unresolved_pointer_replans_once_with_error_and_recovers(tmp_path):
    gui = _RecordingPointerGUI(screen_size=(1280, 720))
    spatial = _StaticSpatial(
        marks={3: {"mark_id": 3, "name": "Open", "center_x": 300, "center_y": 240, "bbox": (260, 220, 80, 40)}},
        native_size=(1280, 720),
        vision_size=(1280, 720),
    )
    seen_failed_attempts: List[List[Dict[str, Any]]] = []

    def _planner(ctx: Dict[str, Any]) -> Dict[str, Any]:
        seen_failed_attempts.append(list(ctx.get("failed_attempts") or []))
        if ctx["step"] == 1:
            return {"thought": "Bad click", "action": "click", "args": {}}
        if ctx["step"] == 2:
            return {"thought": "Use mark", "action": "click_mark", "args": {"mark_id": 3}}
        return {"thought": "Finished", "action": "done", "summary": "Clicked Open"}

    agent = _make_agent(tmp_path, gui=gui, spatial=spatial, planner_fn=_planner)
    res = agent.run_goal("job_replan_ok", "Click Open", max_steps=5)

    assert res["status"] == JobStatus.COMPLETED.value
    assert len(seen_failed_attempts) >= 2
    assert seen_failed_attempts[0] == []
    assert any(
        fa.get("reason") == "pointer action without coordinates"
        for fa in seen_failed_attempts[1]
    )
    assert len(gui.pointer_calls) == 1
    assert gui.pointer_calls[0]["op"] == "click_mark"
    assert gui.pointer_calls[0]["mark_id"] == 3


def test_two_consecutive_unresolved_pointer_plans_trigger_needs_help(tmp_path):
    gui = _RecordingPointerGUI(screen_size=(1280, 720), fail_on_pointer=True)
    spatial = _StaticSpatial(marks={}, native_size=(1280, 720), vision_size=(1280, 720))
    audit_path = str(tmp_path / "audit.jsonl")

    mm_calls: List[Dict[str, Any]] = []

    class _BadPointerMM:
        def plan_ubuntu_vision_step(self, goal: str, **kwargs: Any) -> Dict[str, Any]:
            mm_calls.append({"goal": goal, "failed_attempts": list(kwargs.get("failed_attempts") or [])})
            return {"thought": "Click blindly", "action": "click", "args": {}}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=spatial,
        model_mgr=_BadPointerMM(),
        use_llm_planner=True,
        audit_log_path=audit_path,
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    paused_seen = threading.Event()
    observed_steps: List[Dict[str, Any]] = []
    out_box: Dict[str, Any] = {}

    def _on_step(jid: str, rec: Dict[str, Any]) -> None:
        observed_steps.append(rec)
        if len(observed_steps) >= 2:
            # Poll briefly for PAUSED transition right after 2nd error step
            for _ in range(50):
                st = agent.get_job_state(jid)
                if st and st.get("status") == JobStatus.PAUSED.value:
                    paused_seen.set()
                    return
                time.sleep(0.01)

    t = threading.Thread(
        target=lambda: out_box.setdefault(
            "res",
            agent.run_goal("job_two_unresolved", "Click missing button", max_steps=5, on_step_callback=_on_step),
        ),
        daemon=True,
    )
    t.start()

    assert paused_seen.wait(timeout=5.0), "Agent did not enter PAUSED/needs_help after 2 unresolved pointer plans"
    st_paused = agent.get_job_state("job_two_unresolved")
    assert st_paused is not None
    assert st_paused["status"] == JobStatus.PAUSED.value
    assert "needs help" in st_paused["summary"].lower() or "pointer action without coordinates" in st_paused["summary"].lower()
    assert gui.released >= 1
    assert gui.pointer_calls == []
    assert len(mm_calls) == 2
    assert any(fa.get("reason") == "pointer action without coordinates" for fa in mm_calls[1]["failed_attempts"])

    agent.cancel("job_two_unresolved")
    t.join(timeout=3.0)
    assert not t.is_alive()

    with open(audit_path, "r", encoding="utf-8") as f:
        events = [json.loads(line)["event"] for line in f if line.strip()]
    assert "needs_help" in events
    assert all(s["status"] != "success" for s in observed_steps)


# ---------------------------------------------------------------------------
# 5. at_current=True allows omitting coords on click/hover/move, NOT on drag
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["click", "double_click", "right_click", "hover", "move"])
def test_at_current_true_allows_omitting_coords_for_single_point_actions(tmp_path, action):
    gui = _RecordingPointerGUI(screen_size=(1280, 720))
    spatial = _StaticSpatial(marks={}, native_size=(1280, 720), vision_size=(1280, 720))

    plans = [
        {"action": action, "args": {"at_current": True}},
        {"action": "done", "summary": "Done"},
    ]
    agent = _make_agent(tmp_path, gui=gui, spatial=spatial, planner_fn=lambda ctx: plans[ctx["step"] - 1])
    res = agent.run_goal(f"job_at_cur_{action}", f"Run {action} at current", max_steps=4)

    assert res["status"] == JobStatus.COMPLETED.value
    assert len(gui.pointer_calls) == 1
    assert gui.pointer_calls[0]["op"] == action


def test_at_current_true_does_not_bypass_drag_coordinates(tmp_path):
    gui = _RecordingPointerGUI(screen_size=(1280, 720), fail_on_pointer=True)
    spatial = _StaticSpatial(marks={}, native_size=(1280, 720), vision_size=(1280, 720))

    plans = [
        {"action": "drag", "args": {"at_current": True}},
        {"action": "done", "summary": "Done"},
    ]
    agent = _make_agent(tmp_path, gui=gui, spatial=spatial, planner_fn=lambda ctx: plans[ctx["step"] - 1])
    res = agent.run_goal("job_drag_at_cur", "Drag without coords", max_steps=4)

    assert gui.pointer_calls == []
    assert res["steps"][0]["status"] == "error"
    assert res["steps"][0]["retry_reason"] == "pointer action without coordinates"


# ---------------------------------------------------------------------------
# 6. Defect fixes: drag None/missing, non-int mark_id, RemoteGUIControlAgent mark guards
# ---------------------------------------------------------------------------


def test_defect_fixes_drag_none_and_non_int_mark_id_do_not_crash(tmp_path):
    gui = _RecordingPointerGUI(screen_size=(1280, 720), fail_on_pointer=True)
    agent = _make_agent(tmp_path, gui=gui)
    obs = {
        "marks": {1: {"mark_id": 1, "name": "Btn", "center_x": 100, "center_y": 200, "bbox": None}},
        "ocr_items": [],
        "native_size": (1280, 720),
        "vision_scale": 1.0,
    }

    # drag with None or missing coords must not default to 0 or raise TypeError
    for bad_drag in (
        {},
        {"x1": None, "y1": 10, "x2": 20, "y2": 30},
        {"x1": 10, "y1": 20, "x2": None, "y2": None},
    ):
        res = agent._execute_action("drag", bad_drag, obs)
        assert res["status"] == "error"

    # hover & click_mark with non-int or bool mark_id must not raise ValueError/TypeError
    for bad_mid in ("abc", None, True, 1.5):
        res_h = agent._execute_action("hover", {"mark_id": bad_mid}, obs)
        assert res_h["status"] == "error"
        res_cm = agent._execute_action("click_mark", {"mark_id": bad_mid}, obs)
        assert res_cm["status"] == "error"

    # _resolve_target_label_and_key must survive marks[1]["bbox"] is None
    mid, lbl, key = agent._resolve_target_label_and_key("click", {"x": 100, "y": 200}, obs)
    assert key.startswith("xy:")
    assert gui.pointer_calls == []


def test_remote_gui_hover_mark_and_click_mark_guard_none_coordinates():
    mock_session = MagicMock()
    mock_session.request.side_effect = AssertionError("HTTP must not be called for None coordinates")

    remote = RemoteGUIControlAgent(
        config={"enabled": True, "host": "100.64.0.9", "port": 8790, "token": "valid-test-token-1234"},
        session=mock_session,
    )
    marks_missing_xy = {
        1: {"mark_id": 1, "name": "Broken Button", "center_x": None, "center_y": None, "bbox": None},
        2: {"mark_id": 2, "name": "BBox Fallback", "center_x": None, "center_y": None, "bbox": (10, 20, 40, 20)},
    }

    res_hover = remote.hover_mark(1, marks_missing_xy)
    assert res_hover["status"] == "error"
    assert not mock_session.request.called

    res_click = remote.click_mark(1, marks_missing_xy)
    assert res_click["status"] == "error"
    assert not mock_session.request.called

    # Valid bbox fallback works without crashing and sends computed centre (30, 30)
    ok_session = MagicMock()
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"status": "success", "x": 30, "y": 30}
    ok_session.request.return_value = ok_resp
    remote_ok = RemoteGUIControlAgent(
        config={"enabled": True, "host": "100.64.0.9", "port": 8790, "token": "valid-test-token-1234"},
        session=ok_session,
    )
    res_bbox_click = remote_ok.click_mark(2, marks_missing_xy)
    assert res_bbox_click["status"] == "success"
    sent_payload = ok_session.request.call_args.kwargs["json"]
    assert sent_payload["x"] == 30
    assert sent_payload["y"] == 30


# ---------------------------------------------------------------------------
# 7. Planner-output normalization (top-level coords & action casing/whitespace)
# ---------------------------------------------------------------------------


def test_planner_output_normalization_hoists_top_level_coords_and_cleans_action(tmp_path):
    gui = _RecordingPointerGUI(screen_size=(1280, 720))
    spatial = _StaticSpatial(
        marks={4: {"mark_id": 4, "name": "Play", "center_x": 600, "center_y": 350, "bbox": (560, 330, 80, 40)}},
        native_size=(1280, 720),
        vision_size=(1280, 720),
    )

    plans = [
        {"thought": "Click top-level xy", "action": "  CLICK ", "x": 123, "y": 456},
        {"thought": "Click top-level mark", "action": " Click_Mark ", "mark_id": 4, "target_label": "Play"},
        {"thought": "Click top-level bbox", "action": "DOUBLE_CLICK", "bbox": [100, 100, 40, 20]},
        {"thought": "Done", "action": " DONE ", "summary": "Normalized"},
    ]
    agent = _make_agent(tmp_path, gui=gui, spatial=spatial, planner_fn=lambda ctx: plans[ctx["step"] - 1])
    res = agent.run_goal("job_norm", "Test planner normalization", max_steps=6)

    assert res["status"] == JobStatus.COMPLETED.value
    assert gui.pointer_calls[0]["op"] == "click"
    assert (gui.pointer_calls[0]["x"], gui.pointer_calls[0]["y"]) == (123, 456)
    assert gui.pointer_calls[1]["op"] == "click_mark"
    assert gui.pointer_calls[1]["mark_id"] == 4
    assert gui.pointer_calls[2]["op"] == "double_click"
    assert (gui.pointer_calls[2]["x"], gui.pointer_calls[2]["y"]) == (120, 110)


def test_model_manager_plan_ubuntu_vision_step_normalizes_top_level_keys():
    mm = _make_model_manager(["qwen3:8b", "qwen2.5vl:7b"])
    ndjson = [
        json.dumps({
            "message": {
                "content": json.dumps({
                    "thought": "Click Search",
                    "action": "  CLICK  ",
                    "mark_id": 7,
                    "x": 200,
                    "y": 150,
                    "target_label": "Search",
                })
            },
            "done": True,
        })
    ]

    with patch("core.model_manager.requests.post", return_value=_StreamingResponse(ndjson)):
        plan = mm.plan_ubuntu_vision_step(
            "Click Search",
            som_image_b64="FAKE_B64",
            catalog_text="[7] Search (search_box) @ (200, 150)",
        )

    assert plan is not None
    assert plan["action"] == "click"
    assert plan["args"]["mark_id"] == 7
    assert plan["args"]["x"] == 200
    assert plan["args"]["y"] == 150
    assert plan["args"]["target_label"] == "Search"


# ---------------------------------------------------------------------------
# 8. Skill-replay prompt contains descriptive hints only (no coordinate-less JSON)
# ---------------------------------------------------------------------------


def test_skill_replay_prompt_descriptive_hints_only_and_requires_mark_id():
    mm = _make_model_manager(["qwen3:8b", "qwen2.5vl:7b"])
    captured_payloads: List[Dict[str, Any]] = []

    def _fake_post(url, json=None, stream=False, timeout=None):
        captured_payloads.append(json)
        return _StreamingResponse([
            '{"message": {"content": "{\\"thought\\": \\"Click search\\", \\"action\\": \\"click_mark\\", \\"args\\": {\\"mark_id\\": 1}}"}, "done": true}'
        ])

    skills = [
        {
            "title": "YouTube Search",
            "slug": "youtube_search",
            "steps": [
                {"step": 1, "action": "launch_app", "args": {"app": "chrome"}},
                {"step": 2, "action": "click", "target_label": "Search", "element_type": "search_box", "window_title": "YouTube - Google Chrome", "args": {}},
                {"step": 3, "action": "type_text", "target_label": "Search", "args": {}},
                {"step": 4, "action": "press_key", "args": {"key": "enter"}},
                {"step": 5, "action": "click_mark", "target_label": "First Video", "args": {}},
                {"step": 6, "action": "hover", "target_label": "Play", "args": {}},
            ],
            "failure_lessons": [],
            "fallback_tips": [],
        }
    ]

    with patch("core.model_manager.requests.post", side_effect=_fake_post):
        plan = mm.plan_ubuntu_vision_step(
            "Search YouTube",
            som_image_b64="FAKE_B64",
            catalog_text="[1] Search (search_box) @ (400, 110)",
            matched_skills=skills,
        )

    assert plan is not None
    assert len(captured_payloads) == 1
    sys_msg = captured_payloads[0]["messages"][0]["content"]
    user_raw = captured_payloads[0]["messages"][1]["content"]
    user_ctx = json.loads(user_raw)

    # System prompt instructs VLM to return mark_id (or explicit coords) and treat skill steps as hints only
    assert "mark_id" in sys_msg
    assert "descriptive hints" in sys_msg.lower() or "soft guidance" in sys_msg.lower()

    # Skill steps are formatted as descriptive text strings, <= 4 steps, and NEVER raw coordinate-less click dicts
    assert len(user_ctx["matched_skills"]) == 1
    skill_steps = user_ctx["matched_skills"][0]["steps"]
    assert len(skill_steps) <= 4
    assert len(skill_steps) == 4
    assert all(isinstance(s, str) for s in skill_steps)
    assert any("Search" in s and "Google Chrome" in s for s in skill_steps)
    assert '{"action": "click", "args": {}}' not in user_raw
    assert '"args": {}' not in json.dumps(user_ctx["matched_skills"])
