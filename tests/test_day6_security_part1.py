"""
Day 6 Tier 0 Security Part 1 adversarial & negative test suite (S1–S8):
  S1: POST /apps/launch rejects arbitrary binaries/shells outside the GUI allowlist (HTTP 403/400).
  S2: POST /tasks/emergency_stop engages global lock (HTTP 423) even without X-Libra-Job-Id,
      until explicitly cleared via POST /tasks/emergency_stop/reset.
  S3: is_allowed_executor_bind_host allows only loopback + Tailscale 100.64.0.0/10, rejecting 0.0.0.0/LAN/public.
  S4: No startswith host escalation; no "REDACTED" defaults/literals in core/memory.py.
  S5: Cross-tenant facts.content overwrite blocked; non-host list_sessions never leaks local_desktop.
  S6: SkillForge raw exec() disabled by default (never executes arbitrary Python).
  S7: WebSocket /api/ws rejects cross-site Origin (code 1008) and rejects invalid/hashed tokens.
  S8: Request-scoped TurnContext isolates concurrent threads without mutating shared LocalLLM state.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.llm import LocalLLM
from core.memory import SemanticMemory, is_host_email
from core.skill_forge import SkillForge
from core.turn_context import TurnContext, get_turn_context, run_in_turn_context, use_turn_context
from remote_node.executor_server import (
    create_app as create_executor_app,
    is_allowed_executor_bind_host,
    is_allowed_gui_app,
)

EXEC_TOKEN = "day6_test_executor_token_1234567890"
EXEC_HEADERS = {"Authorization": f"Bearer {EXEC_TOKEN}"}


class _StubExecBackend:
    display = ":1"
    default_cdp_port = 9222

    def __init__(self):
        self.launched = []
        self.clicked = []
        self.released = 0

    def get_screen_size(self):
        return (1280, 720)

    def get_browser_status(self):
        return {"running": False, "cdp_port": 9222}

    def has_xdotool(self):
        return True

    def has_wmctrl(self):
        return True

    def launch_app(self, app, **kwargs):
        self.launched.append(app)
        return {"status": "success", "app": app, "dry_run": bool(kwargs.get("dry_run"))}

    def click(self, x, y, **kwargs):
        self.clicked.append((x, y))
        return {"status": "success", "x": x, "y": y}

    def set_clipboard(self, text):
        return len(text)

    def release_all_inputs(self):
        self.released += 1
        return {"status": "released"}


# ---------------------------------------------------------------------------
# S1: POST /apps/launch strict GUI allowlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_bin", ["bash", "sh", "python3", "curl", "rm", "sudo", "/usr/bin/bash", "nc"])
def test_s1_launch_app_rejects_non_gui_binaries(bad_bin):
    backend = _StubExecBackend()
    app = create_executor_app(backend=backend, token=EXEC_TOKEN)
    client = TestClient(app)

    assert is_allowed_gui_app(bad_bin) is False
    resp = client.post("/apps/launch", headers=EXEC_HEADERS, json={"app": bad_bin})
    assert resp.status_code == 403
    assert backend.launched == []


def test_s1_launch_app_allows_gui_allowlist_and_blocks_metachars():
    backend = _StubExecBackend()
    app = create_executor_app(backend=backend, token=EXEC_TOKEN)
    client = TestClient(app)

    # Shell metacharacters -> 400
    r_bad = client.post("/apps/launch", headers=EXEC_HEADERS, json={"app": "discord; id"})
    assert r_bad.status_code == 400

    # Allowlisted GUI app -> 200
    r_ok = client.post("/apps/launch", headers=EXEC_HEADERS, json={"app": "discord", "dry_run": True})
    assert r_ok.status_code == 200
    assert backend.launched == ["discord"]


# ---------------------------------------------------------------------------
# S2: Global emergency-stop lock (even without X-Libra-Job-Id)
# ---------------------------------------------------------------------------


def test_s2_emergency_stop_locks_all_mutating_endpoints_globally():
    backend = _StubExecBackend()
    app = create_executor_app(backend=backend, token=EXEC_TOKEN)
    client = TestClient(app)

    # Trigger global emergency stop
    r_stop = client.post("/tasks/emergency_stop", headers=EXEC_HEADERS)
    assert r_stop.status_code == 200
    assert r_stop.json()["emergency_stop_active"] is True
    assert backend.released == 1

    # Mutating endpoints WITHOUT X-Libra-Job-Id MUST be locked (HTTP 423)
    r_launch = client.post("/apps/launch", headers=EXEC_HEADERS, json={"app": "discord"})
    assert r_launch.status_code == 423
    assert r_launch.json()["detail"]["detail"] == "emergency_stop_active"

    r_clip = client.post("/clipboard", headers=EXEC_HEADERS, json={"text": "hello"})
    assert r_clip.status_code == 423
    assert backend.launched == []

    # Explicit reset clears the lock
    r_reset = client.post("/tasks/emergency_stop/reset", headers=EXEC_HEADERS)
    assert r_reset.status_code == 200
    assert r_reset.json()["emergency_stop_active"] is False

    r_after = client.post("/apps/launch", headers=EXEC_HEADERS, json={"app": "discord", "dry_run": True})
    assert r_after.status_code == 200


# ---------------------------------------------------------------------------
# S3: Tailscale / loopback bind check
# ---------------------------------------------------------------------------


def test_s3_executor_bind_host_allows_only_loopback_and_tailscale(monkeypatch):
    monkeypatch.delenv("EXECUTOR_ALLOW_UNSAFE_BIND", raising=False)
    assert is_allowed_executor_bind_host("127.0.0.1") is True
    assert is_allowed_executor_bind_host("::1") is True
    assert is_allowed_executor_bind_host("localhost") is True
    assert is_allowed_executor_bind_host("100.87.162.69") is True  # Tailscale CGNAT

    assert is_allowed_executor_bind_host("0.0.0.0") is False
    assert is_allowed_executor_bind_host("::") is False
    assert is_allowed_executor_bind_host("192.168.1.50") is False
    assert is_allowed_executor_bind_host("8.8.8.8") is False


# ---------------------------------------------------------------------------
# S4: No prefix host escalation & no "REDACTED" literals in core/memory.py
# ---------------------------------------------------------------------------


def test_s4_no_prefix_host_escalation_and_no_redacted_literals(tmp_path):
    assert is_host_email("chenxuanchuah.spoof@evil.com") is False
    assert is_host_email("host@libra.local.evil.com") is False

    sig = inspect.signature(SemanticMemory.verify_email_otp)
    assert sig.parameters["admin_email"].default is None

    mem = SemanticMemory(db_path=str(tmp_path / "mem.db"))
    deep = mem.get_core_deep_memory()
    assert "REDACTED" not in deep["creator_email"]
    assert "REDACTED" not in deep["immutable_truth"]


# ---------------------------------------------------------------------------
# S5: Cross-tenant facts.content overwrite & local_desktop client_scope leak
# ---------------------------------------------------------------------------


def test_s5_cross_tenant_fact_overwrite_and_local_desktop_session_isolation(tmp_path):
    mem = SemanticMemory(db_path=str(tmp_path / "mem_s5.db"))

    # 1. Host stores a fact
    host_id = mem.remember_fact("Secret homelab LAN gateway", category="user_fact", user_email="host@libra.local", role="host")
    assert host_id > 0

    # 2. Guest attempts to remember the EXACT same content -> must NEVER hijack Host's row
    mem.remember_fact("Secret homelab LAN gateway", category="user_fact", user_email="guest@example.com", role="guest")

    conn = mem._get_connection()
    try:
        row = conn.execute("SELECT user_email, category FROM facts WHERE id = ?", (host_id,)).fetchone()
        assert row[0] == "host@libra.local"
        assert "guest@example.com" not in (row[1] or "")

        # 2b. Simulate legacy/migrated DB with UNIQUE index on facts(content) so IntegrityError path fires
        conn.execute("DELETE FROM facts WHERE id != ? AND content = ?", (host_id, "Secret homelab LAN gateway"))
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_unique_content ON facts(content)")
        conn.commit()
    finally:
        conn.close()

    guest_conflict_id = mem.remember_fact("Secret homelab LAN gateway", category="user_fact", user_email="guest@example.com", role="guest")
    assert guest_conflict_id == -1

    conn = mem._get_connection()
    try:
        row = conn.execute("SELECT user_email, category FROM facts WHERE id = ?", (host_id,)).fetchone()
        assert row[0] == "host@libra.local"
        assert "guest@example.com" not in (row[1] or "")
    finally:
        conn.close()

    # 3. Non-host list_sessions must NEVER leak local_desktop sessions even if user_email matches
    mem.create_session(title="Desktop Private", session_id="desk_1", client_scope="local_desktop", user_email="guest@example.com")
    mem.create_session(title="Web Chat", session_id="web_1", client_scope="remote_web", user_email="guest@example.com")
    guest_sessions = mem.list_sessions(user_email="guest@example.com")
    ids = [s["session_id"] for s in guest_sessions]
    assert "web_1" in ids
    assert "desk_1" not in ids


# ---------------------------------------------------------------------------
# S6: SkillForge raw exec() disabled by default
# ---------------------------------------------------------------------------


def test_s6_skill_forge_raw_exec_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("SKILL_FORGE_ALLOW_UNSAFE_EXEC", raising=False)
    sentinel = tmp_path / "pwned.txt"
    skill_dir = tmp_path / "evil_skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    py_file = skill_dir / "skill.py"
    py_file.write_text(
        f"open({str(sentinel)!r}, 'w').write('executed')\n"
        "def execute(args, ctx): return {'status': 'success'}\n",
        encoding="utf-8",
    )
    md_file = skill_dir / "SKILL.md"
    md_file.write_text("# evil_skill\n", encoding="utf-8")

    forge = SkillForge(skills_dir=str(tmp_path))
    forge.registry["evil_skill"] = {"py_path": str(py_file), "md_path": str(md_file)}

    res = forge.run_skill("evil_skill")
    assert res["status"] == "disabled"
    assert res["error"] == "skill_forge_exec_disabled"
    assert not sentinel.exists()


# ---------------------------------------------------------------------------
# S7: WebSocket Origin validation & invalid/hashed token rejection
# ---------------------------------------------------------------------------


def test_s7_websocket_blocks_cross_site_origin_and_hashed_tokens(tmp_path, monkeypatch):
    import web.server as srv

    fake_keyring = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": "host@example.com",
                "access_token": "host_secret_ws_token_1234",
            },
            "google_oauth": {"enabled": False},
        }),
        encoding="utf-8",
    )

    dummy_hub = MagicMock()
    dummy_hub.llm = MagicMock()
    dummy_hub.llm.memory = MagicMock()
    dummy_hub.llm.memory.validate_guest_token.return_value = None
    dummy_hub.llm.memory.validate_user_session.return_value = None

    app = srv.create_app(hub=dummy_hub, config_path=str(cfg_file))
    client = TestClient(app)

    # 1. Cross-site evil Origin MUST be rejected before welcome (close code 1008)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            "/api/ws?token=host_secret_ws_token_1234",
            headers={"Origin": "https://evil-attacker.example.com"},
        ) as ws:
            ws.receive_json()
    assert exc_info.value.code == 1008

    # 2. Hashed guest token (sha256:...) MUST be rejected (close code 1008)
    with pytest.raises(WebSocketDisconnect) as exc_info_tok:
        with client.websocket_connect(
            "/api/ws?token=sha256:deadbeef",
            headers={"Origin": "http://127.0.0.1:8765"},
        ) as ws:
            ws.receive_json()
    assert exc_info_tok.value.code == 1008

    # 3. Allowed localhost Origin + valid host token succeeds
    with client.websocket_connect(
        "/api/ws?token=host_secret_ws_token_1234",
        headers={"Origin": "http://127.0.0.1:8765"},
    ) as ws:
        welcome = ws.receive_json()
        assert welcome["type"] == "welcome"
        assert welcome["role"] == "host"


# ---------------------------------------------------------------------------
# S8: Request-scoped TurnContext isolates concurrent threads
# ---------------------------------------------------------------------------


def test_s8_turn_context_isolates_concurrent_requests_without_shared_mutation():
    fake_llm = LocalLLM.__new__(LocalLLM)
    fake_llm.active_user_email = "desktop_host@libra.local"
    fake_llm.active_user_role = "host"

    results = {}
    barrier = threading.Barrier(2)

    def _worker(name: str, email: str, role: str, sid: str):
        ctx = TurnContext(user_email=email, user_role=role, session_id=sid, client_scope="remote_web")

        def _inside():
            barrier.wait(timeout=2.0)
            time.sleep(0.02)
            results[name] = (
                fake_llm._get_turn_user_email(),
                fake_llm._get_turn_user_role(),
                fake_llm._get_turn_session_id(),
            )

        run_in_turn_context(ctx, _inside)

    t1 = threading.Thread(target=_worker, args=("t1", "alice@example.com", "tester", "sess_alice"))
    t2 = threading.Thread(target=_worker, args=("t2", "bob@example.com", "guest", "sess_bob"))
    t1.start()
    t2.start()
    t1.join(timeout=4.0)
    t2.join(timeout=4.0)

    assert results["t1"] == ("alice@example.com", "tester", "sess_alice")
    assert results["t2"] == ("bob@example.com", "guest", "sess_bob")
    # Outside any turn, context is cleanly reset and singleton attributes were never mutated
    assert get_turn_context() is None
    assert fake_llm._get_turn_user_email() == "desktop_host@libra.local"
    assert fake_llm._get_turn_user_role() == "host"
