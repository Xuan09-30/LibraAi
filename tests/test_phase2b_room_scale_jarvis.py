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
