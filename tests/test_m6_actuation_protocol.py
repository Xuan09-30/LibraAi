"""
M2 (`M6_Actuation`) verification tests:
- Smoothstep xdotool trajectory interpolation in ExecutorBackend.move / hover / drag / click
- ExecutorBackend.type_text empty string guard & navigate_browser / launch_app URL navigation
- Executor Server v2 routes: /hover, /double_click, /drag, /browser/navigate, /click move_duration/hover_delay
- inspect.signature compatibility for legacy/minimal ExecutorBackend subclasses
- X-Libra-Job-Id HTTP 409 gate enforcement & RemoteGUIControlAgent error sanitization
- RemoteGUIControlAgent 404 fallback on hover/double_click/open_url + X-Screen-Width/Height header tracking
- GUIControlAgent local signature parity
"""

from __future__ import annotations

import base64
import inspect
import io
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import remote_node.executor_server as es_mod
from remote_node.executor_server import ExecutorBackend, create_app
from tools.gui_control import GUIControlAgent
from tools.remote_gui_control import RemoteGUIControlAgent


TEST_TOKEN = "libra-m6-actuation-secret-2026"
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_TOKEN}"}


class _TestClientAdapter:
    """Routes requests.Session-style full-URL calls onto FastAPI TestClient."""

    def __init__(self, tc: TestClient):
        self._tc = tc

    def request(self, method: str, url: str, **kwargs) -> Any:
        parsed = urlparse(str(url))
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        kwargs.pop("timeout", None)
        return self._tc.request(method, path, **kwargs)


class _LegacyBackend(ExecutorBackend):
    """Subclass overriding click() with the older M1 signature (without move_duration/hover_delay)."""

    def __init__(self):
        super().__init__(display=":1", cdp_port=9222)
        self.calls: List[Dict[str, Any]] = []

    def get_screen_size(self):
        return (1280, 720)

    def get_mouse_position(self):
        return (120, 220)

    def capture_image(self, bbox=None):
        return Image.new("RGB", (640, 360), color=(24, 22, 20))

    def click(self, x=None, y=None, button="left", clicks=1, verify_change=True):
        self.calls.append({"op": "click", "x": x, "y": y, "button": button, "clicks": clicks})
        return {"status": "success", "action": "click", "x": x, "y": y, "clicks": clicks, "screen_changed": True}


class _FullMockBackend(ExecutorBackend):
    """Full Protocol v2 + M2 backend recording smooth actuation parameters."""

    def __init__(self):
        super().__init__(display=":1", cdp_port=9222)
        self.calls: List[Dict[str, Any]] = []

    def get_screen_size(self):
        return (1600, 900)

    def get_mouse_position(self):
        return (200, 150)

    def get_active_window_title(self):
        return "Google Chrome"

    def capture_image(self, bbox=None):
        img = Image.new("RGB", (1600, 900), color=(30, 28, 26))
        if bbox:
            img = img.crop((int(bbox[0]), int(bbox[1]), int(bbox[0] + bbox[2]), int(bbox[1] + bbox[3])))
        return img

    def move(self, x: int, y: int, duration: float = 0.0):
        self.calls.append({"op": "move", "x": x, "y": y, "duration": duration})
        return {"status": "success", "action": "move", "x": x, "y": y, "duration": duration}

    def hover(self, x: int, y: int, duration: float = 0.35, dwell_sec: float = 0.25):
        self.calls.append({"op": "hover", "x": x, "y": y, "duration": duration, "dwell_sec": dwell_sec})
        return {"status": "success", "action": "hover", "x": x, "y": y, "duration": duration, "dwell_sec": dwell_sec}

    def drag(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.3, button: str = "left"):
        self.calls.append({"op": "drag", "x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration": duration, "button": button})
        return {"status": "success", "action": "drag", "x1": x1, "y1": y1, "x2": x2, "y2": y2, "button": button}

    def click(
        self,
        x=None,
        y=None,
        button: str = "left",
        clicks: int = 1,
        verify_change: bool = True,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
    ):
        self.calls.append(
            {
                "op": "click",
                "x": x,
                "y": y,
                "button": button,
                "clicks": clicks,
                "move_duration": move_duration,
                "hover_delay": hover_delay,
            }
        )
        return {
            "status": "success",
            "action": "click",
            "x": x,
            "y": y,
            "button": button,
            "clicks": clicks,
            "move_duration": move_duration,
            "hover_delay": hover_delay,
            "screen_changed": True,
        }

    def navigate_browser(self, url: str):
        self.calls.append({"op": "navigate_browser", "url": url})
        return {"status": "success", "action": "browser_navigate", "url": url, "method": "mock"}


def _make_agent(tc: TestClient) -> RemoteGUIControlAgent:
    return RemoteGUIControlAgent(
        config={"enabled": True, "host": "127.0.0.1", "port": 8790, "token": TEST_TOKEN},
        session=_TestClientAdapter(tc),
    )


def test_smoothstep_xdotool_move_hover_drag_and_empty_type_guard(monkeypatch):
    backend = ExecutorBackend(display=":1", cdp_port=9222)
    monkeypatch.setattr(backend, "_get_pyautogui", lambda: None)
    monkeypatch.setattr(backend, "has_xdotool", lambda: True)
    monkeypatch.setattr(backend, "get_mouse_position", lambda: (100, 100))
    monkeypatch.setattr(backend, "get_screen_size", lambda: (1280, 720))
    monkeypatch.setattr(es_mod.time, "sleep", lambda _sec: None)

    recorded_cmds: List[List[str]] = []

    def fake_run(cmd, env=None, capture_output=True, text=True, timeout=None, check=False):
        recorded_cmds.append(list(cmd))

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(es_mod.subprocess, "run", fake_run)

    # Smooth move generates multiple intermediate mousemove points ending cleanly at (500, 300)
    res_move = backend.move(500, 300, duration=0.4)
    assert res_move["status"] == "success"
    moves = [c for c in recorded_cmds if len(c) >= 4 and c[1] == "mousemove"]
    assert len(moves) >= 6
    assert moves[-1][-2:] == ["500", "300"]
    # Intermediate point strictly lies between start and end
    mid_x = int(moves[len(moves) // 2][-2])
    assert 100 < mid_x < 500

    # Hover moves smoothly and returns hover confirmation
    recorded_cmds.clear()
    res_hover = backend.hover(620, 410, duration=0.3, dwell_sec=0.1)
    assert res_hover["status"] in ("ok", "success")
    assert res_hover["action"] == "hover"
    hover_moves = [c for c in recorded_cmds if len(c) >= 4 and c[1] == "mousemove"]
    assert len(hover_moves) >= 4
    assert hover_moves[-1][-2:] == ["620", "410"]

    # Drag performs mousedown -> smoothstep trajectory -> mouseup
    recorded_cmds.clear()
    res_drag = backend.drag(150, 200, 450, 350, duration=0.25, button="left")
    assert res_drag["status"] == "success"
    flat = [c[1] for c in recorded_cmds if len(c) > 1]
    assert "mousedown" in flat
    assert "mouseup" in flat
    assert flat.index("mousedown") < flat.index("mouseup")

    # Empty type_text guard performs no xdotool subprocess call
    recorded_cmds.clear()
    res_empty = backend.type_text("", interval=0.01)
    assert res_empty["status"] == "success"
    assert res_empty["length"] == 0
    assert recorded_cmds == []


def test_navigate_browser_and_launch_app_with_url_uses_existing_chrome(monkeypatch):
    backend = ExecutorBackend(display=":1", cdp_port=9222)
    monkeypatch.setattr(backend, "get_browser_status", lambda cdp_port=None: {"running": True, "cdp_port": 9222})
    monkeypatch.setattr(backend, "focus_window", lambda title: "Chrome" in title)
    monkeypatch.setattr(es_mod.time, "sleep", lambda _s: None)

    hotkeys: List[List[str]] = []
    clips: List[str] = []
    pressed: List[str] = []
    spawned: List[List[str]] = []

    monkeypatch.setattr(backend, "hotkey", lambda keys: hotkeys.append(list(keys)) or {"status": "success"})
    monkeypatch.setattr(backend, "set_clipboard", lambda text: clips.append(text) or len(text))
    monkeypatch.setattr(backend, "press_key", lambda key: pressed.append(key) or {"status": "success"})

    # Path A: address-bar Ctrl+L fallback when binary isn't invoked
    monkeypatch.setattr(backend, "find_browser_binary", lambda: None)
    nav = backend.navigate_browser("https://www.youtube.com")
    assert nav["status"] == "success"
    assert nav["method"] == "address_bar"
    assert ["ctrl", "l"] in hotkeys
    assert "https://www.youtube.com" in clips
    assert "enter" in pressed

    # Path B: open_tab via Chrome binary + launch_app('chrome', url=...) when Chrome already running
    monkeypatch.setattr(backend, "find_browser_binary", lambda: "/usr/bin/google-chrome")
    monkeypatch.setattr(
        es_mod.subprocess,
        "Popen",
        lambda cmd, **kwargs: spawned.append(list(cmd)) or object(),
    )
    monkeypatch.setattr(
        backend,
        "list_windows",
        lambda: [{"id": "0x02", "title": "Google Chrome", "wm_class": "google-chrome", "pid": 1002}],
    )
    app_res = backend.launch_app("chrome", url="https://youtube.com", focus_if_running=True)
    assert app_res["status"] == "success"
    assert app_res["already_running"] is True
    assert any("https://youtube.com" in cmd for cmd in spawned)


def test_executor_routes_capabilities_gate_and_legacy_signature_safety():
    full_backend = _FullMockBackend()
    app = create_app(token=TEST_TOKEN, backend=full_backend)
    tc = TestClient(app)
    agent = _make_agent(tc)

    caps = agent.get_capabilities(force_refresh=True)
    assert caps.get("hover") is True
    assert caps.get("smooth_move") is True
    assert caps.get("smooth_click") is True
    assert caps.get("drag") is True
    assert caps.get("double_click") is True
    assert caps.get("browser_navigate") is True

    # Capture screenshot tracks X-Screen-Width and X-Screen-Height headers
    shot_img = agent.capture_screenshot(bbox=(10, 20, 320, 240))
    assert shot_img is not None and shot_img.size == (320, 240)
    assert agent._last_screen_size == (1600, 900)

    # Full actuation methods round-trip
    r_hover = agent.hover(310, 420, duration=0.2, dwell_sec=0.1)
    assert r_hover["status"] == "success"
    r_drag = agent.drag(100, 100, 400, 400, duration=0.2, button="left")
    assert r_drag["status"] == "success"
    r_click = agent.click(250, 300, move_duration=0.25, hover_delay=0.05)
    assert r_click["status"] == "success"
    r_dclick = agent.double_click(260, 310, move_duration=0.15, hover_delay=0.05)
    assert r_dclick["status"] == "success"
    r_url = agent.open_url("youtube.com")
    assert r_url["status"] == "success"
    assert r_url["url"] == "https://youtube.com"

    # Check mark helpers
    marks = {1: {"id": 1, "name": "Search box", "center_x": 500, "center_y": 140}}
    r_hm = agent.hover_mark(1, marks, duration=0.2, dwell_sec=0.05)
    assert r_hm["status"] == "success" and r_hm["mark_id"] == 1
    r_cm = agent.click_mark(1, marks, move_duration=0.2, hover_delay=0.05)
    assert r_cm["status"] == "success" and r_cm["mark_id"] == 1

    assert [c["op"] for c in full_backend.calls] == [
        "hover",
        "drag",
        "click",
        "click",
        "navigate_browser",
        "hover",
        "click",
    ]
    assert full_backend.calls[3]["clicks"] == 2
    assert full_backend.calls[2]["move_duration"] == pytest.approx(0.25)

    # Protocol v2 HTTP 409 gate blocks /hover, /double_click, /drag, /browser/navigate and exposes paused_by_gate + token redaction
    sub = tc.post("/tasks/submit", headers=AUTH_HEADERS, json={"title": "Verify M2 409 gate", "goal": "Verify M2 409 gate"})
    assert sub.status_code == 200
    jid = sub.json()["id"]
    agent.set_active_job_id(jid)
    tc.post(f"/tasks/{jid}/pause", headers=AUTH_HEADERS, json={"after_current_step": False})

    for call in (
        lambda: agent.hover(10, 20),
        lambda: agent.double_click(10, 20),
        lambda: agent.drag(10, 20, 30, 40),
        lambda: agent.open_url("https://example.com"),
    ):
        res = call()
        assert res["status"] == "error"
        assert res.get("status_code") == 409
        assert res.get("paused_by_gate") is True
        assert TEST_TOKEN not in res.get("message", "")

    # Legacy backend subclass lacking move_duration/hover_delay on click() still succeeds via inspect.signature safety
    legacy_backend = _LegacyBackend()
    legacy_app = create_app(token=TEST_TOKEN, backend=legacy_backend)
    legacy_agent = _make_agent(TestClient(legacy_app))
    r_leg = legacy_agent.click(44, 55, move_duration=0.3, hover_delay=0.1)
    assert r_leg["status"] == "success"
    r_leg_dc = legacy_agent.double_click(44, 55, move_duration=0.2)
    assert r_leg_dc["status"] == "success"
    assert legacy_backend.calls[1]["clicks"] == 2


def test_remote_gui_control_404_fallbacks_and_local_parity():
    class _FallbackSession:
        def __init__(self):
            self.requests: List[tuple] = []

        def request(self, method: str, url: str, json=None, headers=None, timeout=None):
            path = urlparse(url).path
            self.requests.append((method, path, json))

            class _Resp:
                def __init__(self, status_code: int, payload: Dict[str, Any]):
                    self.status_code = status_code
                    self._payload = payload
                    self.text = str(payload)

                def json(self):
                    return self._payload

            if path in ("/hover", "/double_click", "/browser/navigate"):
                return _Resp(404, {"detail": "Not Found"})
            return _Resp(200, {"status": "success", "path": path})

    sess = _FallbackSession()
    agent = RemoteGUIControlAgent(
        config={"enabled": True, "host": "127.0.0.1", "port": 8790, "token": TEST_TOKEN},
        session=sess,
    )

    h = agent.hover(100, 120, duration=0.05, dwell_sec=0.01)
    assert h["status"] == "success" and h.get("fallback") is True
    assert any(r[1] == "/move" for r in sess.requests)

    dc = agent.double_click(100, 120, move_duration=0.05)
    assert dc["status"] == "success"
    assert any(r[1] == "/click" and (r[2] or {}).get("clicks") == 2 for r in sess.requests)

    nav = agent.open_url("https://www.youtube.com")
    assert nav["status"] == "success" and nav.get("fallback") is True
    assert any(r[1] == "/browser/launch" for r in sess.requests)

    # Local GUIControlAgent parity check
    for fn, expected in (
        (GUIControlAgent.move, "duration"),
        (GUIControlAgent.hover, "dwell_sec"),
        (GUIControlAgent.click, "move_duration"),
        (GUIControlAgent.double_click, "hover_delay"),
        (GUIControlAgent.right_click, "move_duration"),
    ):
        assert expected in inspect.signature(fn).parameters
