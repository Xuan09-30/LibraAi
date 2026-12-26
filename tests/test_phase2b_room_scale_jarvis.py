"""
Phase 2B Verification Tests — Room-Scale JARVIS Upgrade:
- 2B.0: Gaming Shield Pi 4 suppression (`ignored_gaming_mode`), `tts_unavailable` flag,
        and low-confidence Whisper noise-transcript guard
- 2B.1: Independent wake-word thresholds (desktop 0.68 vs Pi 4 0.50) & no Windows speaker double-play
- 2B.2: Wake-and-Queue (PC asleep -> announce -> WoL -> poll /api/health -> replay WAV -> Kokoro) + dedupe
- 2B.3: Piper TTS priority chain, Ubuntu Sub-Brain (`remote_node/sub_brain.py`) intent classes & Open-Meteo fast path,
        and 3-tier Pi 4 routing (PC -> Ubuntu Sub-Brain -> Offline Fallback)
- 2B.4: Bedside macros ("good night" -> /api/system/sleep + 25% ALSA volume; "good morning" -> WoL + fast KL weather)
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import numpy as np
import pytest
import requests
from fastapi.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


class _FakeResp:
    def __init__(self, status_code: int, payload: Any = None, content: bytes = b""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.content = content

    def json(self):
        return self._payload


def _make_voice_test_app(tmp_path, monkeypatch, *, gaming_active: bool = False, suppress_gaming: bool = True, audio_b64: str | None = "UklGRg=="):
    import web.server as srv
    from core.memory import SemanticMemory

    fake_keyring = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    host_token = "phase2b-host-token-2026"
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": "host@libra.local",
                "access_token": host_token,
            },
            "google_oauth": {"enabled": False},
            "pi_node": {"suppress_during_gaming_shield": suppress_gaming},
        }),
        encoding="utf-8",
    )

    calls = {"stt": 0, "process": 0, "win_speak": 0}

    class FakeSTT:
        def transcribe(self, _audio_np):
            calls["stt"] += 1
            return "what is the time"

    class FakeGov:
        def is_gaming_lite_mode(self):
            return gaming_active

    class FakeTTS:
        def speak(self, _text):
            calls["win_speak"] += 1

    mem = SemanticMemory(db_path=str(tmp_path / "p2b.db"))
    fake_llm = SimpleNamespace(
        memory=mem,
        stt=FakeSTT(),
        tts=FakeTTS(),
        dispatcher=None,
        model_manager=None,
        document_rag=None,
        vram_governor=FakeGov(),
        window_engine=None,
    )

    def fake_process_command(text, *, client_scope="remote_web", dry_run=False, session_id=None):
        calls["process"] += 1
        return {"status": "success", "action": "chat", "voice_response": "It is 2 PM."}

    fake_hub = SimpleNamespace(llm=fake_llm, process_command=fake_process_command)
    app = srv.create_app(hub=fake_hub, config_path=str(cfg_file))
    monkeypatch.setattr(srv, "synthesize_sentence_wav_b64", lambda _sup, _txt: audio_b64)
    return TestClient(app), host_token, calls


# ---------------------------------------------------------------------------
# 2B.0: Gaming Shield Suppression, tts_unavailable & Noise Guard
# ---------------------------------------------------------------------------


def test_gaming_shield_suppresses_pi_voice_and_prevents_windows_speaker_play(tmp_path, monkeypatch):
    from core.wake_arbitrator import reset_arbitration_state
    from pi_node.pc_handoff import pcm_to_wav_bytes

    reset_arbitration_state()
    pcm = (np.ones(1600, dtype=np.int16) * 400).tobytes()
    wav_bytes = pcm_to_wav_bytes(pcm, sample_rate=16000)

    # 1. Gaming Shield active + suppress_during_gaming_shield=True -> ignored_gaming_mode immediately
    client, host_token, calls = _make_voice_test_app(tmp_path / "g1", monkeypatch, gaming_active=True, suppress_gaming=True)
    r = client.post(
        "/api/voice",
        headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"},
        files={"audio": ("u.wav", wav_bytes, "audio/wav")},
    )
    assert r.status_code == 200
    assert r.json() == {"status": "ignored_gaming_mode", "reply_text": "", "audio_base64": ""}
    assert calls["stt"] == 0 and calls["process"] == 0 and calls["win_speak"] == 0

    # 2. suppress_during_gaming_shield=False + Kokoro unavailable -> returns tts_unavailable=True, never plays Windows speaker
    (tmp_path / "g2").mkdir()
    client2, host_token2, calls2 = _make_voice_test_app(tmp_path / "g2", monkeypatch, gaming_active=True, suppress_gaming=False, audio_b64=None)
    r2 = client2.post(
        "/api/voice",
        headers={"Authorization": f"Bearer {host_token2}", "X-Libra-Client": "pi_node"},
        files={"audio": ("u.wav", wav_bytes, "audio/wav")},
    )
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["tts_unavailable"] is True
    assert body2["audio_base64"] == ""
    assert calls2["win_speak"] == 0


def test_pi_handles_ignored_gaming_mode_and_noise_transcript_guard(tmp_path):
    from pi_node.intent_handler import PiLocalIntentHandler, is_noise_transcript
    from pi_node.pc_handoff import PiPCHandoffClient

    # Noise transcript guard assertions
    assert is_noise_transcript("", wake_score=0.90) is True
    assert is_noise_transcript("...", wake_score=0.90) is True
    assert is_noise_transcript("a", wake_score=0.90) is True
    assert is_noise_transcript("thank you", wake_score=0.55) is True
    assert is_noise_transcript("you", wake_score=0.60) is True
    assert is_noise_transcript("thank you", wake_score=0.80) is False
    assert is_noise_transcript("open spotify", wake_score=0.52) is False

    # Pi stays silent on ignored_gaming_mode
    (tmp_path / "config.json").write_text(
        json.dumps({"pi_node": {"pc_base_url": "http://100.64.0.10:8765", "pc_access_token": "tok"}}),
        encoding="utf-8",
    )

    class FakeHTTPGaming:
        def get(self, url, timeout=0.5):
            return _FakeResp(200, {"status": "ok"})

        def post(self, url, **kw):
            return _FakeResp(200, {"status": "ignored_gaming_mode", "reply_text": "", "audio_base64": ""})

    spoken: List[str] = []
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        speaker=lambda text, **_kw: spoken.append(text) or True,
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), http_client=FakeHTTPGaming()),
    )
    res = handler.forward_pcm_to_pc(b"\x00\x01" * 1600)
    assert res.intent == "ignored_gaming_mode"
    assert res.ok is True
    assert spoken == []


# ---------------------------------------------------------------------------
# 2B.1: Independent Desktop (0.68) vs Pi 4 (0.50) Wake Thresholds
# ---------------------------------------------------------------------------


def test_independent_wakeword_thresholds_in_config():
    cfg = json.loads((Path(PROJECT_ROOT) / "config.json").read_text(encoding="utf-8"))
    assert cfg["wakeword"]["desktop_detection_threshold"] == pytest.approx(0.68)
    assert cfg["pi_node"]["wakeword_threshold"] == pytest.approx(0.50)
    assert cfg["pi_node"]["suppress_during_gaming_shield"] is True
    assert cfg["pi_node"]["pc_health_timeout_sec"] == pytest.approx(0.5)
    assert cfg["pi_node"]["ubuntu_health_timeout_sec"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 2B.2: Wake-and-Queue (PC Asleep -> WoL -> Poll -> Replay WAV -> Kokoro)
# ---------------------------------------------------------------------------


def test_wake_and_queue_wakes_pc_polls_and_replays_saved_utterance(tmp_path):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient, pcm_to_wav_bytes
    from pi_node.wol import WolResult

    (tmp_path / "config.json").write_text(
        json.dumps({
            "pi_node": {
                "pc_mac": "AA:BB:CC:DD:EE:FF",
                "pc_base_url": "http://100.64.0.10:8765",
                "pc_access_token": "tok123",
                "wake_queue_timeout_sec": 5.0,
                "wake_queue_poll_interval_sec": 0.05,
            }
        }),
        encoding="utf-8",
    )

    pcm = (np.ones(1600, dtype=np.int16) * 500).tobytes()
    kokoro_wav = pcm_to_wav_bytes(pcm, sample_rate=24000)
    kokoro_b64 = base64.b64encode(kokoro_wav).decode("ascii")

    replayed_ev = threading.Event()
    state = {"health_calls": 0, "voice_posts": 0}

    class FakeHTTPBootAndReplay:
        def get(self, url, timeout=0.5):
            state["health_calls"] += 1
            # Offline on initial check + 1st poll, online on 2nd poll
            if state["health_calls"] < 3:
                raise requests.exceptions.ConnectionError("PC asleep")
            return _FakeResp(200, {"status": "ok", "version": "12.0.0"})

        def post(self, url, headers=None, files=None, **kw):
            assert headers.get("X-Libra-Client") == "pi_node"
            state["voice_posts"] += 1
            return _FakeResp(
                200,
                {
                    "status": "success",
                    "transcribed_text": "open Spotify",
                    "reply_text": "Opening Spotify.",
                    "audio_base64": kokoro_b64,
                },
            )

    spoken: List[str] = []
    kokoro_played: List[bytes] = []
    wol_calls: List[str] = []

    def fake_kokoro(wav):
        kokoro_played.append(wav)
        replayed_ev.set()
        return True

    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        wol_sender=lambda mac, **kw: (wol_calls.append(mac) or WolResult(ok=True, mac=mac, broadcast="255.255.255.255", port=9, packets_sent=3)),
        speaker=lambda text, **_kw: spoken.append(text) or True,
        kokoro_player=fake_kokoro,
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), http_client=FakeHTTPBootAndReplay()),
    )

    res = handler.forward_pcm_to_pc(pcm, transcript="open Spotify")
    assert res.intent == "wake_and_queue"
    assert res.ok is True
    assert wol_calls == ["AA:BB:CC:DD:EE:FF"]
    assert "waking it up now" in spoken[0].lower()

    # Wait for background Wake-and-Queue replay to finish
    assert replayed_ev.wait(timeout=3.0)
    assert state["voice_posts"] == 1
    assert kokoro_played == [kokoro_wav]


# ---------------------------------------------------------------------------
# 2B.3: Piper TTS Chain, Ubuntu Sub-Brain & 3-Tier Routing
# ---------------------------------------------------------------------------


def test_piper_tts_priority_before_espeak(monkeypatch):
    import pi_node.wol as wol_mod

    called = []
    monkeypatch.setattr(wol_mod, "_speak_via_piper_cli", lambda text, model, **kw: called.append(("piper", model)) or True)
    monkeypatch.setattr(wol_mod.shutil, "which", lambda name: "/usr/bin/espeak-ng" if name == "espeak-ng" else None)

    ok = wol_mod.speak_local("Hello from Piper", piper_model="en_US-amy-medium")
    assert ok is True
    assert called == [("piper", "en_US-amy-medium")]


def test_ubuntu_subbrain_intents_fast_path_weather_and_bind_guard():
    from remote_node.sub_brain import (
        classify_subbrain_intent,
        create_subbrain_app,
        is_allowed_subbrain_bind_host,
    )

    assert is_allowed_subbrain_bind_host("127.0.0.1") is True
    assert is_allowed_subbrain_bind_host("100.87.162.69") is True
    assert is_allowed_subbrain_bind_host("0.0.0.0") is False

    assert classify_subbrain_intent("open Spotify") == "REQUIRES_DESKTOP"
    assert classify_subbrain_intent("refactor my codebase") == "NEEDS_MAIN_BRAIN"
    assert classify_subbrain_intent("is it going to rain today?") == "SIMPLE_QA"

    ollama_calls = {"n": 0}
    app = create_subbrain_app(
        token="subbrain-secret",
        weather_fn=lambda city: f"In {city}, it is 30 degrees with 60 percent chance of rain.",
        llm_fn=lambda q: ollama_calls.__setitem__("n", ollama_calls["n"] + 1) or "42 is the answer.",
        tts_fn=lambda txt: base64.b64encode(b"RIFF").decode("ascii"),
    )
    tc = TestClient(app)
    hdrs = {"Authorization": "Bearer subbrain-secret"}

    assert tc.get("/subbrain/health").status_code == 200
    assert tc.post("/subbrain/voice", data={"transcript": "hi"}).status_code == 401

    # 1. Fast-path weather -> answers without calling Ollama
    r_w = tc.post("/subbrain/voice", headers=hdrs, data={"transcript": "is it going to rain?"})
    assert r_w.status_code == 200
    assert r_w.json()["fast_path"] is True
    assert "Kuala Lumpur" in r_w.json()["reply_text"]
    assert ollama_calls["n"] == 0

    # 2. Desktop command -> REQUIRES_DESKTOP
    r_d = tc.post("/subbrain/voice", headers=hdrs, data={"transcript": "open Notepad"})
    assert r_d.status_code == 200
    assert r_d.json()["requires_desktop"] is True
    assert r_d.json()["intent_class"] == "REQUIRES_DESKTOP"

    # 3. Heavy task -> NEEDS_MAIN_BRAIN
    r_m = tc.post("/subbrain/voice", headers=hdrs, data={"transcript": "deep research quantum computing"})
    assert r_m.status_code == 200
    assert r_m.json()["intent_class"] == "NEEDS_MAIN_BRAIN"
    assert "main brain is asleep" in r_m.json()["reply_text"].lower()


def test_pi_3tier_routing_pc_offline_to_ubuntu_subbrain(tmp_path):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient

    (tmp_path / "config.json").write_text(
        json.dumps({
            "pi_node": {
                "pc_base_url": "http://100.64.0.10:8765",
                "ubuntu_subbrain_url": "http://100.87.162.69:8795",
                "ubuntu_health_timeout_sec": 1.0,
            }
        }),
        encoding="utf-8",
    )

    class FakePCDown:
        def get(self, url, timeout=0.5):
            raise requests.exceptions.ConnectionError("PC asleep")

    class FakeSubBrainUp:
        def get(self, url, timeout=1.0):
            assert url == "http://100.87.162.69:8795/subbrain/health"
            return _FakeResp(200, {"status": "ok"})

        def post(self, url, **kw):
            return _FakeResp(
                200,
                {
                    "status": "success",
                    "intent_class": "SIMPLE_QA",
                    "requires_desktop": False,
                    "transcribed_text": "is it going to rain?",
                    "reply_text": "In Kuala Lumpur, rain looks unlikely.",
                    "audio_base64": "",
                },
            )

    spoken: List[str] = []
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        speaker=lambda text, **_kw: spoken.append(text) or True,
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), http_client=FakePCDown()),
        subbrain_http=FakeSubBrainUp(),
    )
    res = handler.forward_pcm_to_pc(b"\x00\x01" * 1600, transcript="is it going to rain?")
    assert res.intent == "ubuntu_subbrain"
    assert res.ok is True
    assert spoken == ["In Kuala Lumpur, rain looks unlikely."]


# ---------------------------------------------------------------------------
# 2B.4: Bedside Macros ("good night" / "good morning") & /api/system/sleep
# ---------------------------------------------------------------------------


def test_system_sleep_endpoint_and_bedside_macros(tmp_path, monkeypatch):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient
    from pi_node.wol import WolResult

    # 1. /api/system/sleep security boundary on web/server.py
    client, host_token, _calls = _make_voice_test_app(tmp_path / "srv", monkeypatch)
    # Without X-Libra-Client: pi_node -> 403 Forbidden
    r_no_hdr = client.post("/api/system/sleep", headers={"Authorization": f"Bearer {host_token}"})
    assert r_no_hdr.status_code == 403
    # With Host Bearer + X-Libra-Client: pi_node -> 200 OK (dry_run in pytest)
    r_ok = client.post(
        "/api/system/sleep",
        headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "dry_run_sleep"

    # 2. Bedside macros in PiLocalIntentHandler
    pi_root = tmp_path / "pi"
    pi_root.mkdir()
    (pi_root / "config.json").write_text(
        json.dumps({
            "pi_node": {
                "pc_mac": "AA:BB:CC:DD:EE:FF",
                "pc_base_url": "http://100.64.0.10:8765",
                "pc_access_token": host_token,
                "good_night_volume_pct": 25,
                "default_city": "Kuala Lumpur",
            }
        }),
        encoding="utf-8",
    )

    vols: List[int] = []
    spoken: List[str] = []
    wols: List[str] = []
    sleep_posted = {"n": 0}

    class FakeSleepHTTP:
        def post(self, url, headers=None, timeout=5.0):
            assert url == "http://100.64.0.10:8765/api/system/sleep"
            assert headers.get("X-Libra-Client") == "pi_node"
            sleep_posted["n"] += 1
            return _FakeResp(200, {"status": "sleeping"})

    handler = PiLocalIntentHandler(
        project_root=str(pi_root),
        wol_sender=lambda mac, **kw: (wols.append(mac) or WolResult(ok=True, mac=mac, broadcast="255.255.255.255", port=9, packets_sent=3)),
        speaker=lambda text, **_kw: spoken.append(text) or True,
        volume_setter=lambda pct, **_kw: vols.append(pct) or True,
        weather_fetcher=lambda city="Kuala Lumpur": f"In {city}, it is 28 degrees and clear.",
        pc_handoff=PiPCHandoffClient(project_root=str(pi_root), http_client=FakeSleepHTTP()),
        enable_wake_readiness_poll=False,
    )

    # Good night macro
    res_gn = handler.handle_transcript("good night libra")
    assert res_gn.intent == "macro_good_night"
    assert res_gn.ok is True
    assert sleep_posted["n"] == 1
    assert vols == [25]

    # Good morning macro
    res_gm = handler.handle_transcript("good morning libra")
    assert res_gm.intent == "macro_good_morning"
    assert res_gm.ok is True
    assert wols == ["AA:BB:CC:DD:EE:FF"]
    assert "28 degrees" in res_gm.spoken_text


# ---------------------------------------------------------------------------
# M1 Regression Tests: Open Spotify (No Creds), Awake Good Night / Good Morning,
# Trusted /api/apps/launch, Asleep Good Morning Morning App, S2816 ALSA
# ---------------------------------------------------------------------------


def test_open_spotify_launches_desktop_app_without_credentials(monkeypatch):
    from core.dispatcher import SafeOSDispatcher
    from core.llm import LocalLLM
    from tools.spotify_agent import SpotifyAgent

    assert "spotify" in SafeOSDispatcher.ALLOWLIST

    llm = LocalLLM()
    sp_conn = llm.connector_registry.get_connector("spotify")
    orig_agent = sp_conn.agent
    no_cred_agent = SpotifyAgent(sp_client=None, sleep_fn=lambda _: None)
    sp_conn.agent = no_cred_agent
    llm.spotify_agent = no_cred_agent

    launched: List[Dict[str, Any]] = []

    def fake_launch_app(app_id, dry_run=False, **kw):
        launched.append({"app_id": app_id, "dry_run": dry_run, "kw": kw})
        return True, "Launching Spotify."

    monkeypatch.setattr(llm.dispatcher, "launch_app", fake_launch_app)
    if getattr(llm, "window_engine", None) is not None:
        monkeypatch.setattr(llm.window_engine, "detect_running_game", lambda *a, **k: None)
    if getattr(llm, "vram_governor", None) is not None:
        monkeypatch.setattr(llm.vram_governor, "is_gaming_lite_mode", lambda: False)
    try:
        for phrase in ("open Spotify", "launch Spotify", "start Spotify", "Hey Libra, open my Spotify"):
            launched.clear()
            res = llm.plan(phrase, dry_run=False)
            assert res["action"] == "open_app", f"{phrase!r} routed to {res}"
            assert res["app_id"] == "spotify"
            assert res["status"] == "success"
            assert "isn't connected yet" not in res["voice_response"].lower()
            assert launched and launched[0]["app_id"] == "spotify"

        # Music playback utterances still route to spotify_play (and fail honestly without creds)
        for music_phrase in ("play Daft Punk on Spotify", "play some music on spotify"):
            llm.session_state["last_connector"] = ""
            llm.session_state["last_action"] = ""
            res_music = llm.plan(music_phrase, dry_run=False)
            assert res_music["action"] == "spotify_play", f"{music_phrase!r} routed to {res_music}"
            assert res_music["status"] == "api_unavailable"

        # Credential-less fallback inside _execute_spotify_connector_action when triggered for a generic launch
        launched.clear()
        no_cred_conn = types.SimpleNamespace(
            execute_tool=lambda tool, args=None, dry_run=False: {
                "status": "api_unavailable",
                "action": "play",
                "voice_response": "Spotify Web API isn't connected yet.",
            }
        )
        orig_registry = llm.connector_registry
        llm.connector_registry = types.SimpleNamespace(execute=lambda tool, args=None, dry_run=False: no_cred_conn.execute_tool(tool, args, dry_run=dry_run))
        try:
            res_fb = llm._execute_spotify_connector_action(
                action="play",
                args={"action": "play", "query": ""},
                prompt="open Spotify",
                dry_run=False,
                client_scope="local_desktop",
            )
            assert res_fb["action"] == "open_app"
            assert res_fb["app_id"] == "spotify"
            assert launched and launched[0]["app_id"] == "spotify"
        finally:
            llm.connector_registry = orig_registry
    finally:
        sp_conn.agent = orig_agent
        llm.spotify_agent = orig_agent


def test_awake_pc_good_night_voice_macro_and_pi_volume_sequence(tmp_path, monkeypatch):
    import web.server as srv
    from core.memory import SemanticMemory
    from core.wake_arbitrator import reset_arbitration_state
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient, pcm_to_wav_bytes

    reset_arbitration_state()
    fake_keyring = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    host_token = "m1-goodnight-token-2026"
    srv_dir = tmp_path / "srv"
    srv_dir.mkdir()
    cfg_file = srv_dir / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": "host@libra.local",
                "access_token": host_token,
            },
            "google_oauth": {"enabled": False},
            "pi_node": {
                "suppress_during_gaming_shield": False,
                "good_night_volume_pct": 25,
            },
        }),
        encoding="utf-8",
    )

    state = {"transcript": "good night", "process_calls": 0}

    class FakeSTT:
        def transcribe(self, _audio_np):
            return state["transcript"]

    mem = SemanticMemory(db_path=str(srv_dir / "gn.db"))
    fake_llm = SimpleNamespace(
        memory=mem,
        stt=FakeSTT(),
        tts=None,
        dispatcher=None,
        model_manager=None,
        document_rag=None,
        vram_governor=None,
        window_engine=None,
    )

    def fake_process_command(text, *, client_scope="remote_web", dry_run=False, session_id=None):
        state["process_calls"] += 1
        return {"status": "success", "action": "chat", "voice_response": "Fallback chat."}

    fake_hub = SimpleNamespace(llm=fake_llm, process_command=fake_process_command)
    app = srv.create_app(hub=fake_hub, config_path=str(cfg_file))

    pcm = (np.ones(1600, dtype=np.int16) * 400).tobytes()
    kokoro_wav = pcm_to_wav_bytes(pcm, sample_rate=24000)
    kokoro_b64 = base64.b64encode(kokoro_wav).decode("ascii")
    monkeypatch.setattr(srv, "synthesize_sentence_wav_b64", lambda _sup, _txt: kokoro_b64)

    client = TestClient(app)
    wav_bytes = pcm_to_wav_bytes(pcm, sample_rate=16000)

    # 1. Trusted pi_node -> fast-path macro_good_night, never calls process_command, includes pi_action
    for phrase in ("good night", "goodnight", "going to sleep", "bedtime mode"):
        state["transcript"] = phrase
        r = client.post(
            "/api/voice",
            headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"},
            files={"audio": ("u.wav", wav_bytes, "audio/wav")},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["action"] == "macro_good_night"
        assert body["session_id"]
        assert body["reply_text"] == "Good night. Putting your PC to sleep now."
        assert body["audio_base64"] == kokoro_b64
        assert body["pi_action"] == {"set_volume_pct": 25}
        assert state["process_calls"] == 0

    # 2. Untrusted web/Funnel caller (missing X-Libra-Client: pi_node) MUST NOT trigger sleep or receive pi_action
    state["transcript"] = "good night"
    r_untrusted = client.post(
        "/api/voice",
        headers={
            "Authorization": f"Bearer {host_token}",
            "X-Forwarded-For": "203.0.113.5",
            "X-Forwarded-Host": "libra-beta.ts.net",
        },
        files={"audio": ("u.wav", wav_bytes, "audio/wav")},
    )
    assert r_untrusted.status_code == 200
    body_u = r_untrusted.json()
    assert body_u["action"] != "macro_good_night"
    assert "pi_action" not in body_u
    assert state["process_calls"] == 1

    # 3. PiPCHandoffClient parses pi_action & PiLocalIntentHandler plays Kokoro FIRST, then sets ALSA volume
    pi_dir = tmp_path / "pi"
    pi_dir.mkdir()
    (pi_dir / "config.json").write_text(
        json.dumps({"pi_node": {"pc_base_url": "http://100.64.0.10:8765", "pc_access_token": host_token}}),
        encoding="utf-8",
    )

    class FakeGNHTTP:
        def get(self, url, timeout=0.5):
            return _FakeResp(200, {"status": "ok"})

        def post(self, url, **kw):
            return _FakeResp(
                200,
                {
                    "status": "success",
                    "transcribed_text": "good night",
                    "reply_text": "Good night. Putting your PC to sleep now.",
                    "action": "macro_good_night",
                    "session_id": "sess_gn",
                    "audio_base64": kokoro_b64,
                    "pi_action": {"set_volume_pct": 25},
                },
            )

    order: List[Any] = []
    handoff = PiPCHandoffClient(project_root=str(pi_dir), http_client=FakeGNHTTP())
    fwd = handoff.forward_voice_pcm(pcm)
    assert fwd.ok is True
    assert fwd.pi_action == {"set_volume_pct": 25}

    handler = PiLocalIntentHandler(
        project_root=str(pi_dir),
        kokoro_player=lambda wav: order.append(("kokoro", wav)) or True,
        volume_setter=lambda pct, **kw: order.append(("volume", pct, kw.get("control"))) or True,
        pc_handoff=handoff,
    )
    res = handler.forward_pcm_to_pc(pcm)
    assert res.ok is True
    assert order == [("kokoro", kokoro_wav), ("volume", 25, "Master")]


def test_awake_and_asleep_good_morning_and_trusted_apps_launch(tmp_path, monkeypatch):
    import web.server as srv
    from core.memory import SemanticMemory
    from core.wake_arbitrator import reset_arbitration_state
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient, pcm_to_wav_bytes
    from pi_node.wol import WolResult
    import pi_node.pc_handoff as pc_handoff_mod

    reset_arbitration_state()
    fake_keyring = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    host_token = "m1-goodmorning-token-2026"
    srv_dir = tmp_path / "srv_gm"
    srv_dir.mkdir()
    cfg_file = srv_dir / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": "host@libra.local",
                "access_token": host_token,
            },
            "google_oauth": {"enabled": False},
            "pi_node": {
                "suppress_during_gaming_shield": False,
                "morning_volume_pct": 75,
                "morning_app": "spotify",
                "default_city": "Kuala Lumpur",
            },
        }),
        encoding="utf-8",
    )

    launched_apps: List[Dict[str, Any]] = []
    dispatcher_behavior = {"ok": True, "msg": "Allowlisted launch prepared for spotify.", "status": "dry_run"}

    class FakeDispatcher:
        def __init__(self):
            self.last_launch_result: Dict[str, Any] = {}

        def launch_app(self, app_id, dry_run=False, **kw):
            launched_apps.append({"app": app_id, "dry_run": dry_run, "route": kw.get("route")})
            self.last_launch_result = {"ok": dispatcher_behavior["ok"], "status": dispatcher_behavior["status"]}
            return dispatcher_behavior["ok"], dispatcher_behavior["msg"]

    class FakeSTT:
        def transcribe(self, _audio_np):
            return "good morning libra"

    mem = SemanticMemory(db_path=str(srv_dir / "gm.db"))
    fake_disp = FakeDispatcher()
    fake_llm = SimpleNamespace(
        memory=mem,
        stt=FakeSTT(),
        tts=None,
        dispatcher=fake_disp,
        model_manager=None,
        document_rag=None,
        vram_governor=None,
        window_engine=None,
    )

    state = {"process_calls": 0}

    def fake_process_command(text, *, client_scope="remote_web", dry_run=False, session_id=None):
        state["process_calls"] += 1
        return {"status": "success", "action": "chat", "voice_response": "Fallback."}

    fake_hub = SimpleNamespace(llm=fake_llm, process_command=fake_process_command)
    app = srv.create_app(hub=fake_hub, config_path=str(cfg_file))

    pcm = (np.ones(1600, dtype=np.int16) * 400).tobytes()
    kokoro_b64 = base64.b64encode(pcm_to_wav_bytes(pcm, sample_rate=24000)).decode("ascii")
    monkeypatch.setattr(srv, "synthesize_sentence_wav_b64", lambda _sup, _txt: kokoro_b64)
    monkeypatch.setattr(
        pc_handoff_mod,
        "fetch_fast_weather",
        lambda city="Kuala Lumpur", timeout_sec=3.0: f"In {city}, it is 29 degrees Celsius and clear.",
    )

    client = TestClient(app)
    wav_bytes = pcm_to_wav_bytes(pcm, sample_rate=16000)

    # 1. PC-awake /api/voice "good morning" for trusted pi_node
    r_gm = client.post(
        "/api/voice",
        headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"},
        files={"audio": ("u.wav", wav_bytes, "audio/wav")},
    )
    assert r_gm.status_code == 200
    body = r_gm.json()
    assert body["action"] == "macro_good_morning"
    assert body["session_id"]
    assert "29 degrees" in body["reply_text"]
    assert body["pi_action"] == {"set_volume_pct": 75}
    assert body["morning_app"] == "spotify"
    assert state["process_calls"] == 0
    assert launched_apps and launched_apps[-1]["app"] == "spotify"

    # Untrusted caller cannot trigger macro_good_morning or receive pi_action
    r_un = client.post(
        "/api/voice",
        headers={"Authorization": f"Bearer {host_token}"},
        files={"audio": ("u.wav", wav_bytes, "audio/wav")},
    )
    assert r_un.status_code == 200
    assert r_un.json()["action"] != "macro_good_morning"
    assert "pi_action" not in r_un.json()

    # 2. Trusted POST /api/apps/launch boundary & error handling
    # Missing X-Libra-Client: pi_node -> 403
    assert client.post("/api/apps/launch", headers={"Authorization": f"Bearer {host_token}"}, json={"app": "spotify"}).status_code == 403
    # Empty app -> 400
    assert client.post("/api/apps/launch", headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"}, json={"app": "   "}).status_code == 400
    # Valid -> 200 ok=True
    r_ok = client.post("/api/apps/launch", headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"}, json={"app": "spotify"})
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True
    # Blocked binary -> 403 ok=False (never fake success)
    dispatcher_behavior.update({"ok": False, "status": "blocked", "msg": "Not in allowlist"})
    r_blk = client.post("/api/apps/launch", headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"}, json={"app": "cmd.exe"})
    assert r_blk.status_code == 403
    assert r_blk.json()["ok"] is False
    # Not found -> 400 ok=False
    dispatcher_behavior.update({"ok": False, "status": "not_found", "msg": "Not found"})
    r_nf = client.post("/api/apps/launch", headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"}, json={"app": "nonexistent_app"})
    assert r_nf.status_code == 400
    assert r_nf.json()["ok"] is False
    # Dispatcher None -> 503
    fake_llm.dispatcher = None
    assert client.post("/api/apps/launch", headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"}, json={"app": "spotify"}).status_code == 503

    # 3. PC-asleep trigger_good_morning_macro restores volume to 75%, fires WoL, speaks weather, and launches morning_app once /api/health returns 200
    pi_gm_dir = tmp_path / "pi_gm"
    pi_gm_dir.mkdir()
    (pi_gm_dir / "config.json").write_text(
        json.dumps({
            "pi_node": {
                "pc_mac": "AA:BB:CC:DD:EE:FF",
                "pc_base_url": "http://100.64.0.10:8765",
                "pc_access_token": host_token,
                "pc_wake_poll_interval_sec": 0.05,
                "pc_wake_poll_timeout_sec": 3.0,
                "morning_volume_pct": 75,
                "morning_app": "spotify",
                "default_city": "Kuala Lumpur",
            }
        }),
        encoding="utf-8",
    )

    events: List[Any] = []
    app_launch_ev = threading.Event()
    health_state = {"n": 0}

    class FakeMorningHTTP:
        def get(self, url, timeout=0.5):
            health_state["n"] += 1
            if health_state["n"] < 2:
                raise requests.exceptions.ConnectionError("booting")
            return _FakeResp(200, {"status": "ok", "version": "12.0.0"})

        def post(self, url, headers=None, json=None, timeout=5.0):
            assert url == "http://100.64.0.10:8765/api/apps/launch"
            assert headers.get("X-Libra-Client") == "pi_node"
            assert json.get("app") == "spotify"
            events.append(("launch_app", json.get("app")))
            app_launch_ev.set()
            return _FakeResp(200, {"ok": True, "status": "launched", "app": "spotify"})

    handler_gm = PiLocalIntentHandler(
        project_root=str(pi_gm_dir),
        wol_sender=lambda mac, **kw: (events.append(("wol", mac)) or WolResult(ok=True, mac=mac, broadcast="255.255.255.255", port=9, packets_sent=3)),
        speaker=lambda text, **_kw: (events.append(("speak", text)) or True),
        volume_setter=lambda pct, **kw: (events.append(("volume", pct)) or True),
        weather_fetcher=lambda city="Kuala Lumpur": f"In {city}, it is 30 degrees.",
        pc_handoff=PiPCHandoffClient(project_root=str(pi_gm_dir), http_client=FakeMorningHTTP()),
        enable_wake_readiness_poll=True,
    )
    res_asleep_gm = handler_gm.trigger_good_morning_macro(transcript="good morning")
    assert res_asleep_gm.ok is True
    assert events[0] == ("volume", 75)
    assert events[1] == ("wol", "AA:BB:CC:DD:EE:FF")
    assert app_launch_ev.wait(timeout=3.0)
    assert ("launch_app", "spotify") in events


def test_dynamic_s2816_alsa_mixer_control_discovery_and_logging(monkeypatch, caplog):
    import logging
    import pi_node.wol as wol_mod

    monkeypatch.setattr(wol_mod.shutil, "which", lambda name: "/usr/bin/amixer" if name == "amixer" else None)

    # Case 1: S2816 exposes Capture/Mic + PCM (no Master) -> excludes Mic/Capture and sets PCM
    calls1: List[List[str]] = []

    def fake_run_pcm(cmd, **kw):
        calls1.append(cmd)
        if "scontrols" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout="Simple mixer control 'Mic',0\nSimple mixer control 'Capture',0\nSimple mixer control 'Internal Mic',0\nSimple mixer control 'PCM',0\n",
                stderr="",
            )
        if "-c" in cmd and "S2816" in cmd and "PCM" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="Unable to find simple control")

    monkeypatch.setattr(wol_mod.subprocess, "run", fake_run_pcm)
    with caplog.at_level(logging.INFO, logger="libra.pi_wol"):
        ok1 = wol_mod.set_alsa_volume(25, control="Master", card="S2816")
    assert ok1 is True
    assert any(c == ["/usr/bin/amixer", "-c", "S2816", "scontrols"] for c in calls1)
    assert any(c == ["/usr/bin/amixer", "-c", "S2816", "-q", "sset", "PCM", "25%"] for c in calls1)
    assert not any("Mic" in c or "Capture" in c or "Internal Mic" in c for c in calls1)
    assert any("PCM" in r.message and "25%" in r.message for r in caplog.records)

    # Case 2: S2816 exposes Speaker + Headphone (prioritizes Speaker before Headphone)
    calls2: List[List[str]] = []

    def fake_run_speaker(cmd, **kw):
        calls2.append(cmd)
        if "scontrols" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout="Simple mixer control 'Headphone',0\nSimple mixer control 'Speaker',0\n",
                stderr="",
            )
        if "-c" in cmd and "S2816" in cmd and "Speaker" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="fail")

    monkeypatch.setattr(wol_mod.subprocess, "run", fake_run_speaker)
    ok2 = wol_mod.set_alsa_volume(75, control="Master", card="S2816")
    assert ok2 is True
    assert calls2[-1] == ["/usr/bin/amixer", "-c", "S2816", "-q", "sset", "Speaker", "75%"]

    # Case 3: scontrols fails -> falls back through -c S2816 (PCM, Speaker, ...) and default card Master
    calls3: List[List[str]] = []

    def fake_run_fallback(cmd, **kw):
        calls3.append(cmd)
        if "-c" not in cmd and "sset" in cmd and "Master" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="no such card")

    monkeypatch.setattr(wol_mod.subprocess, "run", fake_run_fallback)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="libra.pi_wol"):
        ok3 = wol_mod.set_alsa_volume(150, control="Master", card="S2816")
    assert ok3 is True
    assert ["/usr/bin/amixer", "-c", "S2816", "-q", "sset", "PCM", "100%"] in calls3
    assert calls3[-1] == ["/usr/bin/amixer", "-q", "sset", "Master", "100%"]
    assert len(caplog.records) >= 1


def test_tentative_open_spotify_later_maybe_routes_to_chat_not_spotify_play(monkeypatch):
    from core.llm import LocalLLM
    from tools.spotify_agent import SpotifyAgent

    llm = LocalLLM()
    llm.call_ollama = lambda *a, **kw: '{"action": "chat", "query": ""}'
    sp_conn = llm.connector_registry.get_connector("spotify")
    orig_agent = sp_conn.agent
    no_cred_agent = SpotifyAgent(sp_client=None, sleep_fn=lambda _: None)
    sp_conn.agent = no_cred_agent
    llm.spotify_agent = no_cred_agent
    try:
        # Tentative/deferred conversational utterances must NOT hit spotify_play or open_app
        for deferred in (
            "I want to open Spotify later maybe",
            "maybe open Spotify later",
            "I was thinking about opening Spotify eventually",
        ):
            res = llm.plan(deferred, dry_run=True)
            assert res["action"] == "chat", f"{deferred!r} routed to {res}"

        # Direct anchored launch still routes to open_app
        res_open = llm.plan("open Spotify", dry_run=True)
        assert res_open["action"] == "open_app"
        assert res_open["app_id"] == "spotify"

        # Music playback still routes to spotify_play
        res_play = llm.plan("play some lo-fi on Spotify", dry_run=True)
        assert res_play["action"] == "spotify_play"
        assert res_play["query"] == "some lo-fi"

        # Low-confidence voice stt_meta forwarded through _execute_spotify_connector_action blocks fallback launch
        orig_registry = llm.connector_registry
        llm.connector_registry = types.SimpleNamespace(
            execute=lambda tool, args=None, dry_run=False: {
                "status": "api_unavailable",
                "action": "play",
                "voice_response": "Spotify Web API isn't connected yet.",
            }
        )
        try:
            res_voice_blocked = llm._execute_spotify_connector_action(
                action="play",
                args={"action": "play", "query": ""},
                prompt="open Spotify",
                dry_run=True,
                client_scope="local_desktop",
                input_source="voice",
                stt_meta={"is_low_confidence": True},
            )
            assert res_voice_blocked["status"] == "stt_guard_ignored"
            assert res_voice_blocked["blocked_by_stt_guard"] is True
        finally:
            llm.connector_registry = orig_registry
    finally:
        sp_conn.agent = orig_agent
        llm.spotify_agent = orig_agent


def test_good_night_voice_synthesizes_real_kokoro_wav_and_triggers_delayed_sleep(tmp_path, monkeypatch, caplog):
    """
    Verifies live 'good night' path on Windows:
      - Uses real `synthesize_sentence_wav_b64` with a `synthesize_stream` Kokoro engine (non-empty WAV `audio_base64`)
      - Returns `pi_action.set_volume_pct == 25`
      - Logs `[PiGoodNight]` and actually triggers `suspend_windows_pc` after the background delay
    """
    import logging
    import web.server as srv
    from core.memory import SemanticMemory
    from core.wake_arbitrator import reset_arbitration_state
    from pi_node.pc_handoff import pcm_to_wav_bytes

    reset_arbitration_state()
    fake_keyring = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    host_token = "m2-live-gn-token-2026"
    srv_dir = tmp_path / "srv_gn_live"
    srv_dir.mkdir()
    cfg_file = srv_dir / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": "host@libra.local",
                "access_token": host_token,
            },
            "google_oauth": {"enabled": False},
            "pi_node": {
                "suppress_during_gaming_shield": False,
                "good_night_volume_pct": 25,
            },
        }),
        encoding="utf-8",
    )

    class FakeSTT:
        def transcribe(self, _audio_np):
            return "Hey Libra, good night"

    class FakeKokoroStreamTTS:
        sample_rate = 24000

        def synthesize_stream(self, text: str):
            assert "Good night" in text
            yield (np.ones(2400, dtype=np.int16) * 500).tobytes()

    mem = SemanticMemory(db_path=str(srv_dir / "gn_live.db"))
    fake_llm = SimpleNamespace(
        memory=mem,
        stt=FakeSTT(),
        tts=FakeKokoroStreamTTS(),
        dispatcher=None,
        model_manager=None,
        document_rag=None,
        vram_governor=None,
        window_engine=None,
    )
    fake_hub = SimpleNamespace(llm=fake_llm, process_command=lambda *a, **k: {"status": "success"})
    app = srv.create_app(hub=fake_hub, config_path=str(cfg_file))

    sleep_called = threading.Event()
    sleep_delays: List[float] = []

    def fake_suspend():
        sleep_called.set()
        return True

    def fake_sleep(sec):
        sleep_delays.append(sec)

    monkeypatch.setattr(srv, "suspend_windows_pc", fake_suspend)
    monkeypatch.setattr(srv.time, "sleep", fake_sleep)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("LIBRA_TEST_MODE", raising=False)

    client = TestClient(app)
    pcm = (np.ones(1600, dtype=np.int16) * 400).tobytes()
    wav_bytes = pcm_to_wav_bytes(pcm, sample_rate=16000)

    with caplog.at_level(logging.INFO, logger="libra.web"):
        r = client.post(
            "/api/voice",
            headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"},
            files={"audio": ("u.wav", wav_bytes, "audio/wav")},
        )

    assert r.status_code == 200
    body = r.json()
    assert body["action"] == "macro_good_night"
    assert body["pi_action"] == {"set_volume_pct": 25}
    assert body["tts_unavailable"] is False
    decoded_wav = base64.b64decode(body["audio_base64"])
    assert decoded_wav[:4] == b"RIFF" and len(decoded_wav) > 44

    assert sleep_called.wait(timeout=3.0), "Expected delayed Windows sleep function to be invoked"
    assert any(3.0 <= d <= 4.0 for d in sleep_delays), f"Expected 3-4s delay, got {sleep_delays}"
    assert any("[PiGoodNight]" in rec.message for rec in caplog.records)


def test_suspend_windows_pc_uses_native_api_and_powershell_fallback(monkeypatch, caplog):
    """Verifies `suspend_windows_pc` adjusts privilege, calls SetSuspendState(False, True, False), and falls back cleanly."""
    import logging
    import web.server as srv

    priv_calls: List[bool] = []
    monkeypatch.setattr(srv, "_enable_shutdown_privilege", lambda: (priv_calls.append(True) or True))

    # Case 1: Native powrprof.SetSuspendState(False, True, False) succeeds
    native_args: List[tuple] = []

    class FakePowrprofOK:
        class SetSuspendState:
            argtypes = None
            restype = None

            def __new__(cls, hibernate, force, disable_wake):
                native_args.append((hibernate, force, disable_wake))
                return 1

    fake_windll_ok = SimpleNamespace(
        powrprof=SimpleNamespace(SetSuspendState=FakePowrprofOK.SetSuspendState),
        kernel32=SimpleNamespace(GetLastError=lambda: 0),
    )
    monkeypatch.setattr(srv.ctypes, "windll", fake_windll_ok, raising=False)
    monkeypatch.setattr(srv.sys, "platform", "win32")

    ps_calls: List[List[str]] = []
    monkeypatch.setattr(srv.subprocess, "run", lambda cmd, **kw: (ps_calls.append(cmd) or SimpleNamespace(returncode=0, stderr="")))

    with caplog.at_level(logging.INFO, logger="libra.web"):
        assert srv.suspend_windows_pc() is True
    assert priv_calls == [True]
    assert native_args == [(False, True, False)]
    assert ps_calls == []

    # Case 2: Native SetSuspendState returns 0 -> logs warning and falls back to PowerShell WinForms SetSuspendState
    class FakePowrprofFail:
        class SetSuspendState:
            argtypes = None
            restype = None

            def __new__(cls, hibernate, force, disable_wake):
                return 0

    fake_windll_fail = SimpleNamespace(
        powrprof=SimpleNamespace(SetSuspendState=FakePowrprofFail.SetSuspendState),
        kernel32=SimpleNamespace(GetLastError=lambda: 1314),
    )
    monkeypatch.setattr(srv.ctypes, "windll", fake_windll_fail, raising=False)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="libra.web"):
        assert srv.suspend_windows_pc() is True
    assert len(ps_calls) == 1
    assert "SetSuspendState" in " ".join(ps_calls[0])
    assert any("1314" in rec.message or "SetSuspendState" in rec.message for rec in caplog.records)


def test_pi_resolves_local_piper_onnx_path_and_logs_tts_backend(tmp_path, monkeypatch, caplog):
    """
    Verifies:
      - Relative Piper model names (e.g. 'en_US-amy-medium') resolve to `~/.local/share/piper/en_US-amy-medium.onnx`
      - `_speak_via_piper_cli` passes that full `.onnx` path to `piper` and never invokes `espeak-ng`
      - Logs which TTS backend (`piper` vs `espeak-ng` vs `remote_wav`) was used
    """
    import logging
    import pi_node.wol as wol_mod
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient, pcm_to_wav_bytes

    fake_home = tmp_path / "pi_home"
    piper_dir = fake_home / ".local" / "share" / "piper"
    piper_dir.mkdir(parents=True)
    onnx_file = piper_dir / "en_US-amy-medium.onnx"
    onnx_file.write_bytes(b"FAKE_ONNX_MODEL")

    resolved = wol_mod.resolve_piper_model_path("en_US-amy-medium", home_dir=str(fake_home))
    assert resolved == str(onnx_file)

    calls: List[List[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if "piper" in cmd[0]:
            return SimpleNamespace(returncode=0, stdout=b"RIFF_PIPER_WAV", stderr=b"")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(wol_mod, "resolve_piper_model_path", lambda m, home_dir=None: str(onnx_file))
    monkeypatch.setattr(wol_mod.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("piper", "aplay", "espeak-ng") else None)
    monkeypatch.setattr(wol_mod.subprocess, "run", fake_run)

    with caplog.at_level(logging.INFO, logger="libra.pi_wol"):
        ok = wol_mod.speak_local("Good morning from Piper.", piper_model="en_US-amy-medium")
    assert ok is True
    assert any(c[0] == "/usr/bin/piper" and str(onnx_file) in c for c in calls)
    assert not any("espeak" in c[0] for c in calls)
    assert any("piper" in rec.message.lower() for rec in caplog.records)

    # Also verify remote_wav (audio_base64) plays via aplay and NEVER calls espeak-ng, logging remote_wav
    pi_dir = tmp_path / "pi_remote_wav"
    pi_dir.mkdir()
    (pi_dir / "config.json").write_text(
        json.dumps({"pi_node": {"pc_base_url": "http://100.64.0.10:8765", "pc_access_token": "tok"}}),
        encoding="utf-8",
    )
    pcm = (np.ones(1600, dtype=np.int16) * 400).tobytes()
    kokoro_wav = pcm_to_wav_bytes(pcm, sample_rate=24000)
    kokoro_b64 = base64.b64encode(kokoro_wav).decode("ascii")

    class FakeWinHTTP:
        def get(self, url, timeout=0.5):
            return _FakeResp(200, {"status": "ok"})

        def post(self, url, **kw):
            return _FakeResp(
                200,
                {
                    "status": "success",
                    "transcribed_text": "good night",
                    "reply_text": "Good night. Putting your PC to sleep now.",
                    "action": "macro_good_night",
                    "audio_base64": kokoro_b64,
                    "pi_action": {"set_volume_pct": 25},
                },
            )

    played: List[bytes] = []
    local_tts_calls: List[str] = []
    handler = PiLocalIntentHandler(
        project_root=str(pi_dir),
        kokoro_player=lambda w: (played.append(w) or True),
        speaker=lambda t, **kw: (local_tts_calls.append(t) or True),
        volume_setter=lambda pct, **kw: True,
        pc_handoff=PiPCHandoffClient(project_root=str(pi_dir), http_client=FakeWinHTTP()),
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="libra.pi_intent"):
        res = handler.forward_pcm_to_pc(pcm)
    assert res.ok is True
    assert played == [kokoro_wav]
    assert local_tts_calls == []
    assert any("remote_wav" in rec.message for rec in caplog.records)

