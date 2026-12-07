"""
M3 Verification Tests (F15, F16, F17):
- Ubuntu Executor Server v2 general OS/app/clipboard/input-release/opt-in shell primitives
- Protocol v2 /tasks/* lifecycle, SSE stream, emergency_stop, and X-Libra-Job-Id HTTP 409 gate
- RemoteGUIControlAgent v2 proxy methods & active job ID propagation
- RemoteTaskClient v2 states, pause/resume/takeover/approve/emergency_stop & SQLite persistence
- remote_node/start_ubuntu_executor.sh presence & validity
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.remote_task_client import ExecutionTarget, JobStatus, OffloadJobRecord, RemoteTaskClient
from remote_node.executor_server import ExecutorBackend, create_app
from tools.remote_gui_control import RemoteGUIControlAgent


TEST_TOKEN = "libra-m3-test-secret-token-2026"
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_TOKEN}"}


class MockExecutorBackend(ExecutorBackend):
    """Deterministic in-memory ExecutorBackend for Protocol v2 API tests."""

    def __init__(self):
        super().__init__(display=":1", cdp_port=9222)
        self.actions: List[Dict[str, Any]] = []
        self._clipboard = ""
        self._windows = [
            {"id": "0x01", "desktop": 0, "pid": 1001, "wm_class": "discord.Discord", "title": "Discord", "active": False},
            {"id": "0x02", "desktop": 0, "pid": 1002, "wm_class": "google-chrome.Google-chrome", "title": "Google Chrome", "active": True},
        ]
        self.released_count = 0

    def get_screen_size(self):
        return (1280, 720)

    def get_mouse_position(self):
        return (100, 200)

    def get_active_window_title(self):
        for w in self._windows:
            if w.get("active"):
                return w["title"]
        return "Google Chrome"

    def capture_image(self, bbox=None):
        return Image.new("RGB", (1280, 720), color=(24, 22, 20))

    def click(self, x=None, y=None, button="left", clicks=1, verify_change=True):
        self.actions.append({"op": "click", "x": x, "y": y, "button": button, "clicks": clicks})
        return {"status": "success", "action": "click", "x": x, "y": y, "screen_changed": True}

    def type_text(self, text, interval=0.01):
        self.actions.append({"op": "type", "text": text})
        return {"status": "success", "action": "type", "length": len(text)}

    def hotkey(self, keys):
        self.actions.append({"op": "hotkey", "keys": list(keys)})
        return {"status": "success", "action": "hotkey", "keys": list(keys)}

    def focus_window(self, title_substring):
        low = title_substring.lower()
        found = False
        for w in self._windows:
            if low in w["title"].lower() or low in w["wm_class"].lower():
                w["active"] = True
                found = True
            else:
                w["active"] = False
        return found

    def list_windows(self):
        return list(self._windows)

    def list_installed_apps(self):
        return [
            {"id": "discord", "name": "Discord", "exec": "/usr/bin/discord", "source": "desktop"},
            {"id": "firefox", "name": "Firefox", "exec": "/usr/bin/firefox", "source": "desktop"},
        ]

    def launch_app(self, app, *, args=None, url=None, focus_if_running=True):
        clean = str(app or "").strip()
        if not clean or any(ch in clean for ch in (";", "|", "&", "`", "$")):
            raise ValueError("Unsafe app name")
        self.actions.append({"op": "launch_app", "app": clean, "url": url})
        return {
            "status": "success",
            "already_running": clean.lower() == "discord",
            "pid": 1001 if clean.lower() == "discord" else 2020,
            "app": clean,
            "window_title": clean.title(),
        }

    def get_clipboard(self):
        return self._clipboard

    def set_clipboard(self, text):
        self._clipboard = str(text or "")
        return len(self._clipboard)

    def release_all_inputs(self):
        self.released_count += 1
        return {"status": "success"}

    def get_browser_status(self, cdp_port=None):
        return {"running": True, "cdp_port": cdp_port or 9222, "tabs_count": 2}


class _TestClientRequestsAdapter:
    """Bridges FastAPI TestClient to the requests.Session interface used by clients."""

    def __init__(self, tc: TestClient):
        self._tc = tc

    def request(self, method, url, headers=None, json=None, timeout=None, **kwargs):
        from urllib.parse import urlparse

        parsed = urlparse(url)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        return self._tc.request(method, path, headers=headers, json=json)


def test_executor_v2_os_app_clipboard_release_and_shell(monkeypatch):
    backend = MockExecutorBackend()
    app = create_app(token=TEST_TOKEN, backend=backend)
    client = TestClient(app)

    # Capabilities report protocol v2
    caps = client.get("/capabilities", headers=AUTH_HEADERS)
    assert caps.status_code == 200
    caps_json = caps.json()
    assert caps_json["protocol_version"] == 2
    assert caps_json["pause_gate_supported"] is True
    assert "app_control" in caps_json["supported_targets"]

    # Auth required on v2 endpoints
    assert client.get("/windows").status_code == 401

    # /windows & /apps/installed
    wins = client.get("/windows", headers=AUTH_HEADERS)
    assert wins.status_code == 200
    assert len(wins.json()["windows"]) == 2
    assert any(w["title"] == "Discord" for w in wins.json()["windows"])

    apps = client.get("/apps/installed", headers=AUTH_HEADERS)
    assert apps.status_code == 200
    assert any(a["id"] == "discord" for a in apps.json()["apps"])

    # /apps/launch
    launched = client.post("/apps/launch", headers=AUTH_HEADERS, json={"app": "discord"})
    assert launched.status_code == 200
    assert launched.json()["already_running"] is True
    assert launched.json()["app"] == "discord"

    # Unsafe app name rejected cleanly (400)
    bad_app = client.post("/apps/launch", headers=AUTH_HEADERS, json={"app": "discord; rm -rf /"})
    assert bad_app.status_code == 400

    # /clipboard roundtrip including Unicode / emoji
    text_sample = "Hey Mom! Okay 👍 你好"
    set_clip = client.post("/clipboard", headers=AUTH_HEADERS, json={"text": text_sample})
    assert set_clip.status_code == 200
    assert set_clip.json()["length"] == len(text_sample)
    get_clip = client.get("/clipboard", headers=AUTH_HEADERS)
    assert get_clip.status_code == 200
    assert get_clip.json()["text"] == text_sample

    # /input/release_all
    rel = client.post("/input/release_all", headers=AUTH_HEADERS)
    assert rel.status_code == 200
    assert backend.released_count >= 1

    # /shell/exec is opt-in (403 by default)
    monkeypatch.delenv("EXECUTOR_ALLOW_SHELL", raising=False)
    denied = client.post("/shell/exec", headers=AUTH_HEADERS, json={"command": "echo hello"})
    assert denied.status_code == 403

    # Opt-in allows safe command, still blocks destructive patterns
    monkeypatch.setenv("EXECUTOR_ALLOW_SHELL", "1")
    ok_shell = client.post("/shell/exec", headers=AUTH_HEADERS, json={"command": "echo libra_v2_ok"})
    assert ok_shell.status_code == 200
    assert ok_shell.json()["returncode"] == 0
    assert "libra_v2_ok" in ok_shell.json()["stdout"]

    blocked = client.post("/shell/exec", headers=AUTH_HEADERS, json={"command": "rm -rf /"})
    assert blocked.status_code == 403


def test_executor_v2_task_lifecycle_sse_and_409_pause_gate():
    backend = MockExecutorBackend()
    app = create_app(token=TEST_TOKEN, backend=backend)
    client = TestClient(app)

    # Submit task
    sub = client.post(
        "/tasks/submit",
        headers=AUTH_HEADERS,
        json={"title": "Reply hi on Discord", "goal": "Open Discord and type hi", "max_steps": 10},
    )
    assert sub.status_code == 200
    job = sub.json()
    jid = job["id"]
    assert job["status"] == "running"

    # Mutating call WITH X-Libra-Job-Id succeeds while running
    job_headers = {**AUTH_HEADERS, "X-Libra-Job-Id": jid}
    r_click = client.post("/click", headers=job_headers, json={"x": 40, "y": 50})
    assert r_click.status_code == 200

    # Pause-after-current-step keeps running until step completes
    r_pas = client.post(f"/tasks/{jid}/pause", headers=AUTH_HEADERS, json={"after_current_step": True})
    assert r_pas.status_code == 200
    assert r_pas.json()["pause_after_step"] is True
    assert r_pas.json()["status"] == "running"
    assert client.post("/type", headers=job_headers, json={"text": "finishing step"}).status_code == 200

    # Immediate pause transitions to paused, releases inputs, and activates HTTP 409 gate
    prev_releases = backend.released_count
    r_pause = client.post(f"/tasks/{jid}/pause", headers=AUTH_HEADERS, json={"after_current_step": False, "reason": "User paused"})
    assert r_pause.status_code == 200
    assert r_pause.json()["status"] == "paused"
    assert backend.released_count > prev_releases

    # Mutating routes MUST return 409 Conflict with job_paused_or_takeover
    for route, payload in [
        ("/click", {"x": 10, "y": 20}),
        ("/type", {"text": "blocked"}),
        ("/apps/launch", {"app": "discord"}),
    ]:
        blocked = client.post(route, headers=job_headers, json=payload)
        assert blocked.status_code == 409
        detail = blocked.json()["detail"]
        assert detail["detail"] == "job_paused_or_takeover"
        assert detail["status"] == "paused"

    # Resume with steering instruction clears 409 gate
    r_res = client.post(f"/tasks/{jid}/resume", headers=AUTH_HEADERS, json={"instruction": "Send in #general instead"})
    assert r_res.status_code == 200
    assert r_res.json()["status"] == "running"
    assert "Send in #general instead" in r_res.json()["steering_instructions"]
    assert client.post("/click", headers=job_headers, json={"x": 60, "y": 70}).status_code == 200

    # User takeover blocks agent actions (409) until handed back
    r_take = client.post(f"/tasks/{jid}/takeover", headers=AUTH_HEADERS, json={"active": True, "handoff_note": "Logging in"})
    assert r_take.status_code == 200
    assert r_take.json()["status"] == "user_takeover"
    assert client.post("/click", headers=job_headers, json={"x": 60, "y": 70}).status_code == 409

    # Hand back control
    r_back = client.post(f"/tasks/{jid}/takeover", headers=AUTH_HEADERS, json={"active": False})
    assert r_back.status_code == 200
    assert r_back.json()["status"] == "running"

    # Approval resolution (reject -> paused, approve -> running)
    r_rej = client.post(f"/tasks/{jid}/approve", headers=AUTH_HEADERS, json={"approval_id": "apr_1", "approved": False})
    assert r_rej.status_code == 200
    assert r_rej.json()["status"] == "paused"
    r_app = client.post(f"/tasks/{jid}/approve", headers=AUTH_HEADERS, json={"approval_id": "apr_1", "approved": True})
    assert r_app.status_code == 200
    assert r_app.json()["status"] == "running"

    # SSE event stream emits submitted/paused/resumed/takeover/snapshot events
    sse = client.get(f"/tasks/{jid}/events", headers=AUTH_HEADERS)
    assert sse.status_code == 200
    assert "text/event-stream" in sse.headers.get("content-type", "")
    assert "submitted" in sse.text and "snapshot" in sse.text

    # List & get tasks
    listed = client.get("/tasks", headers=AUTH_HEADERS)
    assert listed.status_code == 200
    assert any(t["id"] == jid for t in listed.json()["tasks"])
    fetched = client.get(f"/tasks/{jid}", headers=AUTH_HEADERS)
    assert fetched.status_code == 200
    assert fetched.json()["id"] == jid

    # Emergency stop cancels active tasks & releases inputs
    estop = client.post("/tasks/emergency_stop", headers=AUTH_HEADERS)
    assert estop.status_code == 200
    assert jid in estop.json()["cancelled_ids"]
    assert client.post("/click", headers=job_headers, json={"x": 1, "y": 2}).status_code == 409


def test_remote_gui_control_and_task_client_v2_end_to_end(tmp_path):
    backend = MockExecutorBackend()
    app = create_app(token=TEST_TOKEN, backend=backend)
    tc = TestClient(app)
    adapter = _TestClientRequestsAdapter(tc)

    cfg = {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 8790,
        "token": TEST_TOKEN,
        "label": "Ubuntu Test Node",
    }

    # RemoteGUIControlAgent v2 proxy methods + X-Libra-Job-Id propagation
    gui_agent = RemoteGUIControlAgent(config=cfg, session=adapter)
    wins = gui_agent.list_windows()
    assert len(wins) == 2
    apps = gui_agent.list_installed_apps()
    assert len(apps) == 2

    launch_res = gui_agent.launch_app("discord")
    assert launch_res["status"] == "success"
    assert launch_res["already_running"] is True

    paste_res = gui_agent.paste_unicode_text("Hello Ubuntu 🚀")
    assert paste_res["status"] == "success"
    assert gui_agent.get_clipboard() == "Hello Ubuntu 🚀"
    assert any(a["op"] == "hotkey" and a["keys"] == ["ctrl", "v"] for a in backend.actions)

    # RemoteTaskClient v2 lifecycle + SQLite persistence
    db_file = str(tmp_path / "offload_jobs.db")
    task_client = RemoteTaskClient(config=cfg, session=adapter, db_path=db_file)

    rec = task_client.submit_task(
        "WhatsApp reply to Mom",
        {"contact": "Mom", "message": "okay"},
        target=ExecutionTarget.UBUNTU_REMOTE,
        goal="Open WhatsApp and reply okay to Mom",
        kind="autonomous_gui",
        source_session_id="sess_desktop_1",
    )
    assert rec.status == JobStatus.RUNNING.value
    assert rec.goal == "Open WhatsApp and reply okay to Mom"
    assert task_client.get_active_job() is not None
    assert task_client.get_active_job().id == rec.id

    # Bind active_job_id on GUI agent and verify pause triggers error/409
    gui_agent.set_active_job_id(rec.id)
    assert gui_agent.click(10, 10)["status"] == "success"

    paused = task_client.pause_task(rec.id, after_current_step=False, reason="Hold on")
    assert paused.status == JobStatus.PAUSED.value
    blocked_click = gui_agent.click(10, 10)
    assert blocked_click["status"] == "error"

    resumed = task_client.resume_task(rec.id, instruction="Reply with thumbs up too")
    assert resumed.status == JobStatus.RUNNING.value
    assert gui_agent.click(15, 15)["status"] == "success"

    taken = task_client.takeover_task(rec.id, active=True, handoff_note="Manual login")
    assert taken.status == JobStatus.USER_TAKEOVER.value

    approved = task_client.approve_task(rec.id, "apr_99", True)
    assert approved.status == JobStatus.RUNNING.value

    # Verify SQLite persistence survives a fresh RemoteTaskClient instance
    reloaded = RemoteTaskClient(config=cfg, session=adapter, db_path=db_file)
    restored = reloaded.get_job(rec.id)
    assert restored is not None
    assert restored.goal == "Open WhatsApp and reply okay to Mom"
    assert restored.source_session_id == "sess_desktop_1"

    # Emergency stop cancels active jobs
    estop = task_client.emergency_stop()
    assert rec.id in estop["cancelled_ids"]
    assert task_client.get_job(rec.id).status == JobStatus.CANCELLED.value
    assert task_client.get_active_job() is None


def test_start_ubuntu_executor_script_exists_and_executable():
    script = Path(__file__).resolve().parent.parent / "remote_node" / "start_ubuntu_executor.sh"
    assert script.is_file()
    content = script.read_text(encoding="utf-8")
    assert "executor_server.py" in content
    assert "EXECUTOR_TOKEN" in content
    mode = script.stat().st_mode
    assert bool(mode & stat.S_IXUSR)
