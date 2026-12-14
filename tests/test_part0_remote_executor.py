"""
Part 0.3 Unit & Acceptance Tests for Remote Executor 404 Fix, /version Contract,
XFCE App Launch, UI Status/Feed Diagnostics, and `scripts/check_ubuntu_executor.py`.

All tests run purely against mocked HTTP sessions / FastAPI TestClient and temporary
paths — never calling the live Ubuntu node or touching `config.local.json` or
`logs/ubuntu_agent_audit.jsonl`.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QApplication, QWidget

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import remote_node.executor_server as es_mod
from core.remote_task_client import RemoteTaskClient
from remote_node.executor_server import ExecutorBackend, create_app
from scripts import check_ubuntu_executor
from tools.remote_gui_control import (
    REQUIRED_EXECUTOR_ROUTES,
    RemoteGUIControlAgent,
    check_node_routes,
)
from ui.services.remote_node_controller import RemoteNodeController
from ui.views.ubuntu_live_view import UbuntuLiveView


TEST_TOKEN = "libra_part0_test_secret_token_9876543210"


@pytest.fixture(scope="module")
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def _clean_remote_env(monkeypatch):
    for k in list(os.environ.keys()):
        if k.startswith("LIBRA_REMOTE_EXECUTOR_"):
            monkeypatch.delenv(k, raising=False)


class _FakeWebPage:
    def __init__(self):
        self.bg_colors = []
        self.js_calls: List[str] = []

    def setBackgroundColor(self, color):
        self.bg_colors.append(color)

    def runJavaScript(self, script: str):
        self.js_calls.append(script)


class _FakeWebEngineView(QWidget):
    loadFinished = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._page = _FakeWebPage()
        self.urls_loaded: List[str] = []

    def page(self):
        return self._page

    def setUrl(self, qurl):
        self.urls_loaded.append(qurl.toString())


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
    def __init__(self, status_code: int, payload: Any, text: Optional[str] = None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)

    def json(self):
        return self._payload


class _MockSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls: List[Tuple[str, str, Any, Dict[str, Any]]] = []

    def request(self, method: str, url: str, json=None, headers=None, timeout=None, **kwargs):
        parsed = urlparse(str(url))
        path = parsed.path or "/"
        self.calls.append((method.upper(), path, json, dict(headers or {})))
        return self._handler(method.upper(), path, json, headers or {})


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


def _make_configured_controller(tmp_path, *, task_client: Optional[RemoteTaskClient] = None) -> RemoteNodeController:
    cfg_path = tmp_path / "config.local.json"
    cfg_path.write_text(
        json.dumps({
            "remote_executor": {
                "enabled": True,
                "host": "100.64.0.42",
                "port": 8790,
                "novnc_port": 6080,
                "cdp_port": 9222,
                "token": TEST_TOKEN,
            }
        }),
        encoding="utf-8",
    )
    return RemoteNodeController(project_root=str(tmp_path), task_client=task_client, auto_poll=False)


# ---------------------------------------------------------------------------
# (a) Route Missing (Legacy v1 server without /apps/launch & /version)
# ---------------------------------------------------------------------------

def test_part0_route_missing_formats_error_emits_feed_and_marks_controller_outdated(tmp_path):
    # Legacy FastAPI server missing /apps/launch and /version
    legacy_app = FastAPI()

    @legacy_app.get("/health")
    def _health():
        return {"status": "ok", "display": ":1", "screen_size": [1280, 720]}

    adapter = _TestClientAdapter(TestClient(legacy_app))
    events: List[Dict[str, Any]] = []
    agent = _make_remote_agent(adapter, on_action_callback=events.append)

    res = agent.launch_app("terminal")
    assert res["status"] == "error"
    assert res["status_code"] == 404
    assert res.get("outdated") is True
    assert "POST /apps/launch -> 404" in res["message"]
    assert "Ubuntu executor is outdated" in res["message"]
    assert "Copy remote_node/executor_server.py to the node and restart it." in res["message"]
    assert TEST_TOKEN not in res["message"]

    # Feed action emitted with outdated metadata
    assert len(events) == 1
    assert events[0]["action"] == "launch_app"
    assert events[0]["ok"] is False
    assert events[0].get("outdated") is True
    assert "POST /apps/launch -> 404" in events[0]["detail"]
    assert "Ubuntu executor is outdated" in events[0]["detail"]

    # RemoteTaskClient also detects missing route via /version probe
    tc = RemoteTaskClient(
        config={"enabled": True, "host": "100.64.0.42", "port": 8790, "token": TEST_TOKEN},
        session=adapter,
    )
    with pytest.raises(RuntimeError) as exc_info:
        tc._request_json("POST", "/apps/launch", {"app": "terminal"})
    assert "POST /apps/launch -> 404" in str(exc_info.value)
    assert "Ubuntu executor is outdated" in str(exc_info.value)
    assert getattr(exc_info.value, "outdated", False) is True
    assert getattr(exc_info.value, "status_code", None) == 404

    # RemoteNodeController immediately marks _last_status["outdated"] = True and emits status_updated
    ctrl = _make_configured_controller(tmp_path, task_client=tc)
    ctrl._agent = _make_remote_agent(adapter, on_action_callback=ctrl.record_action)
    ctrl._llm_provider = None
    status_emissions: List[Dict[str, Any]] = []
    ctrl.status_updated.connect(status_emissions.append)

    ctrl_res = ctrl.launch_app("terminal", async_call=False)
    assert ctrl_res["status"] == "error"
    assert ctrl_res.get("outdated") is True
    last_status = ctrl.get_last_status()
    assert last_status["outdated"] is True
    assert last_status["online"] is True
    assert "Ubuntu executor is outdated" in last_status["version_warning"]
    assert any(st.get("outdated") is True for st in status_emissions)
    assert any("POST /apps/launch -> 404" in a["detail"] for a in ctrl.get_recent_actions())
    ctrl.stop()


def test_part0_route_missing_when_version_omits_apps_launch():
    # Server has /version, but its routes manifest omits /apps/launch
    routes_without_launch = [r for r in REQUIRED_EXECUTOR_ROUTES if r != "/apps/launch"]

    def handler(method, path, _body, _hdrs):
        if path == "/apps/launch":
            return _MockResponse(404, {"detail": "Not Found"})
        if path == "/version":
            return _MockResponse(200, {"protocol": 2, "build": "old-v2", "routes": routes_without_launch})
        return _MockResponse(200, {"status": "ok"})

    sess = _MockSession(handler)
    agent = _make_remote_agent(sess)
    res = agent.launch_app("files")
    assert res["status"] == "error"
    assert res["status_code"] == 404
    assert res["outdated"] is True
    assert "/apps/launch" in (res.get("missing_routes") or [])
    assert "POST /apps/launch -> 404" in res["message"]
    assert "Ubuntu executor is outdated (missing /apps/launch)" in res["message"]


# ---------------------------------------------------------------------------
# (b) App Not Found (404 structured JSON, never bare "Not Found")
# ---------------------------------------------------------------------------

def test_part0_app_not_found_returns_structured_404_json_and_client_error(monkeypatch):
    backend = ExecutorBackend(display=":1", cdp_port=9222)
    monkeypatch.setattr(backend, "list_windows", lambda: [])
    monkeypatch.setattr(es_mod.shutil, "which", lambda _name: None)

    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)

    # Direct server check
    raw_resp = tc.post(
        "/apps/launch",
        json={"app": "nonexistent_custom_app_xyz"},
        headers={"Authorization": f"Bearer {TEST_TOKEN}"},
    )
    assert raw_resp.status_code == 404
    body = raw_resp.json()
    assert body["error"] == "app_not_found"
    assert body["app"] == "nonexistent_custom_app_xyz"
    assert body["tried"] == ["nonexistent_custom_app_xyz"]
    assert body.get("detail") != "Not Found"

    # Client check
    events: List[Dict[str, Any]] = []
    agent = _make_remote_agent(_TestClientAdapter(tc), on_action_callback=events.append)
    res = agent.launch_app("nonexistent_custom_app_xyz")
    assert res["status"] == "error"
    assert res["status_code"] == 404
    assert res["error_code"] == "app_not_found"
    assert res["tried"] == ["nonexistent_custom_app_xyz"]
    assert "POST /apps/launch -> 404" in res["message"]
    assert "app_not_found" in res["message"]
    assert not res.get("outdated")
    assert events and "POST /apps/launch -> 404" in events[0]["detail"]


# ---------------------------------------------------------------------------
# (c) Success (XFCE aliases, command returned, server & client dry_run)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "friendly_name,available_bins,expected_bin",
    [
        ("terminal", {"xfce4-terminal": "/usr/bin/xfce4-terminal"}, "/usr/bin/xfce4-terminal"),
        ("terminal", {"x-terminal-emulator": "/usr/bin/x-terminal-emulator"}, "/usr/bin/x-terminal-emulator"),
        ("files", {"thunar": "/usr/bin/thunar"}, "/usr/bin/thunar"),
        ("text editor", {"mousepad": "/usr/bin/mousepad"}, "/usr/bin/mousepad"),
    ],
)
def test_part0_xfce_app_launch_success_and_dry_run(monkeypatch, friendly_name, available_bins, expected_bin):
    backend = ExecutorBackend(display=":1", cdp_port=9222)
    monkeypatch.setattr(backend, "list_windows", lambda: [])
    monkeypatch.setattr(backend, "get_active_window_title", lambda: "")
    monkeypatch.setattr(es_mod.time, "sleep", lambda _sec: None)
    monkeypatch.setattr(es_mod.shutil, "which", lambda name: available_bins.get(name))

    popen_calls: List[List[str]] = []

    class _FakeProc:
        pid = 5150

    def fake_popen(cmd, **_kwargs):
        popen_calls.append(list(cmd))
        return _FakeProc()

    monkeypatch.setattr(es_mod.subprocess, "Popen", fake_popen)

    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)
    hdrs = {"Authorization": f"Bearer {TEST_TOKEN}"}

    # Server dry_run=True resolves command without spawning subprocess.Popen
    dry_resp = tc.post("/apps/launch", json={"app": friendly_name, "dry_run": True}, headers=hdrs)
    assert dry_resp.status_code == 200
    dry_body = dry_resp.json()
    assert dry_body["status"] == "success"
    assert dry_body["dry_run"] is True
    assert dry_body["command"][0] == expected_bin
    assert popen_calls == []

    # Real launch via RemoteGUIControlAgent returns 200 with resolved command
    agent = _make_remote_agent(_TestClientAdapter(tc))
    real_res = agent.launch_app(friendly_name, dry_run=False)
    assert real_res["status"] == "success"
    assert real_res["command"][0] == expected_bin
    assert real_res["pid"] == 5150
    assert popen_calls == [[expected_bin]]


def test_part0_client_dry_run_stays_client_side_without_http():
    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("HTTP session should not be called when RemoteGUIControlAgent.launch_app(..., dry_run=True)")

    sess = _MockSession(_fail_if_called)
    agent = _make_remote_agent(sess)
    res = agent.launch_app("terminal", dry_run=True)
    assert res["status"] == "success"
    assert res["dry_run"] is True
    assert res["app"] == "terminal"
    assert sess.calls == []


# ---------------------------------------------------------------------------
# (d) Outdated Version (/version missing routes -> client, controller, UbuntuLiveView)
# ---------------------------------------------------------------------------

def test_part0_outdated_version_detection_controller_and_ubuntu_live_view(qt_app, tmp_path):
    partial_routes = ["/health", "/version", "/capabilities"]

    def handler(method, path, _body, _hdrs):
        if path == "/health":
            return _MockResponse(200, {"status": "ok", "display": ":1", "screen_size": [1280, 720]})
        if path == "/version":
            return _MockResponse(200, {"protocol": 2, "build": "2026-12-01-old", "routes": partial_routes, "launch_dry_run": False})
        if path == "/capabilities":
            return _MockResponse(200, {"node_version": "2.0.0", "task_offload_ready": True})
        if path == "/system":
            return _MockResponse(200, {"cpu_percent": 12.0, "ram_percent": 40.0})
        return _MockResponse(404, {"detail": "Not Found"})

    sess = _MockSession(handler)
    task_client = RemoteTaskClient(
        config={"enabled": True, "host": "100.64.0.42", "port": 8790, "token": TEST_TOKEN},
        session=sess,
    )
    ver = task_client.fetch_version()
    assert ver["ok"] is False
    assert ver["outdated"] is True
    assert "/apps/launch" in ver["missing_routes"]
    assert "Ubuntu executor is outdated" in ver["message"]

    agent = _make_remote_agent(sess)
    agent_ver = agent.check_version()
    assert agent_ver["outdated"] is True
    assert agent_ver["missing_routes"] == check_node_routes(partial_routes)

    ctrl = _make_configured_controller(tmp_path, task_client=task_client)
    view = UbuntuLiveView(ctrl, web_engine_cls=_FakeWebEngineView, theme="dark")

    summary = ctrl.poll_status_sync()
    assert summary["online"] is True
    assert summary["outdated"] is True
    assert "/apps/launch" in summary["missing_routes"]
    assert "Ubuntu executor is outdated" in summary["version_warning"]

    # Feed warning recorded once
    actions = ctrl.get_recent_actions()
    assert any(a["action"] == "executor_version" and a["ok"] is False and "outdated" in a["detail"] for a in actions)

    # UbuntuLiveView renders "● Outdated · Update Node" pill and shows warning metadata
    view._on_status_updated(summary)
    qt_app.processEvents()
    assert view.status_badge.text() == "● Outdated · Update Node"
    assert "Ubuntu executor is outdated" in view.snapshot_meta_label.text()
    assert "Ubuntu executor is outdated" in view.status_badge.toolTip()

    # Non-outdated online status preserves "● Online · ..."
    view._on_status_updated({**summary, "outdated": False, "version_warning": ""})
    qt_app.processEvents()
    assert view.status_badge.text().startswith("● Online · ")

    view.close()
    ctrl.stop()


# ---------------------------------------------------------------------------
# (e) scripts/check_ubuntu_executor.py
# ---------------------------------------------------------------------------

def test_part0_check_script_never_leaks_token_and_respects_launch_dry_run_flag(capsys):
    secret = "super_secret_executor_token_1234567890"
    cfg = {"enabled": True, "host": "100.64.0.42", "port": 8790, "scheme": "http", "token": secret}

    # Case 1: launch_dry_run=True -> calls GET /health, GET /version, and POST /apps/launch (dry_run=True)
    def handler_dry_run_true(method, path, _body, _hdrs):
        if method == "GET" and path == "/health":
            return _MockResponse(200, {"status": "ok", "display": ":1", "protocol": 2})
        if method == "GET" and path == "/version":
            return _MockResponse(
                200,
                {
                    "protocol": 2,
                    "build": "2026-12-14-v2.1",
                    "routes": list(REQUIRED_EXECUTOR_ROUTES),
                    "launch_dry_run": True,
                },
            )
        if method == "POST" and path == "/apps/launch":
            return _MockResponse(200, {"status": "success", "dry_run": True, "command": ["/usr/bin/xfce4-terminal"]})
        return _MockResponse(404, {"detail": "Not Found"})

    sess1 = _MockSession(handler_dry_run_true)
    lines1: List[str] = []
    rc1 = check_ubuntu_executor.run_check(config=cfg, session=sess1, printer=lines1.append)
    assert rc1 == 0
    assert [c[:2] for c in sess1.calls] == [
        ("GET", "/health"),
        ("GET", "/version"),
        ("POST", "/apps/launch"),
    ]
    assert sess1.calls[2][2] == {"app": "terminal", "dry_run": True}
    out1 = "\n".join(lines1)
    assert secret not in out1
    assert "PASS POST /apps/launch (dry_run=True) -> 200" in out1

    # Case 2: launch_dry_run=False -> does NOT call POST /apps/launch; verifies via /version["routes"]
    def handler_dry_run_false(method, path, _body, _hdrs):
        if method == "GET" and path == "/health":
            return _MockResponse(200, {"status": "ok", "display": ":1", "protocol": 2})
        if method == "GET" and path == "/version":
            return _MockResponse(
                200,
                {
                    "protocol": 2,
                    "build": "2026-12-14-v2.0",
                    "routes": list(REQUIRED_EXECUTOR_ROUTES),
                    "launch_dry_run": False,
                },
            )
        raise AssertionError(f"Unexpected HTTP call when launch_dry_run=False: {method} {path}")

    sess2 = _MockSession(handler_dry_run_false)
    lines2: List[str] = []
    rc2 = check_ubuntu_executor.run_check(config=cfg, session=sess2, printer=lines2.append)
    assert rc2 == 0
    assert [c[:2] for c in sess2.calls] == [("GET", "/health"), ("GET", "/version")]
    out2 = "\n".join(lines2)
    assert secret not in out2
    assert "PASS POST /apps/launch route verified via /version" in out2

    # Case 3: Failures (including exceptions containing the secret token) NEVER leak token to stdout/stderr
    def handler_fail_with_token(method, path, _body, _hdrs):
        if method == "GET" and path == "/health":
            return _MockResponse(200, {"status": "ok", "display": ":1", "protocol": 2})
        if method == "GET" and path == "/version":
            raise RuntimeError(f"Connection failed with Bearer {secret}")
        raise AssertionError(f"Unexpected call: {method} {path}")

    sess3 = _MockSession(handler_fail_with_token)
    rc3 = check_ubuntu_executor.run_check(config=cfg, session=sess3)
    captured = capsys.readouterr()
    assert rc3 == 1
    assert secret not in captured.out
    assert secret not in captured.err
    assert "FAIL GET /version" in captured.out
    assert "[REDACTED]" in captured.out
