"""
Milestone 2 Verification Suite (F7-F14):
  - F7: Clean SSE reasoning trace (detail on initial_step, thinking tokens as 'thought' prose,
        Identity Fast-Path thought_step shape, appendThoughtStep empty-row guard).
  - F8: Stream tail flush (flushStreamBuffer) and clear buffer reset in web/static/app.js.
  - F9: Non-contention between active chat streams and Daily Briefing LLM synthesis;
        router keep_alive preserves chat model when router==chat.
  - F10: Zero fabricated profile interests ('Basketball', 'RTX GPUs'), location, or RTX 5060 Ti.
  - F11: Settings modal .modal-tabs flexbox collapse fix & bumped sw.js cache name.
  - F12 & F13: Authenticated, strictly owner-isolated GET /api/suggestions & dynamic #starter-grid.
  - F14: F5 security invariance (zero ubuntu/remote-executor/Tailscale leaks on web).
"""

from __future__ import annotations

import json
import os
import re
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


HOST_TOKEN = "m2_fixes_host_token_12345678"
ADMIN_EMAIL = "owner@libra.test"


@pytest.fixture()
def m2_client(tmp_path, monkeypatch):
    from core.config_manager import save_local_config_section
    from core.memory import SemanticMemory
    import web.server as ws

    (tmp_path / "config.json").write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": ADMIN_EMAIL,
                "access_token": HOST_TOKEN,
                "allow_guest_trial": True,
            }
        }),
        encoding="utf-8",
    )
    save_local_config_section("web_server", {"access_token": HOST_TOKEN}, project_root=str(tmp_path))

    with patch("core.memory.SemanticMemory.sync_all_to_vault_markdown"), \
         patch("core.memory.SemanticMemory.start_vault_watchdog"):
        mem = SemanticMemory(db_filename=str(tmp_path / "m2_fixes.db"), vault_dir=str(tmp_path / "vault"))

    fake_llm = SimpleNamespace(
        memory=mem,
        host="http://127.0.0.1:11434",
        models={"chat": "qwen3:8b", "router": "qwen3:8b"},
        vram_governor=None,
        scheduler=None,
        monitor=None,
        briefing_engine=None,
        active_user_email="",
        active_user_role="host",
    )

    class FakeHub:
        def __init__(self):
            self.llm = fake_llm

        def plan_or_execute(self, text, *, dry_run=True, client_scope="remote_web", session_id="default"):
            return {"action": "chat"}

        def process_command(self, text, *, client_scope="remote_web", dry_run=False, session_id="default"):
            return {"action": "chat", "voice_response": f"Echo: {text}", "thought_steps": []}

    app = ws.create_app(hub=FakeHub(), config_path=str(tmp_path / "config.json"))
    client = TestClient(app)
    yield SimpleNamespace(
        client=client,
        memory=mem,
        host_headers={"Authorization": f"Bearer {HOST_TOKEN}"},
    )
    mem.close()


def test_f10_profile_has_zero_fabricated_defaults_and_persona_no_rtx5060(m2_client):
    """GET /api/user/profile must never fabricate Basketball/RTX/Kuala Lumpur defaults; PersonaEngine no RTX 5060 Ti."""
    from core.persona import PersonaEngine

    resp = m2_client.client.get("/api/user/profile", headers=m2_client.host_headers)
    assert resp.status_code == 200
    prof = resp.json()["profile"]
    assert "basketball" not in str(prof.get("interests", "")).lower()
    assert "rtx" not in str(prof.get("interests", "")).lower()
    assert prof.get("location", "") == ""
    assert prof.get("interests", "") == ""

    # User can save & later clear interests explicitly
    save_r = m2_client.client.post(
        "/api/user/profile",
        json={"display_name": "Alex", "location": "", "interests": "Robotics", "about_user": "", "custom_instructions": ""},
        headers=m2_client.host_headers,
    )
    assert save_r.status_code == 200
    prof2 = m2_client.client.get("/api/user/profile", headers=m2_client.host_headers).json()["profile"]
    assert prof2["interests"] == "Robotics"

    # PersonaEngine must never fabricate RTX 5060 Ti
    pe = PersonaEngine()
    addon = pe.get_system_prompt_addon()
    assert "5060" not in addon


def test_f7_identity_fast_path_emits_structured_thought_step_and_reply_text(m2_client):
    """Identity Fast-Path SSE must emit thought_step with detail (not malformed thought.steps) and reply_text on done."""
    resp = m2_client.client.post(
        "/api/chat?stream=true",
        json={"prompt": "Who created you?", "synthesize_audio": False},
        headers=m2_client.host_headers,
    )
    assert resp.status_code == 200
    events = []
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))

    ts_evts = [e for e in events if e.get("type") == "thought_step"]
    assert len(ts_evts) >= 1
    assert ts_evts[0]["step"].get("title") == "Identity Matrix"
    assert ts_evts[0]["step"].get("detail")

    done_evts = [e for e in events if e.get("type") == "done"]
    assert len(done_evts) == 1
    assert "Chen Xuan" in done_evts[0].get("reply_text", "")


def test_f9_briefing_yields_to_active_chat_stream():
    """When mark_chat_stream_active() is entered, BriefingAndWorkspaces._synthesize_bullets_with_llm yields immediately."""
    from core.briefing import BriefingAndWorkspaces, is_chat_stream_active, mark_chat_stream_active

    eng = BriefingAndWorkspaces(memory=None, scheduler=None, monitor=None, llm=None)
    assert is_chat_stream_active() is False
    with mark_chat_stream_active():
        assert is_chat_stream_active() is True
        with patch("core.briefing.requests.post") as mock_post:
            res = eng._synthesize_bullets_with_llm({"weather": {"city": "Test", "available": False}})
            assert res == []
            mock_post.assert_not_called()
    assert is_chat_stream_active() is False


def test_f12_suggestions_grounded_and_strictly_owner_isolated(m2_client):
    """GET /api/suggestions requires auth, isolates Guest A vs Guest B vs Host, and returns 3 cards with grounded flag."""
    c = m2_client.client
    # Unauthenticated proxied request rejected with 401
    assert c.get("/api/suggestions", headers={"X-Forwarded-For": "203.0.113.10"}).status_code == 401

    # Host with pinned vault fact gets grounded=True
    m2_client.memory.upsert_semantic_fact("host", "project", "Building autonomous Ubuntu node", category="work", pinned=True, role="host")
    h_sug = c.get("/api/suggestions", headers=m2_client.host_headers)
    assert h_sug.status_code == 200
    h_data = h_sug.json()
    assert h_data["grounded"] is True
    assert len(h_data["suggestions"]) == 3
    assert any(s["source"] == "vault" for s in h_data["suggestions"])

    # Fresh Guest A with zero history gets grounded=False, 3 neutral cards, and ZERO Host vault leaks!
    g1 = c.post("/api/auth/guest-trial", headers={"X-Forwarded-For": "203.0.113.11"}).json()
    g1_hdr = {"Authorization": f"Bearer {g1['token']}", "X-Forwarded-For": "203.0.113.11"}
    g1_sug = c.get("/api/suggestions", headers=g1_hdr).json()
    assert g1_sug["grounded"] is False
    assert len(g1_sug["suggestions"]) == 3
    assert all(s["source"] == "general" for s in g1_sug["suggestions"])
    assert "ubuntu" not in json.dumps(g1_sug).lower()

    # Once Guest A has a message in their own session, Guest A gets grounded=True from recent_thread,
    # while Guest B STILL gets grounded=False and NEVER sees Guest A's prompt!
    m2_client.memory.add_session_message(g1["session_id"], "user", "Explain Rust borrow checker lifetimes cleanly")
    g1_sug2 = c.get("/api/suggestions", headers=g1_hdr).json()
    assert g1_sug2["grounded"] is True
    assert any(s["source"] == "recent_thread" and "Rust borrow checker" in s["prompt"] for s in g1_sug2["suggestions"])

    g2 = c.post("/api/auth/guest-trial", headers={"X-Forwarded-For": "203.0.113.12"}).json()
    g2_hdr = {"Authorization": f"Bearer {g2['token']}", "X-Forwarded-For": "203.0.113.12"}
    g2_sug = c.get("/api/suggestions", headers=g2_hdr).json()
    assert g2_sug["grounded"] is False
    assert "Rust borrow checker" not in json.dumps(g2_sug)


def test_f8_f11_f13_f14_web_static_contracts_and_flexbox_fix():
    """Verifies CSS flexbox fix, flushStreamBuffer, dynamic starter-grid, sw.js cache bump, and F5 invariance."""
    css = open(os.path.join(PROJECT_ROOT, "web", "static", "style.css"), encoding="utf-8").read()
    js = open(os.path.join(PROJECT_ROOT, "web", "static", "app.js"), encoding="utf-8").read()
    html_src = open(os.path.join(PROJECT_ROOT, "web", "static", "index.html"), encoding="utf-8").read()
    sw = open(os.path.join(PROJECT_ROOT, "web", "static", "sw.js"), encoding="utf-8").read()

    # F11: Flexbox collapse prevention & sw.js cache bump
    assert "flex-shrink: 0;" in css
    assert "min-height: 44px;" in css
    assert "min-height: 0;" in css
    assert re.search(r"libra-pwa-v12\.\d+\.\d+", sw)

    # F8: Stream tail flush & clear reset
    assert "function flushStreamBuffer()" in js
    assert "activeStream.rawStreamBuf = ''" in js

    # F10 & F13: Profile interests input & dynamic starter-grid
    assert 'id="prof-interests"' in html_src
    assert 'id="starter-grid"' in html_src
    assert "Kyoto" not in html_src
    assert "loadStarterSuggestions" in js

    # F14 / F5: Zero forbidden Ubuntu/Tailscale strings in web/static/*
    combined = (css + js + html_src).lower()
    for banned in ("ubuntu", "remote-executor", "100.87.162.69", "chenserver"):
        assert banned not in combined, f"F5 violation: found {banned!r} in web/static"
