"""
M2 Web Backend Security, Friend-Try Guest API & Ubuntu-on-Web Removal Verification Suite (F5, F6, F7, F8).
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from core.briefing import BriefingAndWorkspaces
from core.memory import MemoryCore
from web.server import create_app


HOST_TOKEN = "m2_host_master_token_9876543210"
ADMIN_EMAIL = "owner@libra.local"


@pytest.fixture()
def m2_env(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": ADMIN_EMAIL,
                "access_token": HOST_TOKEN,
                "allow_guest_trial": True,
            },
            "github": {
                "enabled": False,
                "repo": "REDACTED/LibraAi",
                "token": "YOUR_GITHUB_TOKEN",
            },
        }),
        encoding="utf-8",
    )

    mem = MemoryCore(db_path=str(tmp_path / "m2_mem.db"))
    briefing = BriefingAndWorkspaces(
        scheduler=None,
        monitor=None,
        memory=mem,
        dispatcher=None,
        model_mgr=None,
        file_mgr=None,
        llm=None,
    )
    monkeypatch.setattr("core.briefing.requests.get", MagicMock(side_effect=OSError("offline")))
    monkeypatch.setattr("core.briefing.requests.post", MagicMock(side_effect=OSError("offline")))

    dummy_llm = SimpleNamespace(
        memory=mem,
        briefing_engine=briefing,
        briefing_and_workspaces=briefing,
        gui_control=SimpleNamespace(is_remote=True),
        last_token_metrics={"input_tokens": 5, "output_tokens": 10, "tokens_per_sec": 30.0},
        active_user_email="",
        active_user_role="",
        tts=None,
        stt=None,
        file_mgr=None,
        document_rag=None,
    )

    def _fake_process(prompt, client_scope="remote_web", dry_run=False, session_id="default"):
        return {
            "status": "success",
            "voice_response": f"Echo ({client_scope}): {prompt}",
            "action": "chat",
            "token_metrics": {"input_tokens": 5, "output_tokens": 10, "tokens_per_sec": 30.0},
        }

    dummy_hub = SimpleNamespace(
        llm=dummy_llm,
        process_command=_fake_process,
        plan_or_execute=lambda *a, **kw: {"action": "chat"},
        REMOTE_SANDBOX_PATTERNS=[],
    )

    app = create_app(hub=dummy_hub, config_path=str(cfg_path))
    client = TestClient(app)
    return SimpleNamespace(
        app=app,
        client=client,
        memory=mem,
        cfg_path=cfg_path,
        tmp_path=tmp_path,
        host_headers={"Authorization": f"Bearer {HOST_TOKEN}"},
    )


def test_f5_ubuntu_routes_removed_404(m2_env):
    c = m2_env.client
    assert c.get("/api/remote-executor/status", headers=m2_env.host_headers).status_code == 404
    assert c.post("/api/remote-executor/launch-browser", headers=m2_env.host_headers).status_code == 404


def test_f7_guest_trial_and_providers_contract(m2_env):
    c = m2_env.client

    prov = c.get("/api/auth/providers").json()
    for key in ("google", "github", "email_otp", "localhost_auto", "guest_trial"):
        assert key in prov
    assert prov["guest_trial"] is True

    # Mint 24h sandboxed guest trial
    g_resp = c.post("/api/auth/guest-trial")
    assert g_resp.status_code == 200
    g_data = g_resp.json()
    assert g_data["role"] == "guest"
    assert g_data["email"].endswith("@guest.libra.local")
    assert g_data["token"].startswith("libra_guest_")
    assert g_data["session_id"]

    # Cookie must be HttpOnly
    set_cookie = g_resp.headers.get("set-cookie", "")
    assert "httponly" in set_cookie.lower()

    guest_headers = {"Authorization": f"Bearer {g_data['token']}"}
    me_guest = c.get("/api/auth/me", headers=guest_headers).json()
    assert me_guest["authenticated"] is True
    assert me_guest["role"] == "guest"
    assert me_guest["is_host"] is False
    assert "tunnel_url" not in me_guest

    # Host can disable guest trials -> subsequent trial returns 403
    toggle_off = c.post("/api/auth/guest-trial/config", json={"enabled": False}, headers=m2_env.host_headers)
    assert toggle_off.status_code == 200
    assert c.post("/api/auth/guest-trial").status_code == 403
    assert c.get("/api/auth/providers").json()["guest_trial"] is False


def test_f6_critical_auth_and_rbac_hardening(m2_env):
    c = m2_env.client

    # 1. /api/auth/google-login rejects unverified email/JWT
    assert c.post("/api/auth/google-login", json={"email": ADMIN_EMAIL}).status_code == 401
    assert c.post("/api/auth/google-login", json={"credential": "a.b"}).status_code == 401

    # 2. /api/auth/send-code never returns dev_code or totp_secret
    sc = c.post("/api/auth/send-code", json={"email": "newfriend@example.com", "mode": "signup"})
    assert sc.status_code == 200
    sc_data = sc.json()
    assert sc_data.get("dev_code") is None
    assert "totp_secret" not in sc_data

    # 3. /auth/github/pat-login rejects plain username bypass
    pat_res = c.post("/auth/github/pat-login", data={"token": "REDACTED"})
    assert pat_res.status_code == 401

    # 4. /api/assets/{cat}/{file} and /api/bugs/screenshot/{id} require auth + category allowlist
    assert c.get("/api/assets/plots/test.png").status_code == 401
    assert c.get("/api/assets/vault/secret.md", headers=m2_env.host_headers).status_code == 403
    assert c.get("/api/bugs/screenshot/bug_123").status_code == 401

    # 5. Host-only RBAC for Guest
    g = c.post("/api/auth/guest-trial").json()
    gh = {"Authorization": f"Bearer {g['token']}"}
    for ep in (
        "/api/briefing",
        "/api/vault",
        "/api/vitals",
        "/api/trust/pending",
        "/api/tokens/summary",
        "/api/github/config",
        "/api/auth/google-config",
        "/api/tokens/guests",
        "/api/users",
    ):
        resp = c.get(ep, headers=gh)
        assert resp.status_code == 403, f"Expected 403 on {ep} for guest, got {resp.status_code}"

    # Pre-validation Host RBAC: non-Host must get 403 (not 422) even on mismatched/empty body
    assert c.post("/api/bridge/drop", json={"text": "nope"}, headers=gh).status_code == 403
    assert c.post("/api/trust/confirm", json={"action_id": "1"}, headers=gh).status_code == 403
    assert c.post("/api/trust/undo", json={"action_id": "1"}, headers=gh).status_code == 403
    # Forged alg=none JWT with 3 dot-separated parts must return 401
    forged_none = "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0.eyJlbWFpbCI6Im93bmVyQGV4YW1wbGUuY29tIn0.sig"
    assert c.post("/api/auth/google-login", json={"credential": forged_none}).status_code == 401

    # 6. OAuth callback rejects missing/mismatched CSRF state
    assert c.get("/auth/google/callback?code=abc&state=forged").status_code == 400
    assert c.get("/auth/github/callback?code=abc&state=forged").status_code == 400


def test_f6_session_ownership_isolation_and_export(m2_env):
    c = m2_env.client
    g1 = c.post("/api/auth/guest-trial").json()
    g2 = c.post("/api/auth/guest-trial").json()
    h1 = {"Authorization": f"Bearer {g1['token']}"}
    h2 = {"Authorization": f"Bearer {g2['token']}"}

    # Guest 1 cannot read/export/patch/delete/chat/voice into Guest 2's session or Host's 'default'
    sid2 = g2["session_id"]
    assert c.get(f"/api/sessions/{sid2}", headers=h1).status_code == 403
    assert c.get(f"/api/sessions/{sid2}/export", headers=h1).status_code == 403
    assert c.patch(f"/api/sessions/{sid2}", json={"title": "Hijacked"}, headers=h1).status_code == 403
    assert c.delete(f"/api/sessions/{sid2}", headers=h1).status_code == 403
    assert c.post("/api/chat", json={"prompt": "hi", "session_id": sid2}, headers=h1).status_code == 403
    assert c.post(
        "/api/voice",
        files={"audio": ("clip.wav", b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio/wav")},
        data={"session_id": sid2},
        headers=h1,
    ).status_code == 403
    assert c.get("/api/sessions/default", headers=h1).status_code == 403
    assert c.post("/api/chat", json={"prompt": "hi", "session_id": "default"}, headers=h1).status_code == 403
    assert c.post(
        "/api/voice",
        files={"audio": ("clip.wav", b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio/wav")},
        data={"session_id": "default"},
        headers=h1,
    ).status_code == 403

    # Guest 2 can export their own session cleanly
    exp = c.get(f"/api/sessions/{sid2}/export", headers=h2)
    assert exp.status_code == 200
    assert "text/markdown" in exp.headers.get("content-type", "")


def test_f6_websocket_auth_enforced_close_1008(m2_env):
    from starlette.websockets import WebSocketDisconnect
    c = m2_env.client
    # Unauthenticated WS connection must close immediately with policy violation 1008
    with c.websocket_connect("/ws") as ws:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_json()
        assert exc_info.value.code == 1008

    # Authenticated host WS works
    with c.websocket_connect(f"/ws?token={HOST_TOKEN}") as ws:
        welcome = ws.receive_json()
        assert welcome["type"] == "welcome"
        assert welcome["role"] == "host"
        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong["type"] == "pong"


def test_f6_svg_xss_attachment_and_payload_caps(m2_env):
    c = m2_env.client
    g = c.post("/api/auth/guest-trial").json()
    gh = {"Authorization": f"Bearer {g['token']}"}

    # S11 Security Invariant: SVG uploads are rejected outright (400) to prevent XSS
    up_svg = c.post(
        "/api/upload",
        files={"file": ("evil.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml")},
        headers=gh,
    )
    assert up_svg.status_code == 400

    # Allowed document upload still serves with X-Content-Type-Options: nosniff
    up = c.post(
        "/api/upload",
        files={"file": ("notes.txt", b"safe text", "text/plain")},
        headers=gh,
    )
    assert up.status_code == 200
    dl = c.get(up.json()["preview_url"], headers=gh)
    assert dl.status_code == 200
    assert dl.headers.get("x-content-type-options") == "nosniff"

    # TTS payload cap
    assert c.post("/api/tts", json={"text": "x" * 5000}, headers=gh).status_code == 413


def test_f8_async_briefing_and_real_vitals(m2_env):
    c = m2_env.client
    b = c.get("/api/briefing?force=true", headers=m2_env.host_headers)
    assert b.status_code == 200
    card = b.json()
    assert len(card["bullets"]) == 3
    assert "telemetry" in card
    assert card["telemetry"]["weather"]["available"] is False

    v = c.get("/api/vitals", headers=m2_env.host_headers)
    assert v.status_code == 200
    vdata = v.json()
    assert vdata["gpu"]["name"] != "NVIDIA GeForce RTX 5060 Ti"
    assert vdata["vram_total_mb"] != 16311


def test_tailscale_funnel_public_url_resolution(monkeypatch, tmp_path):
    import json
    import web.server as srv

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({"web_server": {"port": 8765, "public_url": "https://libra-beta.note-loggerhead.ts.net/"}}),
        encoding="utf-8",
    )
    assert srv.get_public_companion_url(config_path=str(cfg_file), detect_tailscale=False) == "https://libra-beta.note-loggerhead.ts.net"

    cfg_empty = tmp_path / "config_empty.json"
    cfg_empty.write_text(json.dumps({"web_server": {"port": 8765, "public_url": ""}}), encoding="utf-8")
    monkeypatch.setattr(srv, "detect_tailscale_funnel_url", lambda **kw: "https://auto-node.tail123.ts.net")
    assert srv.get_public_companion_url(config_path=str(cfg_empty), detect_tailscale=True) == "https://auto-node.tail123.ts.net"
    assert not hasattr(srv, "ensure_ngrok_tunnel")
    assert not hasattr(srv, "ensure_cloudflare_tunnel")
