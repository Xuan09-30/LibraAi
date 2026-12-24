"""
Phase 2, Day 10 Verification Tests — Pi 4 -> PC Handoff & Readiness Poll:
- pi_node/pc_handoff.py:
  - pcm_to_wav_bytes valid 16kHz mono WAV header + payload
  - check_pc_health: 200 OK -> online=True; missing URL / 503 / timeout / connection error -> online=False
  - wait_for_pc_ready: polls until ready + invokes on_ready; timeout; early stop_event cancellation
  - forward_voice_pcm: happy path multipart POST to /api/voice with Bearer token; 401/403 auth error
    (pc_offline=False); connection/timeout error (pc_offline=True); empty PCM rejection
- pi_node/intent_handler.py:
  - WoL triggers non-blocking readiness poll and announces "Desktop is ready." aloud
  - Non-WoL wake utterance while PC is awake forwards PCM to /api/voice and speaks reply aloud
  - Non-WoL wake utterance while PC is asleep returns intent="pc_offline", handled=False cleanly
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import wave
from typing import Any, Dict, List

import numpy as np
import pytest
import requests

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


# ---------------------------------------------------------------------------
# 1. WAV Packaging & Health Probe
# ---------------------------------------------------------------------------


def test_pcm_to_wav_bytes_produces_valid_16k_mono_wav():
    from pi_node.pc_handoff import pcm_to_wav_bytes

    pcm = (np.ones(1600, dtype=np.int16) * 500).tobytes()
    wav_data = pcm_to_wav_bytes(pcm, sample_rate=16000)
    with wave.open(io.BytesIO(wav_data), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.readframes(wf.getnframes()) == pcm


def test_check_pc_health_online_offline_and_unconfigured():
    from pi_node.pc_handoff import PiPCHandoffClient

    # Unconfigured fails closed
    c_none = PiPCHandoffClient(pc_base_url="")
    assert c_none.check_pc_health().online is False

    # 200 OK with status=="ok"
    class FakeHTTPOnline:
        def get(self, url, timeout=3.0):
            assert url == "http://100.64.0.10:8765/api/health"
            return _FakeResponse(200, {"status": "ok", "version": "12.0.0"})

    c_ok = PiPCHandoffClient(pc_base_url="http://100.64.0.10:8765/", http_client=FakeHTTPOnline())
    h_ok = c_ok.check_pc_health()
    assert h_ok.online is True
    assert h_ok.version == "12.0.0"

    # Connection timeout / 503 fails closed
    class FakeHTTPTimeout:
        def get(self, url, timeout=3.0):
            raise requests.exceptions.ConnectTimeout("timed out")

    c_to = PiPCHandoffClient(pc_base_url="http://100.64.0.10:8765", http_client=FakeHTTPTimeout())
    h_to = c_to.check_pc_health()
    assert h_to.online is False
    assert "timed out" in h_to.error.lower()

    class FakeHTTP503:
        def get(self, url, timeout=3.0):
            return _FakeResponse(503, {"status": "starting"})

    assert PiPCHandoffClient(pc_base_url="http://100.64.0.10:8765", http_client=FakeHTTP503()).check_pc_health().online is False


# ---------------------------------------------------------------------------
# 2. Readiness Poller (wait_for_pc_ready)
# ---------------------------------------------------------------------------


def test_wait_for_pc_ready_succeeds_after_retries_and_handles_timeout_and_cancel():
    from pi_node.pc_handoff import PiPCHandoffClient

    # Case A: Offline twice, online on 3rd attempt -> triggers on_ready
    attempts = {"n": 0}

    class FakeHTTPFlaky:
        def get(self, url, timeout=3.0):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise requests.exceptions.ConnectionError("refused")
            return _FakeResponse(200, {"status": "ok", "version": "12.0.0"})

    ready_events = []
    client = PiPCHandoffClient(pc_base_url="http://100.64.0.10:8765", http_client=FakeHTTPFlaky())
    res = client.wait_for_pc_ready(
        max_wait_sec=5.0,
        poll_interval_sec=0.05,
        on_ready=ready_events.append,
        sleep_fn=lambda _s: None,
    )
    assert res.ready is True
    assert res.attempts == 3
    assert len(ready_events) == 1

    # Case B: Cancelled via stop_event before polling starts
    stop_ev = threading.Event()
    stop_ev.set()
    res_cancel = client.wait_for_pc_ready(stop_event=stop_ev)
    assert res_cancel.ready is False
    assert res_cancel.cancelled is True

    # Case C: Times out cleanly when PC never wakes
    class FakeHTTPAlwaysDown:
        def get(self, url, timeout=3.0):
            raise requests.exceptions.ConnectionError("still asleep")

    c_down = PiPCHandoffClient(pc_base_url="http://100.64.0.10:8765", http_client=FakeHTTPAlwaysDown())
    res_to = c_down.wait_for_pc_ready(max_wait_sec=0.5, poll_interval_sec=0.1)
    assert res_to.ready is False
    assert res_to.timed_out is True


# ---------------------------------------------------------------------------
# 3. Voice Utterance Forwarding (forward_voice_pcm)
# ---------------------------------------------------------------------------


def test_forward_voice_pcm_happy_path_auth_error_and_offline():
    from pi_node.pc_handoff import PiPCHandoffClient

    pcm = (np.ones(1600, dtype=np.int16) * 400).tobytes()
    captured: Dict[str, Any] = {}

    class FakeHTTPVoiceOK:
        def post(self, url, headers=None, files=None, data=None, timeout=45.0):
            captured["url"] = url
            captured["headers"] = headers
            captured["files"] = files
            captured["data"] = data
            return _FakeResponse(
                200,
                {
                    "status": "success",
                    "transcribed_text": "What time is it?",
                    "reply_text": "It is 3:45 PM.",
                    "action": "chat",
                    "session_id": "sess_pi_1",
                },
            )

    c_ok = PiPCHandoffClient(
        pc_base_url="http://100.64.0.10:8765",
        pc_access_token="secret-host-token",
        http_client=FakeHTTPVoiceOK(),
    )
    r_ok = c_ok.forward_voice_pcm(pcm)
    assert r_ok.ok is True
    assert r_ok.transcribed_text == "What time is it?"
    assert r_ok.reply_text == "It is 3:45 PM."
    assert r_ok.session_id == "sess_pi_1"
    assert captured["url"] == "http://100.64.0.10:8765/api/voice"
    assert captured["headers"]["Authorization"] == "Bearer secret-host-token"
    assert "audio" in captured["files"]

    # Empty PCM fails closed
    assert c_ok.forward_voice_pcm(b"").ok is False

    # 401 Auth failure -> ok=False, pc_offline=False
    class FakeHTTP401:
        def post(self, *a, **kw):
            return _FakeResponse(401, {"detail": "Unauthorized"})

    r_401 = PiPCHandoffClient(pc_base_url="http://100.64.0.10:8765", http_client=FakeHTTP401()).forward_voice_pcm(pcm)
    assert r_401.ok is False
    assert r_401.status_code == 401
    assert r_401.pc_offline is False

    # Connection error -> ok=False, pc_offline=True (hooks into Day 11 Offline Fallback)
    class FakeHTTPDown:
        def post(self, *a, **kw):
            raise requests.exceptions.ConnectionError("PC asleep")

    r_down = PiPCHandoffClient(pc_base_url="http://100.64.0.10:8765", http_client=FakeHTTPDown()).forward_voice_pcm(pcm)
    assert r_down.ok is False
    assert r_down.pc_offline is True


# ---------------------------------------------------------------------------
# 4. End-to-End PiLocalIntentHandler: WoL -> "Desktop is ready." & Voice Handoff
# ---------------------------------------------------------------------------


def test_wol_triggers_readiness_poll_and_announces_desktop_ready(tmp_path):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient
    from pi_node.wol import WolResult

    (tmp_path / "config.json").write_text(
        json.dumps({
            "pi_node": {
                "pc_mac": "AA:BB:CC:DD:EE:FF",
                "pc_base_url": "http://100.64.0.10:8765",
                "pc_wake_poll_interval_sec": 0.05,
                "pc_wake_poll_timeout_sec": 3.0,
            }
        }),
        encoding="utf-8",
    )

    class FakeHTTPBooting:
        def __init__(self):
            self.n = 0

        def get(self, url, timeout=3.0):
            self.n += 1
            if self.n < 2:
                raise requests.exceptions.ConnectionError("booting")
            return _FakeResponse(200, {"status": "ok", "version": "12.0.0"})

    spoken: List[str] = []
    ready_ev = threading.Event()

    handoff = PiPCHandoffClient(
        project_root=str(tmp_path),
        http_client=FakeHTTPBooting(),
    )
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        wol_sender=lambda mac, **kw: WolResult(ok=True, mac=mac, broadcast=kw["broadcast"], port=kw["port"], packets_sent=3),
        speaker=lambda text, **_kw: spoken.append(text) or True,
        pc_handoff=handoff,
        on_pc_ready=lambda _r: ready_ev.set(),
    )

    res = handler.handle_transcript("open my desktop")
    assert res.ok is True
    assert ready_ev.wait(timeout=3.0)
    assert "Waking your desktop now." in spoken
    assert "Desktop is ready." in spoken


def test_non_wol_utterance_forwards_to_awake_pc_or_reports_offline(tmp_path):
    from pi_node.intent_handler import IntentResult, PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient

    (tmp_path / "config.json").write_text(
        json.dumps({"pi_node": {"pc_base_url": "http://100.64.0.10:8765", "pc_access_token": "tok123"}}),
        encoding="utf-8",
    )
    pcm = (np.ones(1600, dtype=np.int16) * 600).tobytes()

    # Case A: PC awake -> forwards PCM to /api/voice and speaks reply aloud
    class FakeHTTPAwake:
        def get(self, url, timeout=3.0):
            return _FakeResponse(200, {"status": "ok", "version": "12.0.0"})

        def post(self, url, **kw):
            return _FakeResponse(
                200,
                {
                    "status": "success",
                    "transcribed_text": "Check my reminders",
                    "reply_text": "You have one reminder at 5 PM.",
                    "session_id": "sess_awake",
                },
            )

    spoken: List[str] = []
    done = threading.Event()
    got: List[IntentResult] = []
    handler_awake = PiLocalIntentHandler(
        project_root=str(tmp_path),
        audio_capturer=lambda: pcm,
        transcriber=lambda _b: "check my reminders",
        speaker=lambda text, **_kw: spoken.append(text) or True,
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), http_client=FakeHTTPAwake()),
        on_result=lambda r: (got.append(r), done.set()),
    )
    assert handler_awake.handle_wake_event(object()) is True
    assert done.wait(timeout=3.0)
    assert got[0].intent == "pc_voice_handoff"
    assert got[0].handled is True
    assert got[0].ok is True
    assert spoken == ["You have one reminder at 5 PM."]

    # Case B: PC asleep -> returns intent="pc_offline", handled=False cleanly
    class FakeHTTPAsleep:
        def get(self, url, timeout=3.0):
            raise requests.exceptions.ConnectionError("PC off")

    done2 = threading.Event()
    got2: List[IntentResult] = []
    handler_asleep = PiLocalIntentHandler(
        project_root=str(tmp_path),
        audio_capturer=lambda: pcm,
        transcriber=lambda _b: "what is the weather",
        speaker=lambda text, **_kw: True,
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), http_client=FakeHTTPAsleep()),
        on_result=lambda r: (got2.append(r), done2.set()),
    )
    assert handler_asleep.handle_wake_event(object()) is True
    assert done2.wait(timeout=3.0)
    assert got2[0].intent == "pc_offline"
    assert got2[0].handled is False
    assert got2[0].ok is False


# ---------------------------------------------------------------------------
# 5. PC Kokoro Audio Playback via aplay + Trusted Pi 4 Scope on /api/voice
# ---------------------------------------------------------------------------


def test_pi_plays_pc_kokoro_wav_via_aplay_and_falls_back_on_error(tmp_path, monkeypatch, caplog):
    import base64
    import logging
    import subprocess
    import types
    import pi_node.intent_handler as ih_mod
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient, pcm_to_wav_bytes

    (tmp_path / "config.json").write_text(
        json.dumps({"pi_node": {"pc_base_url": "http://100.64.0.10:8765", "pc_access_token": "tok123"}}),
        encoding="utf-8",
    )
    pcm = (np.ones(1600, dtype=np.int16) * 500).tobytes()
    kokoro_wav = pcm_to_wav_bytes(pcm, sample_rate=24000)
    kokoro_b64 = base64.b64encode(kokoro_wav).decode("ascii")

    sent_headers: Dict[str, Any] = {}

    class FakeHTTPWithKokoro:
        def get(self, url, timeout=3.0):
            return _FakeResponse(200, {"status": "ok", "version": "12.0.0"})

        def post(self, url, headers=None, **kw):
            sent_headers.update(headers or {})
            return _FakeResponse(
                200,
                {
                    "status": "success",
                    "transcribed_text": "Open Spotify",
                    "reply_text": "Opening Spotify now.",
                    "audio_base64": kokoro_b64,
                },
            )

    aplay_calls: List[Dict[str, Any]] = []

    def fake_subprocess_run(cmd, **kw):
        aplay_calls.append({"cmd": cmd, "input": kw.get("input"), "check": kw.get("check"), "timeout": kw.get("timeout")})
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(ih_mod.subprocess, "run", fake_subprocess_run)

    spoken_fallback: List[str] = []
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        speaker=lambda text, **_kw: spoken_fallback.append(text) or True,
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), http_client=FakeHTTPWithKokoro()),
    )

    with caplog.at_level(logging.INFO, logger="libra.pi_intent"):
        res = handler.forward_pcm_to_pc(pcm)

    assert res.ok is True
    assert sent_headers.get("X-Libra-Client") == "pi_node"
    assert len(aplay_calls) == 1
    assert aplay_calls[0]["cmd"] == ["aplay", "-q", "-"]
    assert aplay_calls[0]["input"] == kokoro_wav
    assert aplay_calls[0]["check"] is True
    assert aplay_calls[0]["timeout"] >= 60.0  # Dynamic timeout (>= 60s, never hardcoded 30s)
    assert spoken_fallback == []  # Kokoro played, so espeak-ng fallback was NOT used
    assert any("Open Spotify" in r.message and "PC Kokoro (aplay)" in r.message for r in caplog.records)

    # Dynamic timeout for a 75-second WAV -> 75 + 15 = 90s
    long_wav = pcm_to_wav_bytes(b"\x00\x00" * (16000 * 75), sample_rate=16000)
    assert PiLocalIntentHandler._estimate_wav_timeout_sec(long_wav) == pytest.approx(90.0)
    assert PiLocalIntentHandler._estimate_wav_timeout_sec(b"not-a-wav") == pytest.approx(180.0)

    # If aplay raises TimeoutExpired, do NOT fall back to espeak-ng!
    def timeout_run(*_a, **_kw):
        raise subprocess.TimeoutExpired(["aplay", "-q", "-"], timeout=90.0)

    monkeypatch.setattr(ih_mod.subprocess, "run", timeout_run)
    res_to = handler.forward_pcm_to_pc(pcm)
    assert res_to.ok is True
    assert spoken_fallback == []  # Must stay silent instead of double-speaking with espeak-ng

    # If aplay fails to start (e.g. FileNotFoundError / CalledProcessError), fall back to espeak-ng
    def failing_run(*_a, **_kw):
        raise FileNotFoundError("aplay not found")

    monkeypatch.setattr(ih_mod.subprocess, "run", failing_run)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="libra.pi_intent"):
        res2 = handler.forward_pcm_to_pc(pcm)

    assert res2.ok is True
    assert spoken_fallback == ["Opening Spotify now."]
    assert any("local Piper/TTS" in r.message for r in caplog.records)


def test_web_server_api_voice_trusts_pi_node_but_sandboxes_public_funnel(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    import web.server as srv
    from core.memory import SemanticMemory
    from pi_node.pc_handoff import pcm_to_wav_bytes

    fake_keyring = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    host_token = "pi4-trusted-host-token-2026"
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
        }),
        encoding="utf-8",
    )

    recorded_scopes: List[str] = []

    class FakeSTT:
        def transcribe(self, _audio_np):
            return "open notepad"

    mem = SemanticMemory(db_path=str(tmp_path / "voice_trust.db"))
    fake_llm = SimpleNamespace(
        memory=mem,
        stt=FakeSTT(),
        dispatcher=None,
        model_manager=None,
        document_rag=None,
        vram_governor=None,
    )

    def fake_process_command(text, *, client_scope="remote_web", dry_run=False, session_id=None):
        recorded_scopes.append(client_scope)
        return {"status": "success", "action": "launch_app", "voice_response": "Opening Notepad."}

    fake_hub = SimpleNamespace(llm=fake_llm, process_command=fake_process_command)
    app = srv.create_app(hub=fake_hub, config_path=str(cfg_file))
    monkeypatch.setattr(srv, "synthesize_sentence_wav_b64", lambda _sup, _txt: "UklGRg==")

    client = TestClient(app)
    pcm = (np.ones(1600, dtype=np.int16) * 400).tobytes()
    wav_bytes = pcm_to_wav_bytes(pcm, sample_rate=16000)

    from core.wake_arbitrator import mark_local_idle, mark_local_wake, reset_arbitration_state
    reset_arbitration_state()
    try:
        # 1. Valid Host Bearer token + X-Libra-Client: pi_node -> trusted local_desktop scope
        #    (works both directly and when routed via Tailscale Funnel)
        r_pi = client.post(
            "/api/voice",
            headers={
                "Authorization": f"Bearer {host_token}",
                "X-Libra-Client": "pi_node",
                "X-Forwarded-For": "100.87.162.10",
                "X-Forwarded-Host": "libra-beta.note-loggerhead.ts.net",
            },
            files={"audio": ("utterance.wav", wav_bytes, "audio/wav")},
        )
        assert r_pi.status_code == 200
        assert r_pi.json()["client_scope"] == "local_desktop"
        assert r_pi.json()["audio_base64"] == "UklGRg=="
        assert recorded_scopes[-1] == "local_desktop"

        # 2. Public Funnel browser request WITHOUT X-Libra-Client: pi_node stays strictly sandboxed in remote_host
        r_funnel = client.post(
            "/api/voice",
            headers={
                "Authorization": f"Bearer {host_token}",
                "X-Forwarded-For": "203.0.113.42",
                "X-Forwarded-Host": "libra-beta.note-loggerhead.ts.net",
            },
            files={"audio": ("utterance.wav", wav_bytes, "audio/wav")},
        )
        assert r_funnel.status_code == 200
        assert r_funnel.json()["client_scope"] == "remote_host"
        assert recorded_scopes[-1] == "remote_host"

        # 3. Wake-word collision arbitration: while Windows PC mic is active or within 5s of wake,
        #    Pi 4 request immediately returns ignored_duplicate without invoking process_command!
        prev_count = len(recorded_scopes)
        mark_local_wake(active=True)
        r_dup = client.post(
            "/api/voice",
            headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"},
            files={"audio": ("utterance.wav", wav_bytes, "audio/wav")},
        )
        assert r_dup.status_code == 200
        assert r_dup.json() == {"status": "ignored_duplicate", "reply_text": "", "audio_base64": ""}
        assert len(recorded_scopes) == prev_count

        # Still suppressed within 5s after mark_local_idle()
        mark_local_idle()
        r_dup2 = client.post(
            "/api/voice",
            headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"},
            files={"audio": ("utterance.wav", wav_bytes, "audio/wav")},
        )
        assert r_dup2.status_code == 200
        assert r_dup2.json()["status"] == "ignored_duplicate"
        assert len(recorded_scopes) == prev_count
    finally:
        reset_arbitration_state()


def test_pi_intent_handler_silently_ignores_duplicate_wake(tmp_path):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient

    (tmp_path / "config.json").write_text(
        json.dumps({"pi_node": {"pc_base_url": "http://100.64.0.10:8765", "pc_access_token": "tok123"}}),
        encoding="utf-8",
    )

    class FakeHTTPDuplicate:
        def get(self, url, timeout=3.0):
            return _FakeResponse(200, {"status": "ok"})

        def post(self, url, **kw):
            return _FakeResponse(200, {"status": "ignored_duplicate", "reply_text": "", "audio_base64": ""})

    spoken: List[str] = []
    kokoro_played: List[bytes] = []
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        speaker=lambda text, **_kw: spoken.append(text) or True,
        kokoro_player=lambda wav: kokoro_played.append(wav) or True,
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), http_client=FakeHTTPDuplicate()),
    )
    pcm = (np.ones(1600, dtype=np.int16) * 400).tobytes()
    res = handler.forward_pcm_to_pc(pcm)
    assert res.ok is True
    assert res.handled is True
    assert res.intent == "ignored_duplicate"
    assert spoken == []
    assert kokoro_played == []

