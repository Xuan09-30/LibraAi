"""
Focused verification tests for permanent Tailscale Funnel `public_url` support,
Google OAuth callback generation behind reverse proxies, Day 6 S7 WebSocket Origin
validation for `*.ts.net` / `public_url`, and removal of unused ngrok / Cloudflare
Quick Tunnel code.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

FUNNEL_URL = "https://libra-beta.note-loggerhead.ts.net"


def _make_funnel_client(tmp_path, monkeypatch, *, public_url: str = FUNNEL_URL, host_token: str = "funnel-host-secret-2026"):
    import web.server as srv
    from core.memory import SemanticMemory

    fake_keyring = {
        ("libra_google_oauth", "client_id"): "123456789-test.apps.googleusercontent.com",
        ("libra_google_oauth", "client_secret"): "GOCSPX-test-secret",
    }
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "public_url": public_url,
                "admin_email": "host@libra.local",
                "access_token": host_token,
            },
            "google_oauth": {"enabled": True},
        }),
        encoding="utf-8",
    )

    mem = SemanticMemory(db_path=str(tmp_path / "funnel_test.db"))
    fake_llm = SimpleNamespace(
        memory=mem,
        dispatcher=None,
        model_manager=None,
        document_rag=None,
        vram_governor=None,
    )
    fake_hub = SimpleNamespace(
        llm=fake_llm,
        process_command=lambda *a, **kw: {"status": "success", "voice_response": "ok"},
    )
    app = srv.create_app(hub=fake_hub, config_path=str(cfg_file))
    return TestClient(app), host_token


def test_no_ngrok_or_cloudflared_tunnel_code_in_config_or_server():
    import web.server as srv

    cfg = json.loads((Path(PROJECT_ROOT) / "config.json").read_text(encoding="utf-8"))
    assert "ngrok" not in cfg
    assert "public_url" in cfg["web_server"]

    assert not hasattr(srv, "ensure_ngrok_tunnel")
    assert not hasattr(srv, "ensure_cloudflare_tunnel")
    assert not hasattr(srv, "activate_public_tunnel")
    assert not hasattr(srv, "stop_public_tunnel")
    assert hasattr(srv, "detect_tailscale_funnel_url")
    assert hasattr(srv, "get_public_companion_url")


def test_google_oauth_callback_and_invite_url_use_public_url(tmp_path, monkeypatch):
    client, host_token = _make_funnel_client(tmp_path, monkeypatch, public_url=FUNNEL_URL)
    headers = {"Authorization": f"Bearer {host_token}"}

    # 1. /api/auth/google-config reports exact Tailscale Funnel callback URI
    cfg_resp = client.get("/api/auth/google-config", headers=headers)
    assert cfg_resp.status_code == 200
    assert cfg_resp.json()["configured"] is True
    assert cfg_resp.json()["redirect_uri"] == f"{FUNNEL_URL}/auth/google/callback"

    # 2. /auth/google/login redirects to Google with exact Tailscale Funnel redirect_uri
    login_resp = client.get("/auth/google/login", follow_redirects=False)
    assert login_resp.status_code == 302
    loc = login_resp.headers["location"]
    parsed = urllib.parse.urlparse(loc)
    qs = urllib.parse.parse_qs(parsed.query)
    assert qs["redirect_uri"] == [f"{FUNNEL_URL}/auth/google/callback"]

    # 3. Guest invite links use permanent Tailscale Funnel URL
    inv = client.post("/api/tokens/guests", headers=headers, json={"label": "Alex", "expires_in_days": 7})
    assert inv.status_code == 200
    assert inv.json()["invite_url"].startswith(f"{FUNNEL_URL}/?token=")


def test_google_oauth_callback_respects_x_forwarded_headers_without_public_url(tmp_path, monkeypatch):
    client, host_token = _make_funnel_client(tmp_path, monkeypatch, public_url="")
    proxy_headers = {
        "Authorization": f"Bearer {host_token}",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "libra-beta.note-loggerhead.ts.net",
    }

    cfg_resp = client.get("/api/auth/google-config", headers=proxy_headers)
    assert cfg_resp.status_code == 200
    assert cfg_resp.json()["redirect_uri"] == f"{FUNNEL_URL}/auth/google/callback"

    login_resp = client.get(
        "/auth/google/login",
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "libra-beta.note-loggerhead.ts.net",
        },
        follow_redirects=False,
    )
    assert login_resp.status_code == 302
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(login_resp.headers["location"]).query)
    assert qs["redirect_uri"] == [f"{FUNNEL_URL}/auth/google/callback"]
    assert "secure" in login_resp.headers.get("set-cookie", "").lower()


def test_ws_origin_allows_tailscale_funnel_and_blocks_evil_origin(tmp_path, monkeypatch):
    client, host_token = _make_funnel_client(tmp_path, monkeypatch, public_url=FUNNEL_URL)

    # Allowed Tailscale Funnel Origin succeeds
    with client.websocket_connect(
        f"/api/ws?token={host_token}",
        headers={"Origin": FUNNEL_URL},
    ) as ws:
        assert ws is not None

    # Disallowed cross-site Origin is still blocked (S7 invariant intact)
    with pytest.raises(Exception):
        with client.websocket_connect(
            f"/api/ws?token={host_token}",
            headers={"Origin": "https://evil-attacker.example.com"},
        ):
            pass


def test_detect_tailscale_funnel_url_parses_status_output(monkeypatch):
    import subprocess
    import web.server as srv

    fake_proc = SimpleNamespace(
        returncode=0,
        stdout="https://libra-beta.note-loggerhead.ts.net (Funnel on)\n|-- / proxy http://127.0.0.1:8765\n",
        stderr="",
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: fake_proc)
    assert srv.detect_tailscale_funnel_url(force_refresh=True) == FUNNEL_URL
