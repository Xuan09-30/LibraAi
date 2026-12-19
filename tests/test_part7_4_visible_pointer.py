"""
Part 7.4 Acceptance & Regression Tests for Visible Remote Pointer:
  1. `GET /screenshot?cursor=1` (and `include_cursor=true`) draws a compact crosshair
     at `get_mouse_position()` coordinates, while default `GET /screenshot` and
     `cursor=0` leave frame pixels unaltered.
  2. Crosshair pixel delta on a 1280x720 frame across cursor-only moves stays below
     `compute_screen_diff`'s 0.025 tile threshold (`changed == False`, `max_tile_diff < 0.025`).
  3. Cursor flag propagation:
     - `RemoteGUIControlAgent.capture_screenshot(include_cursor=True)` passes `cursor=1`
       (and omits `cursor` when `False`).
     - `RemoteNodeController.fetch_snapshot_bytes_sync()` passes `cursor=1`.
     - `UbuntuAutonomousAgent._observe()` and `_capture_settled()` pass
       `include_cursor=True` when supported, while staying compatible with 0-arg
       `capture_screenshot()`.
  4. `build_novnc_url()` includes `show_dot=true` for both `view_only=False` and `True`.
  5. `build_novnc_view_only_js(True)` does NOT hardcode `cursor:default` on
     `#libra-view-only-shield`, sets `showDotCursor = true`, mirrors canvas
     `style.cursor` via `MutationObserver`, blocks pointer/keyboard events, and
     preserves z-index `99999` on interactive noVNC dialogs; `False` hides/removes
     the shield.
  6. `docs/UBUNTU_EXECUTOR_DEPLOY.md` documents `x11vnc -cursor most` and `xdotool`
     cursor verification/test commands.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.spatial import compute_screen_diff
from remote_node.executor_server import ExecutorBackend, create_app
from tools.remote_gui_control import RemoteGUIControlAgent, build_novnc_url
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from ui.services.remote_node_controller import RemoteNodeController
from ui.views.ubuntu_live_view import apply_novnc_view_only_js, build_novnc_view_only_js


TEST_TOKEN = "libra_part7_4_test_secret_token_0123456789"
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_TOKEN}"}


class _FakeScreenshotBackend(ExecutorBackend):
    """Deterministic in-memory X11 backend with controllable cursor position."""

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        *,
        mouse_pos: Tuple[int, int] = (420, 310),
    ):
        super().__init__(display=":1", cdp_port=9222)
        self.width = width
        self.height = height
        self.mouse_pos = mouse_pos
        self.mouse_pos_reads = 0

    def get_screen_size(self) -> Tuple[int, int]:
        return self.width, self.height

    def get_mouse_position(self) -> Tuple[int, int]:
        self.mouse_pos_reads += 1
        return self.mouse_pos

    def capture_image(self, bbox: Optional[Tuple[int, int, int, int]] = None) -> Image.Image:
        img = Image.new("RGB", (self.width, self.height), color=(28, 34, 46))
        draw = ImageDraw.Draw(img)
        draw.rectangle([760, 360, 1140, 620], fill=(236, 239, 244), outline=(180, 190, 205), width=2)
        draw.rectangle([80, 70, 520, 140], fill=(55, 72, 102))
        if bbox is not None:
            bx, by, bw, bh = bbox
            img = img.crop((bx, by, bx + bw, by + bh))
        return img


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


class _RecordingSession:
    def __init__(self, png_bytes: bytes):
        self._png_bytes = png_bytes
        self.calls: List[Tuple[str, str, Dict[str, Any]]] = []

    def request(self, method: str, url: str, params=None, headers=None, timeout=None, **kwargs):
        parsed = urlparse(str(url))
        self.calls.append((method.upper(), parsed.path or "/", dict(params or {})))

        class _Resp:
            status_code = 200
            content = self._png_bytes
            headers = {"X-Screen-Width": "1280", "X-Screen-Height": "720"}

        return _Resp()


def _make_png_bytes(width: int = 320, height: int = 180, color=(40, 50, 70)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _diff_coords(img_a: Image.Image, img_b: Image.Image) -> List[Tuple[int, int]]:
    assert img_a.size == img_b.size
    w, h = img_a.size
    pa = img_a.load()
    pb = img_b.load()
    return [(x, y) for y in range(h) for x in range(w) if pa[x, y] != pb[x, y]]


# ---------------------------------------------------------------------------
# 1. Server GET /screenshot cursor crosshair overlay
# ---------------------------------------------------------------------------


def test_screenshot_default_and_cursor_zero_leave_pixels_unaltered():
    backend = _FakeScreenshotBackend(mouse_pos=(420, 310))
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)
    expected_img = backend.capture_image()

    for query in ("fmt=png", "fmt=png&cursor=0", "fmt=png&include_cursor=false"):
        resp = tc.get(f"/screenshot?{query}", headers=AUTH_HEADERS)
        assert resp.status_code == 200
        got = Image.open(io.BytesIO(resp.content)).convert("RGB")
        assert _diff_coords(expected_img, got) == []


@pytest.mark.parametrize("query_flag", ["cursor=1", "include_cursor=true"])
def test_screenshot_cursor_flag_draws_compact_crosshair_at_mouse_position(query_flag):
    cx, cy = 420, 310
    backend = _FakeScreenshotBackend(mouse_pos=(cx, cy))
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    clean_img = backend.capture_image()
    resp = tc.get(f"/screenshot?fmt=png&{query_flag}", headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert backend.mouse_pos_reads >= 1

    overlay_img = Image.open(io.BytesIO(resp.content)).convert("RGB")
    changed = _diff_coords(clean_img, overlay_img)
    assert len(changed) > 0
    # Crosshair stays compact around (cx, cy) and leaves distant pixels untouched
    assert all(abs(px - cx) <= 10 and abs(py - cy) <= 10 for px, py in changed)
    assert overlay_img.getpixel((40, 40)) == clean_img.getpixel((40, 40))


def test_screenshot_cursor_overlay_translates_bbox_and_ignores_out_of_bounds():
    backend = _FakeScreenshotBackend(mouse_pos=(320, 260))
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    bbox = (200, 150, 400, 300)
    clean_crop = backend.capture_image(bbox=bbox)

    # Inside bbox -> translated to (120, 110)
    r_in = tc.get("/screenshot?fmt=png&cursor=1&x=200&y=150&w=400&h=300", headers=AUTH_HEADERS)
    assert r_in.status_code == 200
    in_img = Image.open(io.BytesIO(r_in.content)).convert("RGB")
    changed = _diff_coords(clean_crop, in_img)
    assert len(changed) > 0
    assert all(abs(px - 120) <= 10 and abs(py - 110) <= 10 for px, py in changed)

    # Outside bbox -> succeeds with unaltered crop
    backend.mouse_pos = (40, 40)
    r_out = tc.get("/screenshot?fmt=png&cursor=1&x=200&y=150&w=400&h=300", headers=AUTH_HEADERS)
    assert r_out.status_code == 200
    out_img = Image.open(io.BytesIO(r_out.content)).convert("RGB")
    assert _diff_coords(clean_crop, out_img) == []


# ---------------------------------------------------------------------------
# 2. 1280x720 Crosshair Pixel Delta vs compute_screen_diff (0.025 threshold)
# ---------------------------------------------------------------------------


def test_crosshair_at_two_positions_stays_below_compute_screen_diff_threshold():
    backend = _FakeScreenshotBackend(width=1280, height=720, mouse_pos=(300, 240))
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    r_clean = tc.get("/screenshot?fmt=png", headers=AUTH_HEADERS)
    r_pos1 = tc.get("/screenshot?fmt=png&cursor=1", headers=AUTH_HEADERS)

    backend.mouse_pos = (920, 480)  # Inside light UI card
    r_pos2 = tc.get("/screenshot?fmt=png&cursor=1", headers=AUTH_HEADERS)

    img_clean = Image.open(io.BytesIO(r_clean.content)).convert("RGB")
    img_pos1 = Image.open(io.BytesIO(r_pos1.content)).convert("RGB")
    img_pos2 = Image.open(io.BytesIO(r_pos2.content)).convert("RGB")

    diff_move = compute_screen_diff(img_pos1, img_pos2)
    assert diff_move["changed"] is False
    assert diff_move["max_tile_diff"] < 0.025

    diff_clean = compute_screen_diff(img_clean, img_pos1)
    assert diff_clean["changed"] is False
    assert diff_clean["max_tile_diff"] < 0.025


# ---------------------------------------------------------------------------
# 3. Client, Controller & Autonomous Agent Cursor Flag Propagation
# ---------------------------------------------------------------------------


def test_remote_gui_control_capture_screenshot_passes_and_omits_cursor_param():
    sess = _RecordingSession(_make_png_bytes())
    agent = RemoteGUIControlAgent(
        config={
            "enabled": True,
            "host": "100.64.0.10",
            "port": 8790,
            "novnc_port": 6080,
            "token": TEST_TOKEN,
        },
        session=sess,
    )

    img_default = agent.capture_screenshot()
    assert img_default is not None
    assert "cursor" not in sess.calls[-1][2]

    img_false = agent.capture_screenshot(include_cursor=False)
    assert img_false is not None
    assert "cursor" not in sess.calls[-1][2]

    img_true = agent.capture_screenshot(include_cursor=True)
    assert img_true is not None
    assert str(sess.calls[-1][2].get("cursor")) == "1"


def test_remote_gui_control_capture_screenshot_include_cursor_end_to_end():
    backend = _FakeScreenshotBackend(mouse_pos=(250, 180))
    app = create_app(token=TEST_TOKEN, backend=backend)
    adapter = _TestClientAdapter(TestClient(app))
    agent = RemoteGUIControlAgent(
        config={
            "enabled": True,
            "host": "100.64.0.10",
            "port": 8790,
            "token": TEST_TOKEN,
        },
        session=adapter,
    )

    clean = agent.capture_screenshot(include_cursor=False)
    with_cursor = agent.capture_screenshot(include_cursor=True)
    assert clean is not None and with_cursor is not None
    changed = _diff_coords(clean, with_cursor)
    assert len(changed) > 0
    assert all(abs(px - 250) <= 10 and abs(py - 180) <= 10 for px, py in changed)


def test_remote_node_controller_fetch_snapshot_passes_cursor_1(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.local.json"
    cfg_path.write_text(
        json.dumps({
            "remote_executor": {
                "enabled": True,
                "host": "100.64.0.10",
                "port": 8790,
                "novnc_port": 6080,
                "token": TEST_TOKEN,
            }
        }),
        encoding="utf-8",
    )
    ctrl = RemoteNodeController(project_root=str(tmp_path), auto_poll=False)

    captured: List[Dict[str, Any]] = []

    def _fake_get(url, params=None, headers=None, timeout=None, **kwargs):
        captured.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})

        class _JpegResp:
            status_code = 200
            content = b"\xff\xd8\xff\xe0FAKE_JPEG"

        return _JpegResp()

    monkeypatch.setattr("ui.services.remote_node_controller.requests.get", _fake_get)
    try:
        raw = ctrl.fetch_snapshot_bytes_sync(quality=80, max_width=1280)
        assert raw == b"\xff\xd8\xff\xe0FAKE_JPEG"
        assert len(captured) == 1
        assert captured[0]["url"].endswith("/screenshot")
        assert captured[0]["params"].get("fmt") == "jpeg"
        assert str(captured[0]["params"].get("cursor")) == "1"
    finally:
        ctrl.stop()


def test_autonomous_agent_observe_and_capture_settled_cursor_flag_and_zero_arg_compat(tmp_path):
    frame = Image.new("RGB", (640, 360), color=(30, 40, 60))

    class _CursorAwareGUI:
        is_remote = True

        def __init__(self):
            self.calls: List[Dict[str, Any]] = []

        def get_active_window_title(self) -> str:
            return "Test Window"

        def list_windows(self) -> List[Dict[str, Any]]:
            return []

        def capture_screenshot(self, include_cursor: bool = False):
            self.calls.append({"include_cursor": include_cursor})
            return frame

    gui_aware = _CursorAwareGUI()
    agent_aware = UbuntuAutonomousAgent(
        gui_control=gui_aware,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_aware.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    obs_aware = agent_aware._observe()
    assert obs_aware["screenshot"] is frame
    assert gui_aware.calls[-1]["include_cursor"] is True

    settled_aware = agent_aware._capture_settled(timeout=0.05, interval=0.01)
    assert settled_aware is frame
    assert all(c["include_cursor"] is True for c in gui_aware.calls)

    class _LegacyZeroArgGUI:
        is_remote = True

        def __init__(self):
            self.call_count = 0

        def get_active_window_title(self) -> str:
            return "Legacy Window"

        def list_windows(self) -> List[Dict[str, Any]]:
            return []

        def capture_screenshot(self):
            self.call_count += 1
            return frame

    gui_legacy = _LegacyZeroArgGUI()
    agent_legacy = UbuntuAutonomousAgent(
        gui_control=gui_legacy,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_legacy.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    obs_legacy = agent_legacy._observe()
    assert obs_legacy["screenshot"] is frame
    settled_legacy = agent_legacy._capture_settled(timeout=0.05, interval=0.01)
    assert settled_legacy is frame
    assert gui_legacy.call_count >= 2


# ---------------------------------------------------------------------------
# 4. build_novnc_url() show_dot=true
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("view_only", [False, True])
def test_build_novnc_url_includes_show_dot_true(view_only):
    cfg = {
        "scheme": "http",
        "host": "100.64.0.42",
        "novnc_port": 6080,
        "token": TEST_TOKEN,
    }
    url = build_novnc_url(cfg, view_only=view_only)
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)

    assert parsed.scheme == "http"
    assert parsed.netloc == "100.64.0.42:6080"
    assert parsed.path == "/vnc.html"
    assert qs.get("autoconnect") == ["true"]
    assert qs.get("resize") == ["scale"]
    assert qs.get("show_dot") == ["true"]
    if view_only:
        assert qs.get("view_only") == ["true"]
    else:
        assert "view_only" not in qs


def test_agent_and_controller_novnc_urls_include_show_dot_true(tmp_path):
    cfg = {
        "enabled": True,
        "host": "100.64.0.42",
        "port": 8790,
        "novnc_port": 6080,
        "token": TEST_TOKEN,
    }
    agent = RemoteGUIControlAgent(config=cfg)
    assert parse_qs(urlparse(agent.get_novnc_url(view_only=False)).query).get("show_dot") == ["true"]
    assert parse_qs(urlparse(agent.get_novnc_url(view_only=True)).query).get("show_dot") == ["true"]

    (tmp_path / "config.local.json").write_text(json.dumps({"remote_executor": cfg}), encoding="utf-8")
    ctrl = RemoteNodeController(project_root=str(tmp_path), auto_poll=False)
    try:
        assert parse_qs(urlparse(ctrl.get_novnc_url(view_only=False)).query).get("show_dot") == ["true"]
        assert parse_qs(urlparse(ctrl.get_novnc_url(view_only=True)).query).get("show_dot") == ["true"]
    finally:
        ctrl.stop()


# ---------------------------------------------------------------------------
# 5. View-Only Shield JS Cursor Visibility & Input Blocking
# ---------------------------------------------------------------------------


def test_build_novnc_view_only_js_preserves_cursor_mirrors_canvas_and_blocks_input():
    js_on = build_novnc_view_only_js(True)

    # Must NOT hardcode cursor:default on the shield
    assert "cursor:default" not in js_on.replace(" ", "").lower()
    assert not re.search(r"shield\.style\.cursor\s*=\s*['\"]default['\"]", js_on)

    # Enables showDotCursor
    assert "showDotCursor" in js_on
    assert re.search(r"showDotCursor\s*=\s*true", js_on)

    # Mirrors canvas style.cursor via MutationObserver onto shield
    assert "libra-view-only-shield" in js_on
    assert "MutationObserver" in js_on
    assert "canvas" in js_on
    assert "style.cursor" in js_on

    # Blocks pointer & keyboard input events
    for ev_name in ("mousedown", "keydown", "mouseup", "click"):
        assert ev_name in js_on
    assert "stopPropagation" in js_on
    assert "preventDefault" in js_on

    # Preserves interactive z-index (99999) on noVNC auth/control dialogs
    for dlg_id in ("noVNC_credentials_dlg", "noVNC_connect_dlg", "noVNC_control_bar_anchor"):
        assert dlg_id in js_on
    assert "99999" in js_on

    # View-Only False removes/hides the shield
    js_off = build_novnc_view_only_js(False)
    assert "libra-view-only-shield" in js_off
    assert re.search(r"(?:vo\s*=\s*false|viewOnly\s*=\s*false)", js_off)
    assert ("display = 'none'" in js_off) or ('display = "none"' in js_off) or ("remove" in js_off)


def test_apply_novnc_view_only_js_executes_without_set_url():
    class _FakePage:
        def __init__(self):
            self.scripts: List[str] = []

        def runJavaScript(self, script: str):
            self.scripts.append(script)

    class _FakeWebView:
        def __init__(self):
            self._pg = _FakePage()

        def page(self):
            return self._pg

    wv = _FakeWebView()
    assert apply_novnc_view_only_js(wv, True) is True
    assert apply_novnc_view_only_js(wv, False) is True
    assert len(wv.page().scripts) == 2
    assert "showDotCursor" in wv.page().scripts[0]
    assert "cursor:default" not in wv.page().scripts[0].replace(" ", "").lower()


# ---------------------------------------------------------------------------
# 6. Deploy Docs: x11vnc -cursor most & xdotool Commands
# ---------------------------------------------------------------------------


def test_deploy_docs_document_vnc_cursor_shapes_and_xdotool_commands():
    doc_path = os.path.join(PROJECT_ROOT, "docs", "UBUNTU_EXECUTOR_DEPLOY.md")
    with open(doc_path, "r", encoding="utf-8") as f:
        text = f.read()

    assert "x11vnc" in text
    assert "-cursor most" in text
    assert "xdotool getmouselocation" in text
    assert "xdotool mousemove" in text
    assert "novnc" in text.lower()
