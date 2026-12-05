"""
Unit & Integration Tests for Project Libra Part B:
  - remote_node/executor_server.py (FastAPI auth, bounds validation, actions, screenshots, browser launch)
  - tools/remote_gui_control.py (config precedence, factory fallback, HTTP proxy delegation, secret hygiene)
  - core/spatial.py (remote frame grounding & local Gaming Mode isolation)
  - tools/computer_use_agent.py (remote CDP routing, remote browser launch, isolated anti-cheat safe mode, risk gates)
  - web/server.py (/api/remote-executor/status & /api/remote-executor/launch-browser host-only RBAC & secret redaction)
"""

import io
import json
import os
import sys
import types
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.spatial import SpatialGroundingEngine
from core.vram_governor import get_vram_governor
from remote_node.executor_server import ExecutorBackend, create_app as create_executor_app
from tools.computer_use_agent import AutonomousComputerUseAgent
from tools.gui_control import GUIControlAgent
from tools.remote_gui_control import (
    RemoteGUIControlAgent,
    create_gui_control_agent,
    load_remote_executor_config,
)


VALID_TEST_TOKEN = "libra_test_executor_secret_9f8a7b6c5d4e3f2a"


class FakeExecutorBackend(ExecutorBackend):
    """Deterministic in-memory X11 backend for testing executor_server without an X server."""

    def __init__(self, width: int = 1280, height: int = 720):
        super().__init__(display=":1", cdp_port=9222)
        self.width = width
        self.height = height
        self.mouse_pos = (100, 200)
        self.active_window = "Google Chrome - Wikipedia"
        self.browser_running = False
        self.calls: List[Tuple[str, Any]] = []
        self._click_counter = 0

    def get_screen_size(self) -> Tuple[int, int]:
        return self.width, self.height

    def get_mouse_position(self) -> Tuple[int, int]:
        return self.mouse_pos

    def get_active_window_title(self) -> str:
        return self.active_window

    def capture_image(self, bbox: Optional[Tuple[int, int, int, int]] = None) -> Image.Image:
        # Alternate color on each click so perceptual click-diff sees a real screen change
        color = (20, 40, 80) if self._click_counter % 2 == 0 else (200, 220, 240)
        w, h = (bbox[2], bbox[3]) if bbox else (self.width, self.height)
        return Image.new("RGB", (w, h), color=color)

    def move(self, x: int, y: int, duration: float = 0.0) -> Dict[str, Any]:
        cx, cy = self.clamp_coordinates(x, y)
        self.mouse_pos = (cx, cy)
        self.calls.append(("move", (cx, cy, duration)))
        return {"status": "success", "action": "move", "x": cx, "y": cy}

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        clicks: int = 1,
        verify_change: bool = True,
    ) -> Dict[str, Any]:
        cx, cy = (None, None)
        if x is not None and y is not None:
            cx, cy = self.clamp_coordinates(x, y)
            self.mouse_pos = (cx, cy)
        self._click_counter += 1
        self.calls.append(("click", (cx, cy, button, clicks)))
        return {
            "status": "success",
            "action": "click",
            "x": cx,
            "y": cy,
            "button": button,
            "clicks": clicks,
            "verified_change": True if verify_change else False,
            "voice_response": "Clicked.",
        }

    def scroll(self, clicks: int, x: Optional[int] = None, y: Optional[int] = None) -> Dict[str, Any]:
        self.calls.append(("scroll", (clicks, x, y)))
        return {"status": "success", "action": "scroll", "clicks": clicks, "x": x, "y": y}

    def press_key(self, key: str) -> Dict[str, Any]:
        self.calls.append(("press", key))
        return {"status": "success", "action": "press_key", "key": key, "voice_response": f"Pressed {key}."}

    def hotkey(self, keys: List[str]) -> Dict[str, Any]:
        self.calls.append(("hotkey", tuple(keys)))
        return {"status": "success", "action": "hotkey", "keys": keys, "voice_response": f"Executed {'+'.join(keys)}."}

    def type_text(self, text: str, interval: float = 0.01) -> Dict[str, Any]:
        self.calls.append(("type", text))
        return {"status": "success", "action": "type_text", "voice_response": "Typed text."}

    def focus_window(self, title: str) -> bool:
        self.calls.append(("focus", title))
        return "chrome" in title.lower() or "chromium" in title.lower()

    def get_browser_status(self, cdp_port: Optional[int] = None) -> Dict[str, Any]:
        return {
            "running": self.browser_running,
            "cdp_port": int(cdp_port or self.default_cdp_port),
            "tabs_count": 1 if self.browser_running else 0,
        }

    def launch_browser(self, url: Optional[str] = None, cdp_port: Optional[int] = None) -> Dict[str, Any]:
        already = self.browser_running
        self.browser_running = True
        self.calls.append(("launch_browser", (url, cdp_port)))
        return {
            "status": "success",
            "already_running": already,
            "pid": 4242,
            "cdp_port": int(cdp_port or self.default_cdp_port),
        }


class _TestClientRequestsAdapter:
    """Bridges Starlette TestClient to RemoteGUIControlAgent's `requests.Session.request()` interface."""

    def __init__(self, test_client: TestClient):
        self._client = test_client

    def request(self, method: str, url: str, json=None, params=None, headers=None, timeout=None):
        # Strip scheme://host:port so TestClient receives relative path
        path = "/" + url.split("://", 1)[1].split("/", 1)[1]
        return self._client.request(method=method, url=path, json=json, params=params, headers=headers)


# ---------------------------------------------------------------------------
# 1. Remote Executor Server Security & Endpoints
# ---------------------------------------------------------------------------

def test_executor_server_rejects_unconfigured_or_weak_token():
    for bad_token in ("", "short", "YOUR_REMOTE_EXECUTOR_TOKEN", "CHANGE_ME"):
        app = create_executor_app(token=bad_token, backend=FakeExecutorBackend())
        client = TestClient(app)
        resp = client.get("/health", headers={"Authorization": f"Bearer {bad_token or 'anything'}"})
        assert resp.status_code == 503


def test_executor_server_auth_enforcement():
    app = create_executor_app(token=VALID_TEST_TOKEN, backend=FakeExecutorBackend())
    client = TestClient(app)

    # Missing header -> 401
    assert client.get("/health").status_code == 401
    # Wrong Bearer token -> 401
    assert client.get("/health", headers={"Authorization": "Bearer wrong_secret_token_123456"}).status_code == 401
    # Valid Bearer token -> 200
    ok_bearer = client.get("/health", headers={"Authorization": f"Bearer {VALID_TEST_TOKEN}"})
    assert ok_bearer.status_code == 200
    assert ok_bearer.json()["status"] == "ok"
    # Valid X-Executor-Token header -> 200
    ok_header = client.get("/screen_size", headers={"X-Executor-Token": VALID_TEST_TOKEN})
    assert ok_header.status_code == 200
    assert ok_header.json()["width"] == 1280
    assert ok_header.json()["height"] == 720


def test_executor_server_validation_and_screenshot_endpoints():
    backend = FakeExecutorBackend(width=1280, height=720)
    app = create_executor_app(token=VALID_TEST_TOKEN, backend=backend)
    client = TestClient(app)
    hdrs = {"Authorization": f"Bearer {VALID_TEST_TOKEN}"}

    # Screenshot PNG with max_width downscale
    r_png = client.get("/screenshot?fmt=png&max_width=640", headers=hdrs)
    assert r_png.status_code == 200
    assert r_png.headers["content-type"] == "image/png"
    assert r_png.headers["x-screen-width"] == "1280"
    assert r_png.headers["x-screen-height"] == "720"
    decoded = Image.open(io.BytesIO(r_png.content))
    assert decoded.size == (640, 360)

    # Screenshot JPEG
    r_jpg = client.get("/screenshot?fmt=jpeg&quality=70", headers=hdrs)
    assert r_jpg.status_code == 200
    assert r_jpg.headers["content-type"] == "image/jpeg"

    # Reject invalid button, invalid key injection, and non-http browser URL
    assert client.post("/click", json={"x": 10, "y": 10, "button": "side4"}, headers=hdrs).status_code == 422
    assert client.post("/press", json={"key": "enter; rm -rf /"}, headers=hdrs).status_code == 422
    assert client.post("/browser/launch", json={"url": "file:///etc/passwd"}, headers=hdrs).status_code == 422

    # Valid actions succeed and clamp out-of-range coordinates safely
    r_click = client.post("/click", json={"x": 9999, "y": 9999, "button": "left"}, headers=hdrs)
    assert r_click.status_code == 200
    assert r_click.json()["x"] == 1279
    assert r_click.json()["y"] == 719
    assert r_click.json()["verified_change"] is True


# ---------------------------------------------------------------------------
# 2. Config Precedence, Factory Backward Compatibility & Proxy Round-Trip
# ---------------------------------------------------------------------------

def test_config_loading_and_factory_defaults(tmp_path, monkeypatch):
    # Clear env overrides
    for k in list(os.environ.keys()):
        if k.startswith("LIBRA_REMOTE_EXECUTOR_"):
            monkeypatch.delenv(k, raising=False)

    # Base config.json has enabled=false
    (tmp_path / "config.json").write_text(
        json.dumps({"remote_executor": {"enabled": False, "host": "100.87.162.69", "port": 8790, "token": "YOUR_REMOTE_EXECUTOR_TOKEN"}}),
        encoding="utf-8",
    )
    cfg_default = load_remote_executor_config(project_root=str(tmp_path))
    assert cfg_default["enabled"] is False
    agent_default = create_gui_control_agent(project_root=str(tmp_path))
    assert isinstance(agent_default, GUIControlAgent)
    assert getattr(agent_default, "is_remote", False) is False

    # config.local.json overrides enabled=true + real token
    (tmp_path / "config.local.json").write_text(
        json.dumps({"remote_executor": {"enabled": True, "host": "100.87.162.69", "token": VALID_TEST_TOKEN}}),
        encoding="utf-8",
    )
    agent_remote = create_gui_control_agent(project_root=str(tmp_path))
    assert isinstance(agent_remote, RemoteGUIControlAgent)
    assert agent_remote.is_remote is True
    assert agent_remote.cdp_url == "http://100.87.162.69:9222"
    assert "100.87.162.69:6080/vnc.html" in agent_remote.get_novnc_url()


def test_remote_gui_control_end_to_end_proxy_and_no_secret_leak():
    backend = FakeExecutorBackend()
    app = create_executor_app(token=VALID_TEST_TOKEN, backend=backend)
    adapter = _TestClientRequestsAdapter(TestClient(app))

    remote_gui = RemoteGUIControlAgent(
        config={
            "enabled": True,
            "host": "100.87.162.69",
            "port": 8790,
            "novnc_port": 6080,
            "cdp_port": 9222,
            "token": VALID_TEST_TOKEN,
        },
        session=adapter,
    )

    assert remote_gui.is_available() is True
    assert remote_gui.get_screen_size() == (1280, 720)
    assert remote_gui.focus_window_by_title("Google Chrome") is True
    assert remote_gui.focus_window_by_title("Notepad") is False

    click_res = remote_gui.click(320, 240, dry_run=False)
    assert click_res["status"] == "success"
    assert click_res["remote"] is True
    assert click_res["verified_change"] is True

    assert remote_gui.hotkey("ctrl", "l", dry_run=False)["status"] == "success"
    assert remote_gui.type_text("wikipedia.org", dry_run=False)["status"] == "success"
    assert remote_gui.press_key("enter", dry_run=False)["status"] == "success"
    assert remote_gui.get_active_window_title() == "Google Chrome - Wikipedia"

    # Screenshot capture returns a real PIL image
    img = remote_gui.capture_screenshot()
    assert img is not None
    assert img.size == (1280, 720)

    # Browser launch delegates cleanly
    b_res = remote_gui.launch_remote_browser(url="https://wikipedia.org")
    assert b_res["status"] == "success"
    assert backend.browser_running is True

    # Public status MUST NEVER leak the secret token
    pub = remote_gui.get_public_status(check_health=True)
    assert pub["healthy"] is True
    assert pub["token_configured"] is True
    assert VALID_TEST_TOKEN not in json.dumps(pub)


# ---------------------------------------------------------------------------
# 3. Spatial Grounding & Computer-Use Agent Isolation During Gaming Mode
# ---------------------------------------------------------------------------

def test_spatial_remote_frame_provider_works_during_local_gaming_mode(monkeypatch):
    gov = get_vram_governor()
    monkeypatch.setattr(gov, "is_gaming_lite_mode", lambda: True)

    # Local SpatialGroundingEngine remains completely quiet during Gaming Mode
    local_spatial = SpatialGroundingEngine()
    assert local_spatial.grab_fast_frame() is None
    assert local_spatial.detect_ui_elements() == []

    # Remote SpatialGroundingEngine pulls Ubuntu frame safely even during Windows Gaming Mode
    sample_remote_img = Image.new("RGB", (1280, 720), color=(15, 25, 45))
    remote_spatial = SpatialGroundingEngine(remote_frame_provider=lambda: sample_remote_img)
    frame = remote_spatial.grab_fast_frame()
    assert frame is sample_remote_img


def test_computer_use_agent_remote_isolation_and_risk_gates(monkeypatch):
    gov = get_vram_governor()
    monkeypatch.setattr(gov, "is_gaming_lite_mode", lambda: True)

    backend = FakeExecutorBackend()
    # Make focus_window return False initially so Step 1 triggers launch_remote_browser
    backend.focus_window = lambda title: False
    app = create_executor_app(token=VALID_TEST_TOKEN, backend=backend)
    remote_gui = RemoteGUIControlAgent(
        config={"enabled": True, "host": "100.87.162.69", "port": 8790, "cdp_port": 9222, "token": VALID_TEST_TOKEN},
        session=_TestClientRequestsAdapter(TestClient(app)),
    )

    windows_chrome_mgr = MagicMock()
    agent = AutonomousComputerUseAgent(
        gui_control=remote_gui,
        spatial=SpatialGroundingEngine(remote_frame_provider=remote_gui.capture_screenshot),
        chrome_mgr=windows_chrome_mgr,
    )

    # 1. Local Windows Gaming Mode does NOT abort isolated remote Ubuntu automation
    assert agent.is_game_mode_active() is False
    res = agent.execute_task(
        "Open chrome and then wikipedia.org, search for python",
        dry_run=False,
        post_condition={"expected_title": "wikipedia"},
    )
    assert res["status"] == "success"
    # Remote browser was launched, local Windows chrome_mgr was NEVER touched
    assert backend.browser_running is True
    windows_chrome_mgr.launch_chrome.assert_not_called()

    # 2. Risk gates & domain allowlist STILL apply to remote executor
    risky_domain = agent.execute_task("Open chrome and then evil-untrusted-site.xyz, search for test", dry_run=False)
    assert risky_domain["status"] == "confirmation_required"
    assert risky_domain["risk_category"] == "unallowed_domain"

    risky_terminal = agent.check_action_risk("hotkey", keys=["win", "r"])
    assert risky_terminal["status"] == "confirmation_required"

    # 3. Local (non-remote) agent STILL pauses for anti-cheat during Gaming Mode
    local_agent = AutonomousComputerUseAgent(gui_control=GUIControlAgent(), spatial=None)
    local_res = local_agent.execute_task("Open chrome and then wikipedia.org, search for python", dry_run=False)
    assert local_res["status"] == "paused_for_anticheat"


# ---------------------------------------------------------------------------
# 4. Web UI Host-Only RBAC & Secret Redaction on /api/remote-executor/*
# ---------------------------------------------------------------------------

def test_web_api_remote_executor_host_only_rbac_and_no_token_leak(monkeypatch, tmp_path):
    # Stub optional desktop/audio/DS packages if absent in headless CI/devbox environments
    optional_mods = (
        "soundfile", "scipy", "scipy.signal", "numpy", "pytz", "ollama",
        "trafilatura", "dateparser", "keyring", "duckduckgo_search", "flashrank",
        "spotipy", "sqlite_vec", "ddgs", "bs4", "yaml", "pandas",
        "matplotlib", "matplotlib.pyplot", "seaborn",
        "watchdog", "watchdog.events", "watchdog.observers",
    )
    for mod_name in optional_mods:
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ImportError:
                monkeypatch.setitem(sys.modules, mod_name, types.ModuleType(mod_name))

    if not hasattr(sys.modules["numpy"], "ndarray"):
        sys.modules["numpy"].ndarray = list
        sys.modules["numpy"].float32 = float
        sys.modules["numpy"].int16 = int
    if not hasattr(sys.modules["bs4"], "BeautifulSoup"):
        sys.modules["bs4"].BeautifulSoup = object
    if not hasattr(sys.modules["ddgs"], "DDGS"):
        sys.modules["ddgs"].DDGS = object
    if not hasattr(sys.modules["pandas"], "DataFrame"):
        sys.modules["pandas"].DataFrame = object
    if not hasattr(sys.modules["matplotlib"], "use"):
        sys.modules["matplotlib"].use = lambda *a, **kw: None
    if not hasattr(sys.modules["watchdog.events"], "FileSystemEventHandler"):
        sys.modules["watchdog.events"].FileSystemEventHandler = object
        sys.modules["watchdog.events"].FileSystemEvent = object
    if not hasattr(sys.modules["watchdog.observers"], "Observer"):
        sys.modules["watchdog.observers"].Observer = object

    from web.server import create_app as create_web_app

    backend = FakeExecutorBackend()
    exec_app = create_executor_app(token=VALID_TEST_TOKEN, backend=backend)
    remote_gui = RemoteGUIControlAgent(
        config={
            "enabled": True,
            "host": "100.87.162.69",
            "port": 8790,
            "novnc_port": 6080,
            "cdp_port": 9222,
            "token": VALID_TEST_TOKEN,
        },
        session=_TestClientRequestsAdapter(TestClient(exec_app)),
    )

    dummy_memory = MagicMock()
    dummy_memory.verify_guest_token.return_value = {"label": "GuestTester", "email": "guest@example.com", "role": "guest"}
    dummy_memory.get_session_token_info.return_value = None

    dummy_llm = MagicMock()
    dummy_llm.gui_control = remote_gui
    dummy_llm.memory = dummy_memory
    dummy_hub = MagicMock()
    dummy_hub.llm = dummy_llm

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": "host@example.com",
                "access_token": "host_master_token_1234567890",
            },
            "remote_executor": {
                "enabled": True,
                "host": "100.87.162.69",
                "port": 8790,
                "novnc_port": 6080,
                "cdp_port": 9222,
                "token": VALID_TEST_TOKEN,
            },
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("LIBRA_REMOTE_EXECUTOR_ENABLED", "true")
    monkeypatch.setenv("LIBRA_REMOTE_EXECUTOR_HOST", "100.87.162.69")
    monkeypatch.setenv("LIBRA_REMOTE_EXECUTOR_TOKEN", VALID_TEST_TOKEN)

    web_app = create_web_app(hub=dummy_hub, config_path=str(cfg_file))
    client = TestClient(web_app)

    # Guest token MUST get 403 Forbidden on both endpoints
    r_guest_status = client.get("/api/remote-executor/status", headers={"Authorization": "Bearer guest_tok_123"})
    assert r_guest_status.status_code == 403
    r_guest_launch = client.post("/api/remote-executor/launch-browser", headers={"Authorization": "Bearer guest_tok_123"})
    assert r_guest_launch.status_code == 403

    # Host token gets 200 OK with sanitized status and ZERO token leakage
    r_host_status = client.get("/api/remote-executor/status", headers={"Authorization": "Bearer host_master_token_1234567890"})
    assert r_host_status.status_code == 200
    body = r_host_status.json()
    assert body["enabled"] is True
    assert body["healthy"] is True
    assert body["active_on_runtime"] is True
    assert "100.87.162.69:6080/vnc.html" in body["novnc_url"]
    assert VALID_TEST_TOKEN not in json.dumps(body)

    # Host can launch remote browser via API
    r_host_launch = client.post(
        "/api/remote-executor/launch-browser",
        json={"url": "https://wikipedia.org"},
        headers={"Authorization": "Bearer host_master_token_1234567890"},
    )
    assert r_host_launch.status_code == 200
    assert r_host_launch.json()["status"] == "success"
