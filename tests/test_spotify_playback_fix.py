import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.llm import LocalLLM
from core.vram_governor import get_vram_governor
from tools.connectors.base import ActionAuditLogger
from tools.connectors.spotify_connector import SpotifyConnector
from tools.spotify_agent import (
    SPOTIFY_REQUIRED_SCOPES,
    KeyringSpotifyCacheHandler,
    SpotifyAgent,
    validate_spotify_redirect_uri,
)


class FakeSpotifyError(Exception):
    def __init__(self, http_status: int, message: str, reason: str = ""):
        super().__init__(message)
        self.http_status = http_status
        self.reason = reason


@pytest.fixture(autouse=True)
def reset_gaming_mode():
    gov = get_vram_governor()
    gov.stop()
    gov.set_override_mode("off", dry_run=True)
    yield gov
    gov.set_override_mode("auto", dry_run=True)
    gov.gaming_lite_mode = False


def _daft_punk_search_response():
    return {
        "artists": {
            "items": [
                {
                    "name": "Daft Punk",
                    "uri": "spotify:artist:4tZwfgrHOc3mvqYlEYSvVi",
                    "popularity": 86,
                }
            ]
        },
        "tracks": {
            "items": [
                {
                    "name": "Get Lucky",
                    "uri": "spotify:track:2Foc5Q5nqNiosCNqttzHof",
                    "artists": [{"name": "Daft Punk", "uri": "spotify:artist:4tZwfgrHOc3mvqYlEYSvVi"}],
                    "popularity": 85,
                }
            ]
        },
    }


def _daft_punk_playing_response():
    return {
        "is_playing": True,
        "context": {"uri": "spotify:artist:4tZwfgrHOc3mvqYlEYSvVi"},
        "item": {
            "name": "One More Time",
            "uri": "spotify:track:0DiWol3AO6WpXZgp0goxAV",
            "artists": [{"name": "Daft Punk", "uri": "spotify:artist:4tZwfgrHOc3mvqYlEYSvVi"}],
        },
        "device": {"id": "pc-1", "name": "GAMING-PC", "type": "Computer", "is_active": True},
    }


# ------------------------------------------------------------------------------
# 1. Exact bug repro: "search Spotify for Daft Punk and play it"
# ------------------------------------------------------------------------------
def test_search_spotify_for_daft_punk_and_play_it_routes_and_verifies(tmp_path):
    mock_sp = MagicMock()
    mock_sp.devices.return_value = {
        "devices": [{"id": "pc-1", "name": "GAMING-PC", "type": "Computer", "is_active": True, "is_restricted": False}]
    }
    mock_sp.search.return_value = _daft_punk_search_response()
    mock_sp.current_playback.return_value = _daft_punk_playing_response()

    llm = LocalLLM()
    sp_conn = llm.connector_registry.get_connector("spotify")
    orig_agent = sp_conn.agent
    test_agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None, local_hostname="GAMING-PC")
    sp_conn.agent = test_agent
    llm.spotify_agent = test_agent
    try:
        res = llm.plan("search Spotify for Daft Punk and play it", dry_run=False)
        assert res["status"] == "success"
        assert res["action"] == "play"
        assert res["verified"] is True
        assert "Daft Punk" in res["voice_response"]
        assert "Playing" in res["voice_response"]
        # Must search for "Daft Punk" (NOT "Daft Punk and play it") and start artist playback on pc-1
        mock_sp.search.assert_called_with(q="Daft Punk", limit=5, type="track,artist")
        mock_sp.start_playback.assert_called_with(
            device_id="pc-1",
            context_uri="spotify:artist:4tZwfgrHOc3mvqYlEYSvVi",
        )
        mock_sp.current_playback.assert_called()

        # Pure search without "and play" still routes to search
        res_search = llm.plan("search Spotify for Daft Punk", dry_run=True)
        assert res_search["action"] == "search"
        assert res_search["query"] == "Daft Punk"
    finally:
        sp_conn.agent = orig_agent
        llm.spotify_agent = orig_agent


# ------------------------------------------------------------------------------
# 2. No active device -> launches desktop app + polls -> succeeds & verifies
# ------------------------------------------------------------------------------
def test_no_device_launches_desktop_polls_transfers_and_verifies():
    mock_sp = MagicMock()
    # First call: no devices; poll 1: still empty; poll 2: PC appears (inactive)
    mock_sp.devices.side_effect = [
        {"devices": []},
        {"devices": []},
        {
            "devices": [
                {"id": "pc-1", "name": "GAMING-PC", "type": "Computer", "is_active": False, "is_restricted": False}
            ]
        },
    ]
    mock_sp.search.return_value = _daft_punk_search_response()
    mock_sp.current_playback.return_value = _daft_punk_playing_response()

    launch_calls = []
    sleeps = []
    agent = SpotifyAgent(
        sp_client=mock_sp,
        sleep_fn=lambda s: sleeps.append(s),
        desktop_launcher=lambda: (launch_calls.append(True) or True),
        local_hostname="GAMING-PC",
    )

    res = agent.api_play(query="Daft Punk")
    assert len(launch_calls) == 1
    assert res["status"] == "success"
    assert res["verified"] is True
    assert res["device"] == "GAMING-PC"
    mock_sp.transfer_playback.assert_called_once_with(device_id="pc-1", force_play=False)
    mock_sp.start_playback.assert_called_once_with(
        device_id="pc-1",
        context_uri="spotify:artist:4tZwfgrHOc3mvqYlEYSvVi",
    )
    assert any(s == 1.0 for s in sleeps)


def test_no_device_poll_timeout_reports_honest_error():
    mock_sp = MagicMock()
    mock_sp.devices.return_value = {"devices": []}

    launch_calls = []
    agent = SpotifyAgent(
        sp_client=mock_sp,
        sleep_fn=lambda _: None,
        desktop_launcher=lambda: (launch_calls.append(True) or True),
        local_hostname="GAMING-PC",
    )

    res = agent.api_play(query="Daft Punk")
    assert len(launch_calls) == 1
    assert res["status"] == "no_active_device"
    assert res["verified"] is False
    assert "playing" not in res["voice_response"].lower()
    mock_sp.start_playback.assert_not_called()


# ------------------------------------------------------------------------------
# 3. Inactive PC device preferred over active phone -> transfers playback to PC
# ------------------------------------------------------------------------------
def test_prefers_local_pc_device_over_phone_and_transfers_playback():
    mock_sp = MagicMock()
    mock_sp.devices.return_value = {
        "devices": [
            {"id": "phone-1", "name": "iPhone", "type": "Smartphone", "is_active": True, "is_restricted": False},
            {"id": "pc-home", "name": "XUAN-DESKTOP", "type": "Computer", "is_active": False, "is_restricted": False},
        ]
    }
    mock_sp.search.return_value = _daft_punk_search_response()
    mock_sp.current_playback.return_value = _daft_punk_playing_response()

    agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None, local_hostname="XUAN-DESKTOP")
    res = agent.api_play(query="Daft Punk")

    assert res["status"] == "success"
    assert res["verified"] is True
    assert res["device"] == "XUAN-DESKTOP"
    mock_sp.transfer_playback.assert_called_once_with(device_id="pc-home", force_play=False)
    mock_sp.start_playback.assert_called_once_with(
        device_id="pc-home",
        context_uri="spotify:artist:4tZwfgrHOc3mvqYlEYSvVi",
    )


# ------------------------------------------------------------------------------
# 4. Token expired (401) & Missing scope (403 + proactive keyring check)
# ------------------------------------------------------------------------------
def test_token_expired_401_is_reported_honestly_without_leaking_token(tmp_path):
    mock_sp = MagicMock()
    mock_sp.devices.side_effect = FakeSpotifyError(
        401, "http status: 401 - The access token expired (Bearer SUPER_SECRET_TOK_12345)"
    )

    audit_path = str(tmp_path / "sp_401.jsonl")
    agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None)
    conn = SpotifyConnector(
        spotify_agent=agent,
        profile_root=str(tmp_path / "profiles"),
        audit_logger=ActionAuditLogger(log_path=audit_path),
    )

    res = conn.execute_tool("spotify_control", {"action": "play", "query": "Daft Punk"})
    assert res["status"] == "auth_expired"
    assert res["verified"] is False
    assert "expired" in res["voice_response"].lower()
    assert "SUPER_SECRET_TOK_12345" not in json.dumps(res)
    with open(audit_path, "r", encoding="utf-8") as f:
        assert "SUPER_SECRET_TOK_12345" not in f.read()


def test_missing_scope_403_and_proactive_keyring_scope_check():
    # A. HTTP 403 from Spotify API
    mock_sp = MagicMock()
    mock_sp.devices.side_effect = FakeSpotifyError(403, "Insufficient client scope")
    agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None)
    res_403 = agent.api_play(query="Daft Punk")
    assert res_403["status"] == "auth_scope_error"
    assert res_403["verified"] is False
    assert "user-read-currently-playing" in res_403["voice_response"]

    # B. Proactive pre-flight scope check on cached keyring token (prevents Spotipy stdin hang)
    fake_store = {
        ("LibraAi_Spotify", "client_id"): "cid_123",
        ("LibraAi_Spotify", "client_secret"): "csec_123",
        ("LibraAi_Spotify", "redirect_uri"): "http://127.0.0.1:8888/callback",
        ("LibraAi_Spotify", "oauth_token"): json.dumps({
            "access_token": "tok_abc",
            "refresh_token": "ref_xyz",
            # Missing user-read-currently-playing!
            "scope": "user-read-playback-state user-modify-playback-state",
        }),
    }
    fake_kr = MagicMock()
    fake_kr.get_password.side_effect = lambda svc, k: fake_store.get((svc, k))
    with patch("tools.spotify_agent.keyring", fake_kr), patch("tools.spotify_agent.KEYRING_AVAILABLE", True):
        real_agent = SpotifyAgent(sp_client=None, sleep_fn=lambda _: None)
        res_missing = real_agent.api_play(query="Daft Punk")
        assert res_missing["status"] == "auth_scope_error"
        assert "user-read-currently-playing" in res_missing["missing_scopes"]


# ------------------------------------------------------------------------------
# 5. Redirect URI validation (127.0.0.1 required, localhost rejected)
# ------------------------------------------------------------------------------
def test_redirect_uri_localhost_rejected_and_normalized(tmp_path):
    ok_bad, msg_bad = validate_spotify_redirect_uri("http://localhost:8888/callback")
    assert ok_bad is False
    assert "127.0.0.1" in msg_bad

    ok_good, msg_good = validate_spotify_redirect_uri("http://127.0.0.1:8888/callback")
    assert ok_good is True
    assert msg_good == ""

    # store_credentials_in_keyring auto-normalizes localhost -> 127.0.0.1
    saved = {}
    fake_kr = MagicMock()
    fake_kr.set_password.side_effect = lambda svc, k, v: saved.__setitem__(k, v)
    fake_kr.get_password.side_effect = lambda svc, k: saved.get(k)
    with patch("tools.spotify_agent.keyring", fake_kr), patch("tools.spotify_agent.KEYRING_AVAILABLE", True):
        SpotifyAgent.store_credentials_in_keyring("cid", "csec", "http://localhost:8888/callback")
        assert saved["redirect_uri"] == "http://127.0.0.1:8888/callback"

    # Health check flags a bad localhost redirect URI if stored manually
    bad_store = {
        ("LibraAi_Spotify", "client_id"): "cid",
        ("LibraAi_Spotify", "client_secret"): "csec",
        ("LibraAi_Spotify", "redirect_uri"): "http://localhost:8888/callback",
    }
    fake_kr2 = MagicMock()
    fake_kr2.get_password.side_effect = lambda svc, k: bad_store.get((svc, k))
    with patch("tools.spotify_agent.keyring", fake_kr2), patch("tools.spotify_agent.KEYRING_AVAILABLE", True):
        ag = SpotifyAgent(sp_client=None, sleep_fn=lambda _: None)
        conn = SpotifyConnector(
            spotify_agent=ag,
            profile_root=str(tmp_path / "profiles"),
            audit_logger=ActionAuditLogger(log_path=str(tmp_path / "hc.jsonl")),
        )
        hc = conn.health_check()
        assert hc["status"] == "degraded"
        assert hc["redirect_uri_valid"] is False
        assert any(b["selector"] == "redirect_uri" for b in hc["broken_selectors"])


# ------------------------------------------------------------------------------
# 6. Ambiguous search match -> asks user -> follow-up plays chosen URI
# ------------------------------------------------------------------------------
def test_ambiguous_search_asks_user_and_disambiguation_plays_selected_uri():
    mock_sp = MagicMock()
    mock_sp.devices.return_value = {
        "devices": [{"id": "pc-1", "name": "GAMING-PC", "type": "Computer", "is_active": True, "is_restricted": False}]
    }
    mock_sp.search.return_value = {
        "artists": {"items": []},
        "tracks": {
            "items": [
                {
                    "name": "Hello",
                    "uri": "spotify:track:adele_hello",
                    "artists": [{"name": "Adele"}],
                    "popularity": 84,
                },
                {
                    "name": "Hello",
                    "uri": "spotify:track:lionel_hello",
                    "artists": [{"name": "Lionel Richie"}],
                    "popularity": 78,
                },
            ]
        },
    }
    mock_sp.current_playback.return_value = {
        "is_playing": True,
        "item": {
            "name": "Hello",
            "uri": "spotify:track:lionel_hello",
            "artists": [{"name": "Lionel Richie"}],
        },
    }

    llm = LocalLLM()
    sp_conn = llm.connector_registry.get_connector("spotify")
    orig_agent = sp_conn.agent
    test_agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None, local_hostname="GAMING-PC")
    sp_conn.agent = test_agent
    llm.spotify_agent = test_agent
    try:
        r1 = llm.plan("search Spotify for Hello and play it", dry_run=False)
        assert r1["status"] == "ambiguous"
        assert len(r1["matches"]) == 2
        assert "<<<UNTRUSTED_EXTERNAL_DATA" in r1["untrusted_content"]
        assert "which one" in r1["voice_response"].lower()
        mock_sp.start_playback.assert_not_called()

        # User chooses the second match
        r2 = llm.plan("the second one", dry_run=False)
        assert r2["status"] == "success"
        assert r2["verified"] is True
        mock_sp.start_playback.assert_called_once_with(device_id="pc-1", uris=["spotify:track:lionel_hello"])
        assert "Lionel Richie" in r2["voice_response"]
    finally:
        sp_conn.agent = orig_agent
        llm.spotify_agent = orig_agent


# ------------------------------------------------------------------------------
# 7. Verification failing -> NEVER claims "Playing X"
# ------------------------------------------------------------------------------
def test_verification_failing_never_reports_false_success():
    mock_sp = MagicMock()
    mock_sp.devices.return_value = {
        "devices": [{"id": "pc-1", "name": "GAMING-PC", "type": "Computer", "is_active": True, "is_restricted": False}]
    }
    mock_sp.search.return_value = _daft_punk_search_response()

    agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None, local_hostname="GAMING-PC")

    # Case A: GET /me/player returns is_playing=False (paused)
    mock_sp.current_playback.return_value = {"is_playing": False, "item": {"name": "One More Time"}}
    mock_sp.currently_playing.return_value = {"is_playing": False, "item": {"name": "One More Time"}}
    res_paused = agent.api_play(query="Daft Punk")
    assert res_paused["status"] == "verification_failed"
    assert res_paused["verified"] is False
    assert not res_paused["voice_response"].startswith("Playing ")

    # Case B: GET /me/player returns None (no active session)
    mock_sp.current_playback.return_value = None
    mock_sp.currently_playing.return_value = None
    res_none = agent.api_play(query="Daft Punk")
    assert res_none["status"] == "verification_failed"
    assert res_none["verified"] is False

    # Case C: GET /me/player returns completely different artist playing
    mock_sp.current_playback.return_value = {
        "is_playing": True,
        "context": {"uri": "spotify:artist:other"},
        "item": {"name": "Wrong Song", "uri": "spotify:track:wrong", "artists": [{"name": "Other Artist"}]},
    }
    res_wrong = agent.api_play(query="Daft Punk")
    assert res_wrong["status"] == "verification_failed"
    assert res_wrong["verified"] is False
    assert "Wrong Song" in res_wrong["voice_response"]


def test_queue_verification_succeeds_and_fails_honestly():
    mock_sp = MagicMock()
    mock_sp.devices.return_value = {
        "devices": [{"id": "pc-1", "name": "GAMING-PC", "type": "Computer", "is_active": True, "is_restricted": False}]
    }
    mock_sp.search.return_value = {
        "tracks": {
            "items": [
                {
                    "name": "Get Lucky",
                    "uri": "spotify:track:2Foc5Q5nqNiosCNqttzHof",
                    "artists": [{"name": "Daft Punk"}],
                }
            ]
        }
    }

    agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None, local_hostname="GAMING-PC")

    # Verified in queue
    mock_sp.queue.return_value = {"queue": [{"uri": "spotify:track:2Foc5Q5nqNiosCNqttzHof"}]}
    r_ok = agent.api_queue(query="Get Lucky")
    assert r_ok["status"] == "success" and r_ok["verified"] is True

    # Missing from queue -> verification_failed
    mock_sp.queue.return_value = {"queue": [{"uri": "spotify:track:other"}]}
    mock_sp.current_playback.return_value = {"is_playing": True, "item": {"uri": "spotify:track:other"}}
    r_fail = agent.api_queue(query="Get Lucky")
    assert r_fail["status"] == "verification_failed" and r_fail["verified"] is False


# ------------------------------------------------------------------------------
# 8. Hard rules: no keybd_event in SpotifyAgent, no Playwright, Gaming Mode off
# ------------------------------------------------------------------------------
def test_spotify_hard_rules_no_keybd_event_no_playwright_and_gaming_mode_block(tmp_path):
    # A. Zero executable keybd_event / SendInput / ctypes.windll calls in tools/spotify_agent.py
    import ast
    with open(os.path.join(PROJECT_ROOT, "tools", "spotify_agent.py"), "r", encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    attr_names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert "keybd_event" not in attr_names
    assert "SendInput" not in attr_names
    assert "windll" not in attr_names
    for scope in SPOTIFY_REQUIRED_SCOPES:
        assert scope in src

    # B. Spotify login never opens Playwright Chromium
    mock_sp = MagicMock()
    agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None)
    conn = SpotifyConnector(
        spotify_agent=agent,
        profile_root=str(tmp_path / "profiles"),
        audit_logger=ActionAuditLogger(log_path=str(tmp_path / "gm.jsonl")),
    )
    with patch.object(conn, "open_page", side_effect=AssertionError("Playwright must never open for Spotify")):
        res_login = conn.execute_tool("spotify_login", {}, dry_run=True)
        assert res_login["status"] == "dry_run"
        assert res_login["mode"] == "api"

    # C. Disabled automatically in Gaming Mode
    gov = get_vram_governor()
    gov.set_override_mode("on", dry_run=True)
    r_gm = conn.execute_tool("spotify_control", {"action": "play", "query": "Daft Punk"})
    assert r_gm["status"] == "blocked_gaming_mode"
    r_gm_agent = agent.api_play(query="Daft Punk")
    assert r_gm_agent["status"] == "blocked_gaming_mode"
    mock_sp.devices.assert_not_called()
    mock_sp.start_playback.assert_not_called()


def test_placeholder_keyring_falls_back_to_config_local_json(tmp_path):
    # 1. Saving placeholder strings into keyring must be rejected
    fake_kr = MagicMock()
    with patch("tools.spotify_agent.keyring", fake_kr), patch("tools.spotify_agent.KEYRING_AVAILABLE", True):
        with pytest.raises(ValueError):
            SpotifyAgent.store_credentials_in_keyring("YOUR_CLIENT_ID", "YOUR_NEW_CLIENT_SECRET")

    # 2. If keyring already contains stale placeholders (YOUR_CLIENT_ID), agent skips them
    #    and loads real credentials from config.local.json (default config_path)
    local_cfg = tmp_path / "config.local.json"
    local_cfg.write_text(
        json.dumps({
            "spotify": {
                "client_id": "real_client_id_abc123",
                "client_secret": "real_client_secret_xyz789",
                "redirect_uri": "http://127.0.0.1:8888/callback",
            }
        }),
        encoding="utf-8",
    )
    poisoned_store = {
        ("LibraAi_Spotify", "client_id"): "YOUR_CLIENT_ID",
        ("LibraAi_Spotify", "client_secret"): "YOUR_NEW_CLIENT_SECRET",
        ("LibraAi_Spotify", "redirect_uri"): "http://127.0.0.1:8888/callback",
    }
    fake_kr2 = MagicMock()
    fake_kr2.get_password.side_effect = lambda svc, k: poisoned_store.get((svc, k))
    with patch("tools.spotify_agent.keyring", fake_kr2), patch("tools.spotify_agent.KEYRING_AVAILABLE", True):
        ag = SpotifyAgent(config_path=str(local_cfg), sp_client=None, sleep_fn=lambda _: None)
        cid, csec, redir = ag._load_spotify_credentials()
        assert cid == "real_client_id_abc123"
        assert csec == "real_client_secret_xyz789"
        assert redir == "http://127.0.0.1:8888/callback"
        health = ag.get_token_health()
        assert health["has_credentials"] is True
        assert health["credential_source"] == "config.local.json"
        assert ag.config_path.endswith("config.local.json")


# ------------------------------------------------------------------------------
# 9. Cold-start verification window: succeeds when Spotify flips is_playing=True on attempt 4
# ------------------------------------------------------------------------------
def test_cold_start_verification_succeeds_after_initial_paused_polls():
    mock_sp = MagicMock()
    mock_sp.devices.return_value = {
        "devices": [{"id": "pc-1", "name": "GAMING-PC", "type": "Computer", "is_active": False, "is_restricted": False}]
    }
    mock_sp.search.return_value = _daft_punk_search_response()
    # First 3 polls still report paused while desktop app buffers; poll 4 reports playing!
    paused = {"is_playing": False, "item": {"name": "One More Time"}}
    mock_sp.current_playback.side_effect = [paused, paused, paused, _daft_punk_playing_response()]

    agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None, local_hostname="GAMING-PC")
    res = agent.api_play(query="Daft Punk")
    assert res["status"] == "success"
    assert res["verified"] is True
    assert "Daft Punk" in res["voice_response"]


# ------------------------------------------------------------------------------
# 10. Contextual follow-up & natural-language Spotify paraphrases (exact user transcript!)
# ------------------------------------------------------------------------------
def test_contextual_followup_try_again_with_don_toliver_and_paraphrases():
    from core.orchestrator import SupervisorHub

    don_search = {
        "artists": {"items": [{"name": "Don Toliver", "uri": "spotify:artist:4Gso3d4CscCijv0lmajZWs", "popularity": 88}]},
        "tracks": {"items": []},
    }
    don_playing = {
        "is_playing": True,
        "context": {"uri": "spotify:artist:4Gso3d4CscCijv0lmajZWs"},
        "item": {
            "name": "No Pole",
            "uri": "spotify:track:nopole123",
            "artists": [{"name": "Don Toliver", "uri": "spotify:artist:4Gso3d4CscCijv0lmajZWs"}],
        },
    }

    mock_sp = MagicMock()
    mock_sp.devices.return_value = {
        "devices": [{"id": "pc-1", "name": "GAMING-PC", "type": "Computer", "is_active": True, "is_restricted": False}]
    }

    def _search_side_effect(q, limit=5, type="track,artist"):
        if "don toliver" in q.lower():
            return don_search
        return _daft_punk_search_response()

    mock_sp.search.side_effect = _search_side_effect

    llm = LocalLLM()
    hub = SupervisorHub(llm=llm)
    sp_conn = llm.connector_registry.get_connector("spotify")
    orig_agent = sp_conn.agent
    test_agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None, local_hostname="GAMING-PC")
    sp_conn.agent = test_agent
    llm.spotify_agent = test_agent
    try:
        # Turn 1: Daft Punk (even if verification had failed on Turn 1, session context MUST remember Spotify!)
        mock_sp.current_playback.return_value = _daft_punk_playing_response()
        r1 = hub.execute("search Spotify for Daft Punk and play it")
        assert r1["status"] == "success" and r1["verified"] is True

        # Turn 2: Exact user paraphrase follow-up (no word "Spotify"!)
        mock_sp.current_playback.return_value = don_playing
        r2 = hub.execute("yes it work, try again but this time with don toliver")
        assert r2["status"] == "success"
        assert r2["action"] == "play"
        assert r2["verified"] is True
        assert "Don Toliver" in r2["voice_response"]
        mock_sp.start_playback.assert_called_with(
            device_id="pc-1",
            context_uri="spotify:artist:4Gso3d4CscCijv0lmajZWs",
        )

        # Turn 3: More natural follow-ups & paraphrases (dry_run check for clean extraction)
        for phrase in [
            "how about Don Toliver",
            "switch to Don Toliver",
            "try Don Toliver instead",
            "throw on Don Toliver",
            "put on some Don Toliver",
            "play something by Don Toliver",
            "find Don Toliver and play it on Spotify",
        ]:
            rp = hub.plan(phrase)
            assert rp["action"] == "play", f"Failed paraphrase routing for: {phrase} -> {rp}"
            assert rp.get("query", "").lower() == "don toliver", f"Bad extracted target for: {phrase} -> {rp}"

        # Pause Spotify routes via official Spotify API, NOT MediaController keybd_event
        mock_sp.current_playback.return_value = {"is_playing": False}
        r_pause = hub.execute("pause spotify")
        assert r_pause["action"] == "pause"
        assert r_pause["mode"] == "api"
        mock_sp.pause_playback.assert_called()

        # Non-music game command MUST NOT be hijacked by Spotify paraphrases
        r_game = hub.plan("play Valorant")
        assert r_game["action"] != "play"
    finally:
        sp_conn.agent = orig_agent
        llm.spotify_agent = orig_agent


# ------------------------------------------------------------------------------
# 11. Section 9 Ollama JSON Tool-Router + Anti-Hallucination Chat Interceptor
# ------------------------------------------------------------------------------
def test_llm_json_router_and_chat_anti_hallucination_interceptor():
    don_search = {
        "artists": {"items": [{"name": "Don Toliver", "uri": "spotify:artist:4Gso3d4CscCijv0lmajZWs", "popularity": 88}]},
        "tracks": {"items": []},
    }
    don_playing = {
        "is_playing": True,
        "context": {"uri": "spotify:artist:4Gso3d4CscCijv0lmajZWs"},
        "item": {
            "name": "No Pole",
            "uri": "spotify:track:nopole123",
            "artists": [{"name": "Don Toliver", "uri": "spotify:artist:4Gso3d4CscCijv0lmajZWs"}],
        },
    }
    mock_sp = MagicMock()
    mock_sp.devices.return_value = {
        "devices": [{"id": "pc-1", "name": "GAMING-PC", "type": "Computer", "is_active": True, "is_restricted": False}]
    }
    mock_sp.search.return_value = don_search
    mock_sp.current_playback.return_value = don_playing

    llm = LocalLLM()
    sp_conn = llm.connector_registry.get_connector("spotify")
    orig_agent = sp_conn.agent
    test_agent = SpotifyAgent(sp_client=mock_sp, sleep_fn=lambda _: None, local_hostname="GAMING-PC")
    sp_conn.agent = test_agent
    llm.spotify_agent = test_agent
    try:
        # A. Novel phrasing handled by Section 9 Ollama JSON tool-router
        with patch.object(llm, "call_ollama", return_value='{"action": "spotify_play", "query": "Don Toliver", "volume_percent": null}'):
            res_router = llm.plan("I'm really in the mood for some Don Toliver right now", dry_run=False)
            assert res_router["status"] == "success"
            assert res_router["action"] == "play"
            assert res_router["verified"] is True
            assert "Don Toliver" in res_router["voice_response"]

        # B. Even if router falls into 'chat' and chat LLM hallucinates "let me queue up 'Don Toliver' on Spotify",
        #    _intercept_hallucinated_tool_claim catches it and runs verified Spotify playback!
        with patch.object(
            llm,
            "call_ollama",
            side_effect=[
                '{"action": "chat", "query": ""}',
                'Got it—let me queue up "Don Toliver" on Spotify for you.',
            ],
        ):
            llm.session_state["last_connector"] = ""
            llm.session_state["last_action"] = ""
            res_anti = llm.plan("vibes are calling for Don Toliver", dry_run=False)
            assert res_anti["status"] == "success"
            assert res_anti["action"] == "play"
            assert res_anti["verified"] is True
            assert "playing no pole by don toliver on spotify" in res_anti["voice_response"].lower()
    finally:
        sp_conn.agent = orig_agent
        llm.spotify_agent = orig_agent



