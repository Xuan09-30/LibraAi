"""
Verification suite for the Libra Web UI Redesign & Auth/Button Fixes:
1. Static assets, no-cache headers on / and /sw.js, test-contract IDs & symbols.
2. Zero dead frontend references (/api/gaming/toggle, renderGamingStatus, showGlobalToast).
3. Zero-loop Google OAuth persistence (/api/auth/providers, GET/POST /api/auth/google-config,
   auto-detection of client_secret*.json, immediate 302 redirect on /auth/google/login).
4. Guest invite token CRUD routes (/api/tokens/guests) with host-only RBAC.
5. Vault fact pinning preserves value text (no wipe-to-empty regression).
"""
import json
import os
import re
import sys
import types
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def _stub_optional_modules(monkeypatch):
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


@pytest.fixture
def web_env(monkeypatch, tmp_path):
    _stub_optional_modules(monkeypatch)
    import web.server as srv

    # Isolate PROJECT_ROOT writes (config.local.json) inside tmp_path
    monkeypatch.setattr(srv, "PROJECT_ROOT", str(tmp_path))

    # Fake in-memory guest tokens + vault store
    guest_tokens = {}
    vault_facts = {
        1: {"id": 1, "entity": "user", "relation": "note", "value": "Prefers clean Studio UI", "category": "preferences", "pinned": False}
    }

    dummy_memory = MagicMock()
    dummy_memory.validate_user_token.return_value = None
    dummy_memory.validate_guest_token.side_effect = (
        lambda tok: {"label": "Tester", "token": tok} if tok == "guest_tok_valid" else None
    )

    def _create_guest(label="Guest", expires_in_days=7):
        tok = f"libra_guest_{len(guest_tokens) + 1}"
        entry = {"token": tok, "label": label, "expires_at": "2026-12-12T00:00:00"}
        guest_tokens[tok] = entry
        return entry

    def _list_guests():
        return list(guest_tokens.values())

    def _revoke_guest(tok):
        return guest_tokens.pop(tok, None) is not None

    def _update_vault(fact_id, value=None, category=None, pinned=None):
        f = vault_facts.get(fact_id)
        if not f:
            return False
        if value is not None:
            f["value"] = value
        if category is not None:
            f["category"] = category
        if pinned is not None:
            f["pinned"] = bool(pinned)
        return True

    dummy_memory.create_guest_token.side_effect = _create_guest
    dummy_memory.list_guest_tokens.side_effect = _list_guests
    dummy_memory.revoke_guest_token.side_effect = _revoke_guest
    dummy_memory.update_vault_fact.side_effect = _update_vault
    dummy_memory.get_vault_facts.side_effect = lambda query=None, category=None: list(vault_facts.values())

    dummy_llm = MagicMock()
    dummy_llm.memory = dummy_memory
    dummy_llm.vram_governor = None
    dummy_llm.model_mgr = None
    dummy_hub = MagicMock()
    dummy_hub.llm = dummy_llm

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": "host@example.com",
                "access_token": "host_master_secret_token",
            },
            "google_oauth": {
                "enabled": False,
                "client_id": "YOUR_GOOGLE_CLIENT_ID.apps.googleusercontent.com",
                "client_secret": "YOUR_GOOGLE_CLIENT_SECRET",
            },
        }),
        encoding="utf-8",
    )

    fake_keyring = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    app = srv.create_app(hub=dummy_hub, config_path=str(cfg_file))
    client = TestClient(app)
    return {
        "client": client,
        "tmp_path": tmp_path,
        "host_headers": {"Authorization": "Bearer host_master_secret_token"},
        "guest_headers": {"Authorization": "Bearer guest_tok_valid"},
        "vault_facts": vault_facts,
    }


def test_static_assets_headers_and_zero_slop_contracts(web_env):
    client = web_env["client"]

    # Root HTML & SW must disable stale caching
    r_html = client.get("/")
    assert r_html.status_code == 200
    assert "no-cache" in (r_html.headers.get("cache-control") or "").lower()

    r_sw = client.get("/sw.js")
    assert r_sw.status_code == 200
    assert "no-cache" in (r_sw.headers.get("cache-control") or "").lower()
    assert re.search(r"libra-pwa-v12\.\d+\.\d+", r_sw.text)

    r_css = client.get("/static/style.css")
    r_tokens = client.get("/static/tokens.css")
    r_js = client.get("/static/app.js")
    r_fav = client.get("/static/favicon.svg")
    assert r_css.status_code == 200
    assert r_tokens.status_code == 200
    assert r_js.status_code == 200
    assert r_fav.status_code == 200

    # Test contracts preserved
    for token in ("#drawer", ".token-hud-btn", "#token-modal"):
        assert token in r_css.text
    for token in ("token-hud-btn", "token-modal", "session-list", "new-chat-btn", "guest-trial-btn", "briefing-modal"):
        assert token in r_html.text
    for token in ("fetchSessions", "switchSession", "fetchTokenSummary", "renderProgressive", "requestAnimationFrame", "RENDER_INTERVAL_MS", "renderProgressive(false)", "renderProgressive(true)"):
        assert token in r_js.text

    # Strict F5 Security Boundary: ZERO Ubuntu Live / remote-executor / Tailscale IP references anywhere in web frontend
    combined_frontend = (r_html.text + "\n" + r_css.text + "\n" + r_tokens.text + "\n" + r_js.text).lower()
    for forbidden in ("ubuntu", "remote-executor", "100.87.162.69", "chenserver"):
        assert forbidden not in combined_frontend, f"Forbidden token '{forbidden}' leaked into public web frontend!"

    # Zero broken dead endpoints or ReferenceErrors in app.js
    for dead in ("/api/gaming/toggle", "renderGamingStatus", "showGlobalToast", "/api/cloudflare/restart"):
        assert dead not in r_js.text

    # Zero purple-on-dark or neon-cyan AI slop accents in tokens/style
    for slop_hex in ("#a855f7", "#c084fc", "#818cf8", "#6366f1", "#00f2fe", "#00ffcc", "#38bdf8"):
        assert slop_hex not in r_tokens.text.lower()
        assert slop_hex not in r_css.text.lower()

    # Single static H1 and editorial Fraunces + DM Sans typography
    assert len(re.findall(r"<h1\b", r_html.text, re.IGNORECASE)) == 1
    assert "Fraunces" in r_html.text and "DM+Sans" in r_html.text
    assert "Fraunces" in r_tokens.text and "DM Sans" in r_tokens.text
    assert "critical-modal-styles" not in r_html.text


def test_google_oauth_persistence_and_no_repeated_prompt(web_env):
    client = web_env["client"]
    host_headers = web_env["host_headers"]
    guest_headers = web_env["guest_headers"]

    # Initially unconfigured -> /api/auth/providers reports google_oauth_ready=False
    r_prov = client.get("/api/auth/providers")
    assert r_prov.status_code == 200
    assert r_prov.json()["google_oauth_ready"] is False

    # Guest cannot read or write Google OAuth config
    assert client.get("/api/auth/google-config", headers=guest_headers).status_code == 403
    assert client.post("/api/auth/google-config", json={"client_id": "x"}, headers=guest_headers).status_code == 403

    # Host saves Google OAuth ONCE
    r_save = client.post(
        "/api/auth/google-config",
        json={"client_id": "1234567890-abc.apps.googleusercontent.com", "client_secret": "GOCSPX-real-secret"},
        headers=host_headers,
    )
    assert r_save.status_code == 200
    assert r_save.json()["configured"] is True

    # Now /api/auth/providers reports ready=True and /auth/google/login redirects straight to Google!
    assert client.get("/api/auth/providers").json()["google_oauth_ready"] is True
    r_login = client.get("/auth/google/login", follow_redirects=False)
    assert r_login.status_code == 302
    assert "accounts.google.com/o/oauth2/v2/auth" in r_login.headers["location"]
    assert "1234567890-abc.apps.googleusercontent.com" in r_login.headers["location"]

    # GET /api/auth/google-config reports status without leaking secret
    r_cfg = client.get("/api/auth/google-config", headers=host_headers)
    assert r_cfg.status_code == 200
    body = r_cfg.json()
    assert body["configured"] is True
    assert body["has_secret"] is True
    assert "GOCSPX-real-secret" not in json.dumps(body)

    # Updating client_id with empty secret preserves existing secret
    r_update = client.post(
        "/api/auth/google-config",
        json={"client_id": "9999999999-xyz.apps.googleusercontent.com", "client_secret": ""},
        headers=host_headers,
    )
    assert r_update.status_code == 200
    assert r_update.json()["has_secret"] is True


def test_google_oauth_autodetects_downloaded_client_secret_json(web_env):
    client = web_env["client"]
    tmp_path = web_env["tmp_path"]

    # Drop a standard Google Cloud downloaded client_secret_*.json file
    secret_file = tmp_path / "client_secret_12345.apps.googleusercontent.com.json"
    secret_file.write_text(
        json.dumps({
            "web": {
                "client_id": "autodetected-id.apps.googleusercontent.com",
                "client_secret": "GOCSPX-auto",
            }
        }),
        encoding="utf-8",
    )

    assert client.get("/api/auth/providers").json()["google_oauth_ready"] is True
    r_login = client.get("/auth/google/login", follow_redirects=False)
    assert r_login.status_code == 302
    assert "autodetected-id.apps.googleusercontent.com" in r_login.headers["location"]


def test_guest_tokens_crud_and_rbac(web_env):
    client = web_env["client"]
    host_headers = web_env["host_headers"]
    guest_headers = web_env["guest_headers"]

    # Guests are blocked
    assert client.get("/api/tokens/guests", headers=guest_headers).status_code == 403
    assert client.post("/api/tokens/guests", json={"label": "Sneaky"}, headers=guest_headers).status_code == 403

    # Host creates, lists, and revokes a guest invite
    r_create = client.post("/api/tokens/guests", json={"label": "Sam", "expires_in_days": 7}, headers=host_headers)
    assert r_create.status_code == 200
    created = r_create.json()
    assert created["token"].startswith("libra_guest_")
    assert f"/?token={created['token']}" in created["invite_url"]

    r_list = client.get("/api/tokens/guests", headers=host_headers)
    assert r_list.status_code == 200
    assert len(r_list.json()["tokens"]) == 1

    r_del = client.delete(f"/api/tokens/guests/{created['token']}", headers=host_headers)
    assert r_del.status_code == 200
    assert client.get("/api/tokens/guests", headers=host_headers).json()["tokens"] == []


def test_vault_pin_preserves_fact_text(web_env):
    client = web_env["client"]
    host_headers = web_env["host_headers"]
    vault_facts = web_env["vault_facts"]

    r_pin = client.put("/api/vault/1", json={"pinned": True}, headers=host_headers)
    assert r_pin.status_code == 200
    assert vault_facts[1]["pinned"] is True
    assert vault_facts[1]["value"] == "Prefers clean Studio UI"


def test_gaming_mode_endpoint_works_for_host_and_blocks_guest(web_env):
    client = web_env["client"]
    assert client.post("/api/gaming/mode", json={"mode": "on", "dry_run": True}, headers=web_env["guest_headers"]).status_code == 403
    r = client.post("/api/gaming/mode", json={"mode": "on", "dry_run": True}, headers=web_env["host_headers"])
    assert r.status_code == 200
    assert r.json()["override_mode"] == "on"
