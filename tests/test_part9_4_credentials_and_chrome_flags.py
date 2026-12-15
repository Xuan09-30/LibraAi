"""
Part 9.4 tests:
- Password/authentication dialog detection stops the loop with needs_help
  ("Password prompt detected. Use Take Over to enter it yourself.") without calling planner or typing
- type_text / paste_text blocked when password dialog is focused
- No credential/secret text appears in audit log, live feed detail, prompts, or saved skills
- Red/Amber risk gates in classify_action_risk remain intact
- executor_server.py adds --password-store=basic --no-first-run --no-default-browser-check
  (env-configurable), bumps /version build to 2026-12-15-v2.3, and keeps old-node compatibility
"""

from __future__ import annotations

import json
import types
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import remote_node.executor_server as es_mod
from remote_node.executor_server import EXECUTOR_BUILD_ID, ExecutorBackend, create_app
from tools.remote_gui_control import REQUIRED_EXECUTOR_ROUTES, RemoteGUIControlAgent
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from tools.ubuntu_skill_memory import UbuntuSkillMemory
from ui.services.remote_node_controller import format_step_feed_detail


class _PasswordTestGUI:
    is_remote = False

    def __init__(self, *, active_window: str = "Desktop", ocr_rows: List[Dict[str, Any]] | None = None):
        self.active_window = active_window
        self.ocr_rows = ocr_rows or []
        self.typed: List[str] = []
        self.released = 0

    def set_active_job_id(self, _jid) -> None:
        return None

    def get_active_window_title(self) -> str:
        return self.active_window

    def list_windows(self) -> List[Dict[str, Any]]:
        return [{"id": "0x1", "title": self.active_window, "wm_class": "dialog", "active": True}]

    def capture_screenshot(self, include_cursor: bool = False) -> Image.Image:
        return Image.new("RGB", (640, 360), color=(40, 40, 50))

    def type_text(self, text: str) -> Dict[str, Any]:
        self.typed.append(text)
        return {"status": "success"}

    def paste_unicode_text(self, text: str) -> Dict[str, Any]:
        self.typed.append(text)
        return {"status": "success"}

    def release_all_inputs(self) -> Dict[str, Any]:
        self.released += 1
        return {"status": "success"}


class _PasswordSpatial:
    def __init__(self, gui: _PasswordTestGUI):
        self.gui = gui

    def compute_frame_dhash(self, _img) -> str:
        return "pw_dhash"

    def annotate_remote_screen(self, _img) -> Dict[str, Any]:
        return {
            "mark_dict": {},
            "ocr_items": list(self.gui.ocr_rows),
            "catalog_text": "(no UI elements detected)",
            "image_b64": "",
            "vision_scale": 1.0,
            "native_size": (640, 360),
            "vision_size": (640, 360),
        }


@pytest.mark.parametrize(
    "window_title,ocr_rows",
    [
        ("Unlock Login Keyring", [{"text": "An application wants access to the keyring"}]),
        ("Chrome", [{"text": "Authentication Required"}, {"text": "Enter password to continue"}]),
        ("Terminal", [{"text": "[sudo] password for user:"}]),
        ("Authenticate", [{"text": "polkit agent"}]),
    ],
)
def test_password_prompt_stops_loop_before_planning_and_never_types(tmp_path, window_title, ocr_rows):
    audit_path = tmp_path / "audit_pw.jsonl"
    gui = _PasswordTestGUI(active_window=window_title, ocr_rows=ocr_rows)
    planner_calls = []

    def _planner(ctx):
        planner_calls.append(ctx["step"])
        return {"action": "type_text", "args": {"text": "DO_NOT_TYPE_THIS_TOKEN"}}

    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_PasswordSpatial(gui),
        planner_fn=_planner,
        use_llm_planner=False,
        audit_log_path=str(audit_path),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )

    feed_messages: List[str] = []

    def _on_step(jid: str, rec: Dict[str, Any]) -> None:
        feed_messages.append(format_step_feed_detail(rec))
        if rec.get("action") == "needs_help":
            agent.cancel(jid)

    res = agent.run_goal("job_pw_1", "open web browser", max_steps=5, on_step_callback=_on_step)

    assert planner_calls == []
    assert gui.typed == []
    assert gui.released >= 1
    assert any("Password prompt detected. Use Take Over to enter it yourself." in m for m in feed_messages)
    help_steps = [s for s in res["steps"] if s.get("action") == "needs_help"]
    assert len(help_steps) == 1
    assert help_steps[0]["plan_failure_reason"] == "password_prompt_detected"

    audit = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(ev.get("event") == "needs_help" and ev.get("reason") == "password_prompt_detected" for ev in audit)


def test_type_and_paste_blocked_when_password_focused_and_no_secret_leaked(tmp_path):
    dummy_secret = "SYNTHETIC_DUMMY_SECRET_999"
    gui = _PasswordTestGUI(active_window="Enter password to unlock keyring", ocr_rows=[{"text": "Password:"}])
    agent = UbuntuAutonomousAgent(
        gui_control=gui,
        spatial=_PasswordSpatial(gui),
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "audit_block.jsonl"),
    )

    obs = {"active_window": gui.active_window, "windows": gui.list_windows(), "ocr_text": ["Password:"]}
    for act in ("type_text", "paste_text"):
        out = agent._execute_action(act, {"text": dummy_secret}, obs)
        assert out["status"] == "error"
        assert out["error"] == "password_prompt_blocked"
        assert dummy_secret not in json.dumps(out)
    assert gui.typed == []

    # Feed formatting + audit redaction + skill storage redaction must never leak secrets
    audit_entry = agent._build_step_audit_entry(
        job_id="j_sec",
        step=1,
        action="type_text",
        args={"text": dummy_secret, "password": dummy_secret},
        risk_tier="red",
        status="error",
        verification="blocked",
        plan_failure_reason="password_prompt_detected",
    )
    assert dummy_secret not in json.dumps(audit_entry)

    feed_line = format_step_feed_detail({
        "step": 1,
        "action": "type_text",
        "args": {"text": dummy_secret},
        "result": {"error": "password_prompt_blocked"},
        "plan_failure_reason": "",
        "thought": f"Typing secret",
    })
    assert dummy_secret not in feed_line

    mem = UbuntuSkillMemory(db_path=str(tmp_path / "mem.db"), vault_dir=str(tmp_path / "vault"))
    saved = mem.save_skill(
        goal="Open test site",
        steps=[{
            "step": 1,
            "action": "type_text",
            "args": {"text": dummy_secret, "password": dummy_secret},
            "thought": "Type password into dialog",
        }],
        success=True,
    )
    assert dummy_secret not in json.dumps(saved)


def test_risk_gates_remain_intact():
    assert UbuntuAutonomousAgent.classify_action_risk("shell_exec", {"command": "ls"})["tier"] == "red"
    assert UbuntuAutonomousAgent.classify_action_risk("type_text", {"text": "abc", "target_field": "password"})["tier"] == "red"
    assert UbuntuAutonomousAgent.classify_action_risk("send_message", {"app": "discord", "recipient": "Sam", "text": "hi"})["tier"] == "amber"


def test_executor_server_chrome_keyring_flags_and_version(monkeypatch, tmp_path):
    token = "libra_part9_4_test_secret_token_0123456"
    headers = {"Authorization": f"Bearer {token}"}
    spawned: List[List[str]] = []

    class _FakeProc:
        pid = 4242

    def _fake_popen(cmd, **_kw):
        spawned.append(list(cmd))
        return _FakeProc()

    monkeypatch.setattr(es_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(es_mod, "shutil", types.SimpleNamespace(
        which=lambda name: f"/usr/bin/{name}" if name in ("google-chrome-stable", "google-chrome", "chromium") else None
    ))

    backend = ExecutorBackend(display=":1", cdp_port=9222, browser_profile_dir=str(tmp_path / "profile"))
    backend.get_browser_status = lambda cdp_port=None: {"running": False, "cdp_port": 9222, "tabs_count": 0}  # type: ignore[method-assign]
    backend.get_active_window_title = lambda: "Google Chrome"  # type: ignore[method-assign]
    backend.list_windows = lambda: []  # type: ignore[method-assign]
    app = create_app(token=token, backend=backend)
    tc = TestClient(app)

    # /version check
    vr = tc.get("/version", headers=headers)
    assert vr.status_code == 200
    vb = vr.json()
    assert vb["build"] == "2026-12-15-v2.3" == EXECUTOR_BUILD_ID
    assert "chrome_basic_password_store" in vb["capabilities"]

    # /browser/launch includes --password-store=basic --no-first-run --no-default-browser-check
    monkeypatch.delenv("EXECUTOR_CHROME_PASSWORD_STORE", raising=False)
    br = tc.post("/browser/launch", json={"url": "https://www.youtube.com"}, headers=headers)
    assert br.status_code == 200
    assert spawned
    cmd = spawned[-1]
    assert "--password-store=basic" in cmd
    assert "--no-first-run" in cmd
    assert "--no-default-browser-check" in cmd

    # /apps/launch dry_run=True for chrome/browser also includes flags
    dr = tc.post("/apps/launch", json={"app": "browser", "dry_run": True}, headers=headers)
    assert dr.status_code == 200
    dr_cmd = dr.json()["command"]
    assert "--password-store=basic" in dr_cmd
    assert "--no-first-run" in dr_cmd
    assert "--no-default-browser-check" in dr_cmd

    # Env var override respected
    monkeypatch.setenv("EXECUTOR_CHROME_PASSWORD_STORE", "system")
    flags_sys = ExecutorBackend._chrome_launch_flags()
    assert not any(f.startswith("--password-store=") for f in flags_sys)
    assert "--no-first-run" in flags_sys
    assert "--no-default-browser-check" in flags_sys


def test_old_node_build_compatibility():
    class _Sess:
        def __init__(self, build_str: str):
            self.build_str = build_str

        def request(self, method, url, **_kw):
            resp = types.SimpleNamespace()
            resp.status_code = 200
            if url.endswith("/version"):
                resp.json = lambda: {"protocol": 2, "build": self.build_str, "routes": list(REQUIRED_EXECUTOR_ROUTES)}
            else:
                resp.json = lambda: {"status": "ok"}
            return resp

    agent_v22 = RemoteGUIControlAgent(
        config={"enabled": True, "host": "127.0.0.1", "port": 8790, "token": "t" * 20},
        session=_Sess("2026-12-15-v2.2"),
    )
    assert agent_v22.check_version()["outdated"] is False

    agent_v21 = RemoteGUIControlAgent(
        config={"enabled": True, "host": "127.0.0.1", "port": 8790, "token": "t" * 20},
        session=_Sess("2026-12-14-v2.1"),
    )
    assert agent_v21.check_version()["outdated"] is True
