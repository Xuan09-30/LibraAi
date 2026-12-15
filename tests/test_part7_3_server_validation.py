"""
Part 7.3 Acceptance & Regression Tests for Server-Side Pointer Validation,
Real Pointer Readback (`GET /cursor`), `pointer_mismatch`, and Old-Node Compatibility.

Covers:
  1. `executor_server.py` `/click`, `/double_click`, `/hover`, `/move`, `/drag`
     return HTTP 400 `{"error": "missing_coordinates", ...}` when coords are absent
     and `at_current` is not True (never HTTP 200 with `x: null`); invalid
     `button="side4"` still returns HTTP 422.
  2. `at_current=True` works on `/click`, `/double_click`, `/hover`, `/move`
     (returning real `x`, `y`, `cursor_x`, `cursor_y`), and on `/drag` only when
     `x2`/`y2` are provided (returning 400 if end coords are missing).
  3. Pointer endpoints read `get_mouse_position()` (including `xdotool
     getmouselocation --shell` fallback) and return `cursor_x`, `cursor_y`, `cursor`;
     `GET /cursor` returns `x`, `y`, `cursor_x`, `cursor_y` (401 without valid token).
  4. `/version` returns bumped `build` (`"2026-12-15-v2.2"`), includes `"/cursor"`
     in `routes`, and advertises `strict_pointer_coords`, `cursor_readback`, and
     `cursor_endpoint` in capabilities.
  5. Client + agent `pointer_mismatch`: when node returns `cursor_x`/`cursor_y`
     differing from intended target beyond 8px tolerance, `RemoteGUIControlAgent`
     flags `pointer_mismatch=True` and `UbuntuAutonomousAgent.run_goal()` marks
     the step failed (`status="error"`, `verification="pointer_mismatch"`).
  6. Old-node fallback path: when `/version` lacks `/cursor` or returns an older
     build (`"2026-12-14-v2.1"`), `ensure_version_checked()` flags `outdated=True`,
     emits `"executor outdated"` notice, relies on client-side pointer validation,
     and runs without crashing when older node omits `cursor_x`/`cursor_y`.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import remote_node.executor_server as es_mod
from core.remote_task_client import JobStatus, RemoteTaskClient
from core.spatial import SpatialGroundingEngine
from remote_node.executor_server import ExecutorBackend, create_app
from tools.remote_gui_control import REQUIRED_EXECUTOR_ROUTES, RemoteGUIControlAgent
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent


TEST_TOKEN = "libra_part7_3_test_secret_token_0123456789"
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_TOKEN}"}


class _FakeExecutorBackend(ExecutorBackend):
    """Deterministic in-memory X11 backend for Part 7.3 server/client tests."""

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        *,
        initial_pos: Tuple[int, int] = (100, 200),
        freeze_cursor: bool = False,
    ):
        super().__init__(display=":1", cdp_port=9222)
        self.width = width
        self.height = height
        self.mouse_pos: Tuple[int, int] = initial_pos
        self.freeze_cursor = freeze_cursor
        self.active_window = "Test Browser"
        self.calls: List[Tuple[str, Any]] = []
        self.mouse_pos_reads = 0
        self._frame_gen = 0

    def get_screen_size(self) -> Tuple[int, int]:
        return self.width, self.height

    def get_mouse_position(self) -> Tuple[int, int]:
        self.mouse_pos_reads += 1
        return self.mouse_pos

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return [{"id": "0x1", "title": self.active_window, "wm_class": "browser", "active": True}]

    def capture_image(self, bbox: Optional[Tuple[int, int, int, int]] = None) -> Image.Image:
        color = (25, 35, 65) if self._frame_gen % 2 == 0 else (210, 220, 235)
        img = Image.new("RGB", (self.width, self.height), color=color)
        draw = ImageDraw.Draw(img)
        draw.rectangle([100, 100, 320, 200], fill=(225, 163, 71), outline=(255, 255, 255), width=2)
        if bbox is not None:
            bx, by, bw, bh = bbox
            img = img.crop((bx, by, bx + bw, by + bh))
        return img

    def move(self, x: int, y: int, duration: float = 0.0) -> Dict[str, Any]:
        cx, cy = self.clamp_coordinates(x, y)
        if not self.freeze_cursor:
            self.mouse_pos = (cx, cy)
        self.calls.append(("move", (cx, cy, duration)))
        return {"status": "success", "action": "move", "x": cx, "y": cy, "duration": duration}

    def hover(self, x: int, y: int, duration: float = 0.35, dwell_sec: float = 0.25) -> Dict[str, Any]:
        cx, cy = self.clamp_coordinates(x, y)
        if not self.freeze_cursor:
            self.mouse_pos = (cx, cy)
        self.calls.append(("hover", (cx, cy, duration, dwell_sec)))
        return {"status": "ok", "action": "hover", "x": cx, "y": cy, "duration": duration, "dwell_sec": dwell_sec}

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        clicks: int = 1,
        verify_change: bool = True,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
    ) -> Dict[str, Any]:
        cx, cy = (None, None)
        if x is not None and y is not None:
            cx, cy = self.clamp_coordinates(x, y)
            if not self.freeze_cursor:
                self.mouse_pos = (cx, cy)
        self._frame_gen += 1
        self.calls.append(("click", (cx, cy, button, clicks)))
        return {
            "status": "success",
            "action": "click",
            "x": cx,
            "y": cy,
            "button": button,
            "clicks": clicks,
            "verified_change": bool(verify_change),
            "voice_response": "Clicked.",
        }

    def double_click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        verify_change: bool = True,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
    ) -> Dict[str, Any]:
        return self.click(
            x=x,
            y=y,
            button=button,
            clicks=2,
            verify_change=verify_change,
            move_duration=move_duration,
            hover_delay=hover_delay,
        )

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration: float = 0.3,
        button: str = "left",
    ) -> Dict[str, Any]:
        sx, sy = self.clamp_coordinates(x1, y1)
        ex, ey = self.clamp_coordinates(x2, y2)
        if not self.freeze_cursor:
            self.mouse_pos = (ex, ey)
        self._frame_gen += 1
        self.calls.append(("drag", (sx, sy, ex, ey, duration, button)))
        return {"status": "success", "action": "drag", "x1": sx, "y1": sy, "x2": ex, "y2": ey, "button": button}


class _TestClientAdapter:
    """Bridges `requests.Session.request()` calls onto a FastAPI TestClient."""

    def __init__(self, tc: TestClient):
        self._tc = tc

    def request(self, method: str, url: str, **kwargs) -> Any:
        parsed = urlparse(str(url))
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        kwargs.pop("timeout", None)
        return self._tc.request(method, path, **kwargs)


class _MockResponse:
    def __init__(self, status_code: int, payload: Any, headers: Optional[Dict[str, str]] = None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.content = payload if isinstance(payload, (bytes, bytearray)) else b""
        self.text = "" if isinstance(payload, (bytes, bytearray)) else json.dumps(payload)

    def json(self):
        return self._payload


class _MockSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls: List[Tuple[str, str, Any, Dict[str, Any]]] = []

    def request(self, method: str, url: str, json=None, params=None, headers=None, timeout=None, **kwargs):
        parsed = urlparse(str(url))
        path = parsed.path or "/"
        self.calls.append((method.upper(), path, json, dict(headers or {})))
        return self._handler(method.upper(), path, json, params, headers or {})


class _StaticSpatial:
    def __init__(self, marks: Optional[Dict[int, Dict[str, Any]]] = None, native_size: Tuple[int, int] = (1280, 720)):
        self.marks = marks or {}
        self.native_size = native_size

    def annotate_remote_screen(self, screenshot_img: Image.Image) -> Dict[str, Any]:
        return {
            "image": screenshot_img,
            "image_b64": "FAKE_SOM_B64",
            "mark_dict": dict(self.marks),
            "ocr_items": [],
            "som_path": None,
            "catalog_text": SpatialGroundingEngine.format_marks_catalog(self.marks),
            "ocr_ms": 1.0,
            "som_ms": 1.0,
            "vision_scale": 1.0,
            "native_size": self.native_size,
            "vision_size": self.native_size,
        }

    def extract_screen_text_ocr(self, screenshot_img: Any = None) -> List[Dict[str, Any]]:
        return []


def _make_remote_agent(session: Any, *, on_action_callback=None) -> RemoteGUIControlAgent:
    return RemoteGUIControlAgent(
        config={
            "enabled": True,
            "host": "100.64.0.42",
            "port": 8790,
            "novnc_port": 6080,
            "cdp_port": 9222,
            "token": TEST_TOKEN,
        },
        session=session,
        on_action_callback=on_action_callback,
    )


# ---------------------------------------------------------------------------
# 1. Server HTTP 400 `missing_coordinates` & HTTP 422 preservation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "endpoint,expected_action,payload",
    [
        ("/click", "click", {}),
        ("/click", "click", {"x": 100}),
        ("/click", "click", {"y": 200}),
        ("/click", "click", {"x": 100, "at_current": False}),
        ("/double_click", "double_click", {}),
        ("/double_click", "double_click", {"x": 50}),
        ("/hover", "hover", {}),
        ("/hover", "hover", {"y": 75}),
        ("/move", "move", {}),
        ("/move", "move", {"x": 300}),
        ("/drag", "drag", {}),
        ("/drag", "drag", {"x1": 10, "y1": 20}),
        ("/drag", "drag", {"x2": 100, "y2": 200}),
        ("/drag", "drag", {"x1": 10, "y1": 20, "x2": 100}),
    ],
)
def test_pointer_endpoints_return_400_when_coords_missing(endpoint, expected_action, payload):
    backend = _FakeExecutorBackend()
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    resp = tc.post(endpoint, json=payload, headers=AUTH_HEADERS)
    assert resp.status_code == 400
    body = resp.json()
    assert body["error"] == "missing_coordinates"
    assert body["action"] == expected_action
    assert backend.calls == []


def test_normal_click_never_returns_null_x_and_invalid_button_stays_422():
    backend = _FakeExecutorBackend()
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    ok_resp = tc.post("/click", json={"x": 210, "y": 140, "button": "left"}, headers=AUTH_HEADERS)
    assert ok_resp.status_code == 200
    ok_body = ok_resp.json()
    assert ok_body["x"] == 210
    assert ok_body["y"] == 140
    assert ok_body["x"] is not None and ok_body["y"] is not None

    for endpoint, bad_payload in (
        ("/click", {"x": 10, "y": 10, "button": "side4"}),
        ("/double_click", {"x": 10, "y": 10, "button": "side4"}),
        ("/drag", {"x1": 10, "y1": 10, "x2": 20, "y2": 20, "button": "side4"}),
    ):
        r_422 = tc.post(endpoint, json=bad_payload, headers=AUTH_HEADERS)
        assert r_422.status_code == 422


# ---------------------------------------------------------------------------
# 2. `at_current=True` on server & client
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint,action", [("/click", "click"), ("/double_click", "double_click"), ("/hover", "hover"), ("/move", "move")])
def test_at_current_true_succeeds_for_single_point_endpoints(endpoint, action):
    backend = _FakeExecutorBackend(initial_pos=(345, 456))
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    resp = tc.post(endpoint, json={"at_current": True}, headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["x"] == 345
    assert body["y"] == 456
    assert body["cursor_x"] == 345
    assert body["cursor_y"] == 456
    assert body["cursor"] == {"x": 345, "y": 456}
    assert len(backend.calls) == 1


def test_drag_at_current_requires_end_coordinates():
    backend = _FakeExecutorBackend(initial_pos=(345, 456))
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    # Missing x2/y2 -> 400
    for bad_payload in ({"at_current": True}, {"at_current": True, "x2": 600}, {"at_current": True, "y2": 500}):
        r_bad = tc.post("/drag", json=bad_payload, headers=AUTH_HEADERS)
        assert r_bad.status_code == 400
        assert r_bad.json()["error"] == "missing_coordinates"
        assert r_bad.json()["action"] == "drag"
    assert backend.calls == []

    # Valid at_current=True + x2/y2 -> uses current cursor (345, 456) as start
    r_ok = tc.post("/drag", json={"at_current": True, "x2": 600, "y2": 500}, headers=AUTH_HEADERS)
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert (body["x1"], body["y1"], body["x2"], body["y2"]) == (345, 456, 600, 500)
    assert body["cursor_x"] == 600
    assert body["cursor_y"] == 500


def test_remote_gui_client_side_missing_coords_guard_and_at_current():
    backend = _FakeExecutorBackend(initial_pos=(250, 350))
    app = create_app(token=TEST_TOKEN, backend=backend)
    agent = _make_remote_agent(_TestClientAdapter(TestClient(app)))

    # Missing coords without at_current -> blocked client-side before HTTP
    for call in (
        lambda: agent.move(None, 10),
        lambda: agent.hover(10, None),
        lambda: agent.click(None, None),
        lambda: agent.double_click(10, None),
        lambda: agent.right_click(None, 10),
        lambda: agent.drag(None, 10, 20, 30),
        lambda: agent.drag(10, 20, None, None),
    ):
        res = call()
        assert res["status"] == "error"
        assert res.get("error") == "missing_coordinates"
    assert backend.calls == []

    # at_current=True forwards cleanly on single-point methods
    for call in (
        lambda: agent.move(at_current=True),
        lambda: agent.hover(at_current=True, duration=0.0, dwell_sec=0.0),
        lambda: agent.click(at_current=True),
        lambda: agent.double_click(at_current=True),
        lambda: agent.right_click(at_current=True),
    ):
        res = call()
        assert res["status"] in ("success", "ok")
        assert res["x"] == 250
        assert res["y"] == 350
        assert res["cursor_x"] == 250
        assert res["cursor_y"] == 350


# ---------------------------------------------------------------------------
# 3. Real pointer readback (`xdotool getmouselocation`) & `GET /cursor`
# ---------------------------------------------------------------------------


def test_executor_backend_get_mouse_position_xdotool_shell_path(monkeypatch):
    backend = ExecutorBackend(display=":1", cdp_port=9222)
    monkeypatch.setattr(backend, "_get_pyautogui", lambda: None)
    monkeypatch.setattr(backend, "has_xdotool", lambda: True)

    seen_cmds: List[List[str]] = []

    def fake_check_output(cmd, env=None, text=True, timeout=None):
        seen_cmds.append(list(cmd))
        return "X=712\nY=384\nSCREEN=0\nWINDOW=98765\n"

    monkeypatch.setattr(es_mod.subprocess, "check_output", fake_check_output)

    pos = backend.get_mouse_position()
    assert pos == (712, 384)
    assert seen_cmds == [["xdotool", "getmouselocation", "--shell"]]


def test_get_cursor_endpoint_auth_and_pointer_endpoints_readback():
    backend = _FakeExecutorBackend(initial_pos=(111, 222))
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    # Auth enforcement on GET /cursor
    assert tc.get("/cursor").status_code == 401
    assert tc.get("/cursor", headers={"Authorization": "Bearer wrong_token_value_123456"}).status_code == 401

    r_cur = tc.get("/cursor", headers=AUTH_HEADERS)
    assert r_cur.status_code == 200
    assert r_cur.json() == {"x": 111, "y": 222, "cursor_x": 111, "cursor_y": 222}

    # Every pointer endpoint reads get_mouse_position() and returns cursor_x/cursor_y/cursor
    cases = [
        ("/move", {"x": 300, "y": 200}, (300, 200)),
        ("/hover", {"x": 320, "y": 240, "duration": 0.0, "dwell_sec": 0.0}, (320, 240)),
        ("/click", {"x": 400, "y": 300}, (400, 300)),
        ("/double_click", {"x": 450, "y": 350}, (450, 350)),
        ("/drag", {"x1": 100, "y1": 100, "x2": 520, "y2": 410, "duration": 0.0}, (520, 410)),
    ]
    for endpoint, payload, expected_xy in cases:
        reads_before = backend.mouse_pos_reads
        resp = tc.post(endpoint, json=payload, headers=AUTH_HEADERS)
        assert resp.status_code == 200
        body = resp.json()
        assert backend.mouse_pos_reads > reads_before
        assert body["cursor_x"] == expected_xy[0]
        assert body["cursor_y"] == expected_xy[1]
        assert body["cursor"] == {"x": expected_xy[0], "y": expected_xy[1]}


# ---------------------------------------------------------------------------
# 4. `/version` bump, `/cursor` route & new capabilities
# ---------------------------------------------------------------------------


def test_version_and_capabilities_bump_and_routes():
    backend = _FakeExecutorBackend()
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    assert "/cursor" in REQUIRED_EXECUTOR_ROUTES

    v_resp = tc.get("/version", headers=AUTH_HEADERS)
    assert v_resp.status_code == 200
    v_body = v_resp.json()
    assert v_body["protocol"] == 2
    assert v_body["build"] == "2026-12-15-v2.2"
    assert "/cursor" in v_body["routes"]
    caps_list = v_body.get("capabilities") or []
    for cap in ("strict_pointer_coords", "cursor_readback", "cursor_endpoint"):
        assert cap in caps_list

    c_resp = tc.get("/capabilities", headers=AUTH_HEADERS)
    assert c_resp.status_code == 200
    c_body = c_resp.json()
    assert c_body.get("strict_pointer_coords") is True
    assert c_body.get("cursor_readback") is True
    assert c_body.get("cursor_endpoint") is True

    adapter = _TestClientAdapter(tc)
    agent = _make_remote_agent(adapter)
    ver = agent.check_version()
    assert ver["ok"] is True
    assert ver["outdated"] is False
    assert ver["missing_routes"] == []

    task_client = RemoteTaskClient(
        config={"enabled": True, "host": "100.64.0.42", "port": 8790, "token": TEST_TOKEN},
        session=adapter,
    )
    tc_ver = task_client.fetch_version()
    assert tc_ver["ok"] is True
    assert tc_ver["outdated"] is False


# ---------------------------------------------------------------------------
# 5. Client & Agent `pointer_mismatch` detection and step failure
# ---------------------------------------------------------------------------


def test_remote_gui_pointer_mismatch_tolerance_and_drag_target():
    # Node returns cursor within 8px tolerance -> pointer_mismatch=False
    def handler_within_tol(method, path, body, _params, _hdrs):
        if path == "/click":
            return _MockResponse(200, {"status": "success", "action": "click", "x": 200, "y": 300, "cursor_x": 208, "cursor_y": 292})
        return _MockResponse(200, {"status": "success"})

    agent_ok = _make_remote_agent(_MockSession(handler_within_tol))
    res_ok = agent_ok.click(200, 300)
    assert res_ok["status"] == "success"
    assert res_ok["pointer_mismatch"] is False
    assert (res_ok["cursor_x"], res_ok["cursor_y"]) == (208, 292)

    # Node returns cursor beyond 8px tolerance -> pointer_mismatch=True (without overwriting server status)
    def handler_mismatch(method, path, body, _params, _hdrs):
        if path in ("/click", "/double_click", "/hover", "/move"):
            return _MockResponse(200, {"status": "success", "action": path.lstrip("/"), "x": 200, "y": 300, "cursor_x": 209, "cursor_y": 300})
        if path == "/drag":
            return _MockResponse(200, {"status": "success", "action": "drag", "x1": 100, "y1": 100, "x2": 500, "y2": 400, "cursor_x": 120, "cursor_y": 110})
        return _MockResponse(200, {"status": "success"})

    agent_bad = _make_remote_agent(_MockSession(handler_mismatch))
    for res in (
        agent_bad.click(200, 300),
        agent_bad.double_click(200, 300),
        agent_bad.hover(200, 300, duration=0.0, dwell_sec=0.0),
        agent_bad.move(200, 300),
        agent_bad.drag(100, 100, 500, 400, duration=0.0),
    ):
        assert res["pointer_mismatch"] is True
        assert res["status"] == "success"


def test_ubuntu_autonomous_agent_marks_step_failed_on_pointer_mismatch(tmp_path):
    # Backend freezes mouse at (50, 50) even when click(400, 300) is executed -> mismatch
    backend = _FakeExecutorBackend(initial_pos=(50, 50), freeze_cursor=True)
    app = create_app(token=TEST_TOKEN, backend=backend)
    remote_gui = _make_remote_agent(_TestClientAdapter(TestClient(app)))

    plans = [
        {"thought": "Click target", "action": "click", "args": {"x": 400, "y": 300}},
        {"thought": "Stop", "action": "done", "summary": "Finished"},
    ]
    agent = UbuntuAutonomousAgent(
        gui_control=remote_gui,
        spatial=_StaticSpatial(),
        planner_fn=lambda ctx: plans[ctx["step"] - 1],
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    res = agent.run_goal("job_ptr_mismatch", "Click target button", max_steps=4)

    first_step = res["steps"][0]
    assert first_step["action"] == "click"
    assert first_step["status"] == "error"
    assert first_step["verification"] == "pointer_mismatch"


# ---------------------------------------------------------------------------
# 6. Old-node compatibility, `ensure_version_checked()`, & fallback path
# ---------------------------------------------------------------------------


def test_old_node_detection_by_missing_cursor_or_old_build_and_minimal_fallback():
    # Case A: /version omits /cursor route
    routes_no_cursor = [r for r in REQUIRED_EXECUTOR_ROUTES if r != "/cursor"]
    sess_no_cursor = _MockSession(
        lambda m, p, b, pr, h: _MockResponse(
            200,
            {"protocol": 2, "build": "2026-12-15-v2.2", "routes": routes_no_cursor},
        )
    )
    ver_a = _make_remote_agent(sess_no_cursor).check_version()
    assert ver_a["outdated"] is True
    assert "/cursor" in ver_a["missing_routes"]

    tc_a = RemoteTaskClient(
        config={"enabled": True, "host": "100.64.0.42", "port": 8790, "token": TEST_TOKEN},
        session=sess_no_cursor,
    ).fetch_version()
    assert tc_a["outdated"] is True
    assert "/cursor" in tc_a["missing_routes"]

    # Case B: /version returns older build "2026-12-14-v2.1" even with routes present
    sess_old_build = _MockSession(
        lambda m, p, b, pr, h: _MockResponse(
            200,
            {"protocol": 2, "build": "2026-12-14-v2.1", "routes": list(REQUIRED_EXECUTOR_ROUTES)},
        )
    )
    ver_b = _make_remote_agent(sess_old_build).check_version()
    assert ver_b["outdated"] is True
    assert "executor outdated" in ver_b["message"].lower()

    tc_b = RemoteTaskClient(
        config={"enabled": True, "host": "100.64.0.42", "port": 8790, "token": TEST_TOKEN},
        session=sess_old_build,
    ).fetch_version()
    assert tc_b["outdated"] is True
    assert "executor outdated" in tc_b["message"].lower()

    # Case C: minimal /version response without routes/build/protocol stays compatible (outdated=False)
    sess_minimal = _MockSession(lambda m, p, b, pr, h: _MockResponse(200, {"status": "success"}))
    ver_c = _make_remote_agent(sess_minimal).check_version()
    assert ver_c["outdated"] is False


def test_ensure_version_checked_caches_emits_notice_and_ignores_transient_errors():
    routes_no_cursor = [r for r in REQUIRED_EXECUTOR_ROUTES if r != "/cursor"]

    def old_handler(method, path, body, params, hdrs):
        if path == "/version":
            return _MockResponse(200, {"protocol": 2, "build": "2026-12-14-v2.1", "routes": routes_no_cursor})
        return _MockResponse(200, {"status": "ok"})

    events: List[Dict[str, Any]] = []
    sess = _MockSession(old_handler)
    agent = _make_remote_agent(sess, on_action_callback=events.append)

    first = agent.ensure_version_checked()
    second = agent.ensure_version_checked()
    assert first["outdated"] is True
    assert second["outdated"] is True
    assert getattr(agent, "_node_outdated", False) is True

    # Cached: /version called once and executor_version notice emitted once
    version_calls = [c for c in sess.calls if c[1] == "/version"]
    assert len(version_calls) == 1
    ver_events = [e for e in events if e["action"] == "executor_version"]
    assert len(ver_events) == 1
    assert ver_events[0]["ok"] is False
    assert ver_events[0].get("outdated") is True
    assert "executor outdated" in ver_events[0]["detail"].lower()

    # Transient network error does NOT mark _node_outdated=True
    def net_err_handler(method, path, body, params, hdrs):
        raise ConnectionError("Temporary Tailscale timeout")

    err_agent = _make_remote_agent(_MockSession(net_err_handler))
    err_res = err_agent.ensure_version_checked()
    assert err_res["outdated"] is False
    assert getattr(err_agent, "_node_outdated", False) is False


def test_ubuntu_agent_old_node_fallback_runs_without_cursor_readback(tmp_path):
    """Old node omits /cursor and cursor_x/cursor_y; client still validates coords and finishes cleanly."""
    routes_no_cursor = [r for r in REQUIRED_EXECUTOR_ROUTES if r != "/cursor"]
    frame_idx = {"n": 0}

    def _png_bytes(color: Tuple[int, int, int]) -> bytes:
        import io

        img = Image.new("RGB", (1280, 720), color=color)
        draw = ImageDraw.Draw(img)
        draw.rectangle([200, 150, 400, 250], fill=(225, 163, 71))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def old_node_handler(method, path, body, params, hdrs):
        if path == "/version":
            return _MockResponse(200, {"protocol": 2, "build": "2026-12-14-v2.1", "routes": routes_no_cursor})
        if path == "/active_window":
            return _MockResponse(200, {"title": "Old Node App"})
        if path == "/windows":
            return _MockResponse(200, {"windows": [{"id": "0x1", "title": "Old Node App", "active": True}]})
        if path == "/screen_size":
            return _MockResponse(200, {"width": 1280, "height": 720})
        if path == "/screenshot":
            color = (30, 40, 60) if frame_idx["n"] == 0 else (200, 210, 220)
            return _MockResponse(
                200,
                _png_bytes(color),
                headers={"X-Screen-Width": "1280", "X-Screen-Height": "720"},
            )
        if path == "/click":
            frame_idx["n"] += 1
            # Legacy v2.1 response: NO cursor_x, NO cursor_y, NO cursor
            return _MockResponse(200, {"status": "success", "action": "click", "x": body["x"], "y": body["y"], "verified_change": True})
        return _MockResponse(404, {"detail": "Not Found"})

    feed_events: List[Dict[str, Any]] = []
    sess = _MockSession(old_node_handler)
    remote_gui = _make_remote_agent(sess, on_action_callback=feed_events.append)

    plans = [
        # Step 1: missing coords -> blocked client-side (zero /click HTTP call)
        {"thought": "Click blindly", "action": "click", "args": {}},
        # Step 2: valid coords -> sent to old node; succeeds without cursor_x/cursor_y
        {"thought": "Click Search", "action": "click", "args": {"x": 300, "y": 200}},
        {"thought": "Done", "action": "done", "summary": "Completed on old node"},
    ]
    audit_path = tmp_path / "audit.jsonl"
    agent = UbuntuAutonomousAgent(
        gui_control=remote_gui,
        spatial=_StaticSpatial(),
        planner_fn=lambda ctx: plans[ctx["step"] - 1],
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    res = agent.run_goal("job_old_node", "Click button on Old Node App", max_steps=6)
    assert res["status"] == JobStatus.COMPLETED.value

    # ensure_version_checked called once at start
    assert len([c for c in sess.calls if c[1] == "/version"]) == 1
    assert any(e["action"] == "executor_version" and "executor outdated" in e["detail"].lower() for e in feed_events)

    # Client-side validation prevented empty click from hitting /click
    click_calls = [c for c in sess.calls if c[1] == "/click"]
    assert len(click_calls) == 1
    assert click_calls[0][2]["x"] == 300
    assert click_calls[0][2]["y"] == 200

    # Audit log recorded the executor outdated notice and did not fail step 2 as pointer_mismatch
    audit_lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any("executor outdated" in json.dumps(rec).lower() for rec in audit_lines)
    assert res["steps"][0]["status"] == "error"
    assert res["steps"][1]["status"] == "success"
    assert res["steps"][1]["verification"] != "pointer_mismatch"
