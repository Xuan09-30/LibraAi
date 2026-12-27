"""
TDD unit tests for:
1. Two-phase Pi 4 utterance recording (`utterance_start_timeout_sec`, `wake_ack_post_delay_sec`,
   `utterance_silence_sec=1.4`, `utterance_max_sec=7.5`, stale frame flush, clean Phase-1 timeout abort).
2. Whisper foreign-language / silence hallucination guards (`language="en"`, `vad_filter=True`,
   dropping segments with `no_speech_prob > 0.75` and punctuation-only/empty transcripts) on both
   Windows (`core/stt.py` + `web/server.py` `/api/voice`) and Ubuntu Sub-Brain (`remote_node/sub_brain.py`).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from types import SimpleNamespace
from typing import Any, Dict, List

import numpy as np
import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def _make_pcm_chunk(amplitude: int, samples: int = 1280) -> bytes:
    """Creates a single 80ms (1280-sample @ 16kHz) int16 mono PCM chunk with given constant amplitude."""
    return (np.ones(samples, dtype=np.int16) * int(amplitude)).tobytes()


class _FakeMicStream:
    """Deterministic fake PyAudio input stream for two-phase capture tests."""

    def __init__(self, chunks: List[bytes], *, stale_available: int = 0):
        self._chunks = list(chunks)
        self._idx = 0
        self._stale_available = int(stale_available)
        self.flushed_samples = 0
        self.closed = False

    def get_read_available(self) -> int:
        return self._stale_available

    def read(self, num_frames: int, exception_on_overflow: bool = False) -> bytes:
        if self._stale_available > 0 and num_frames == self._stale_available:
            self.flushed_samples += self._stale_available
            self._stale_available = 0
            return _make_pcm_chunk(900, samples=num_frames)
        if self._idx < len(self._chunks):
            out = self._chunks[self._idx]
            self._idx += 1
            return out
        return _make_pcm_chunk(0, samples=num_frames)

    def stop_stream(self):
        pass

    def close(self):
        self.closed = True


# ---------------------------------------------------------------------------
# 1. Config defaults + Two-Phase Utterance Recording
# ---------------------------------------------------------------------------


def test_config_pi_node_and_stt_defaults():
    cfg_path = os.path.join(PROJECT_ROOT, "config.json")
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    pi_cfg = cfg["pi_node"]
    assert float(pi_cfg["utterance_start_timeout_sec"]) == pytest.approx(3.5)
    assert float(pi_cfg["wake_ack_post_delay_sec"]) == pytest.approx(0.08)
    assert float(pi_cfg["utterance_silence_sec"]) == pytest.approx(1.4)
    assert float(pi_cfg["utterance_max_sec"]) == pytest.approx(7.5)

    stt_cfg = cfg["stt"]
    assert stt_cfg["language"] == "en"
    assert stt_cfg["vad_filter"] is True


def test_two_phase_recorder_waits_through_initial_silence_and_captures_slow_phrase(tmp_path):
    """
    Waits through 2.0s of initial silence (25 chunks @ 80ms) before speech starts,
    captures a slow phrase ('good' -> 0.96s pause -> 'night') without cutting off mid-phrase,
    flushes stale buffered mic frames first, and terminates cleanly after 1.4s trailing silence.
    """
    from pi_node.intent_handler import PiLocalIntentHandler

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "pi_node": {
                "utterance_start_timeout_sec": 3.5,
                "wake_ack_post_delay_sec": 0.20,
                "utterance_silence_sec": 1.4,
                "utterance_max_sec": 7.5,
            }
        }),
        encoding="utf-8",
    )

    # 80ms per chunk (1280 samples @ 16kHz):
    # - 25 silent chunks (2.00s initial silence during Phase 1)
    # - 5 speech chunks ("good", amplitude 1500 -> 0.40s)
    # - 12 silent chunks (0.96s pause mid-phrase; < 1.4s so must NOT cut off!)
    # - 5 speech chunks ("night", amplitude 2200 -> 0.40s)
    # - 25 trailing silent chunks (2.00s; should stop after ~18 silent chunks = 1.44s)
    chunks = (
        [_make_pcm_chunk(0)] * 25
        + [_make_pcm_chunk(1500)] * 5
        + [_make_pcm_chunk(0)] * 12
        + [_make_pcm_chunk(2200)] * 5
        + [_make_pcm_chunk(0)] * 25
    )
    fake_stream = _FakeMicStream(chunks, stale_available=2560)

    handler = PiLocalIntentHandler(project_root=str(tmp_path), config_path="config.json")
    pcm = handler.capture_utterance_pcm(stream_factory=lambda: fake_stream)

    assert fake_stream.flushed_samples == 2560, "Expected stale mic frames to be flushed before Phase 1"
    assert fake_stream.closed is True
    assert len(pcm) > 0

    arr = np.frombuffer(pcm, dtype=np.int16)
    # Both speech words ('good'=1500 and 'night'=2200) must be present in captured PCM
    assert int(np.sum(arr == 1500)) == 5 * 1280
    assert int(np.sum(arr == 2200)) == 5 * 1280
    # Captured audio must NOT include all 25 chunks (2.0s) of Phase-1 initial silence
    # and must stop once ~1.4s trailing silence elapses (well short of 7.5s max)
    dur_sec = len(arr) / 16000.0
    assert 2.0 <= dur_sec <= 4.2


def test_two_phase_recorder_aborts_on_phase1_timeout_and_skips_stt(tmp_path, caplog):
    """
    If user stays silent longer than `utterance_start_timeout_sec` (3.5s),
    capture returns empty bytes, logs `[PiWake] No speech detected after wake ack; skipping STT`,
    and `handle_wake_event` does NOT send empty/silent audio to Windows or chenserver.
    Also verifies `wake_ack_post_delay_sec` (0.20s) pause after wake_ack playback.
    """
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "wakeword": {"ack_enabled": True, "ack_sound_path": str(tmp_path / "wake_ack.wav")},
            "pi_node": {
                "pc_base_url": "http://100.64.0.10:8765",
                "ack_enabled": True,
                "utterance_start_timeout_sec": 3.5,
                "wake_ack_post_delay_sec": 0.08,
                "utterance_silence_sec": 1.4,
                "utterance_max_sec": 7.5,
            },
        }),
        encoding="utf-8",
    )

    # 60 silent chunks = 4.8s (> 3.5s start timeout)
    silent_stream = _FakeMicStream([_make_pcm_chunk(0)] * 60)

    voice_posts: List[str] = []
    sleeps: List[float] = []

    class FakeHTTP:
        def get(self, url, timeout=None):
            raise ConnectionError("PC asleep")

        def post(self, url, **kw):
            voice_posts.append(url)
            raise AssertionError("Should NEVER POST silent/empty audio to Windows or subbrain")

    done = threading.Event()
    results = []
    handoff = PiPCHandoffClient(project_root=str(tmp_path), config_path="config.json", http_client=FakeHTTP())
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        config_path="config.json",
        pc_handoff=handoff,
        subbrain_http=FakeHTTP(),
        ack_player=lambda _b: True,
        sleep_fn=lambda s: sleeps.append(s),
        audio_capturer=lambda: handler.capture_utterance_pcm(stream_factory=lambda: silent_stream),
        on_result=lambda r: (results.append(r), done.set()),
    )

    with caplog.at_level(logging.INFO, logger="libra.pi_intent"):
        assert handler.handle_wake_event(SimpleNamespace(score=0.9)) is True
        assert done.wait(timeout=3.0)

    assert results and results[0].intent == "no_speech_timeout"
    assert voice_posts == []
    assert any(0.05 <= s <= 0.11 for s in sleeps), f"Expected ~0.08s post-ack echo settle sleep, got {sleeps}"
    assert any("[PiWake] No speech detected after wake ack; skipping STT" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# 2. Whisper Foreign-Language / Silence Hallucination Guards
# ---------------------------------------------------------------------------


def test_windows_stt_and_api_voice_enforce_en_vad_and_drop_high_no_speech_and_punct(tmp_path, monkeypatch):
    """
    Verifies:
      - `SpeechToText` passes `language="en"` (configurable via `stt.language`) and `vad_filter=True`
      - Drops segments with `no_speech_prob > 0.75` and rejects empty/punctuation-only transcripts
      - `POST /api/voice` returns `status="unrecognized"` cleanly without invoking the LLM
    """
    import core.stt as stt_mod
    import web.server as srv
    from core.memory import SemanticMemory
    from core.wake_arbitrator import reset_arbitration_state
    from pi_node.pc_handoff import pcm_to_wav_bytes

    transcribe_kwargs_log: List[Dict[str, Any]] = []
    seg_scenario = {"segments": []}

    class FakeFasterWhisperModel:
        def transcribe(self, audio_np, **kwargs):
            transcribe_kwargs_log.append(dict(kwargs))
            return iter(seg_scenario["segments"]), SimpleNamespace(no_speech_prob=0.10)

    stt = stt_mod.SpeechToText(lazy_load=True)
    stt.use_faster = True
    stt.model = FakeFasterWhisperModel()

    # Valid speech PCM (above noise floor)
    loud_audio = np.sin(np.linspace(0, 200, 16000)).astype(np.float32) * 0.3

    # Case A: Mixed good segment + high no_speech_prob (> 0.75) Thai hallucination segment -> hallucination dropped!
    seg_scenario["segments"] = [
        SimpleNamespace(text="good night", no_speech_prob=0.05, avg_logprob=-0.20, compression_ratio=1.0),
        SimpleNamespace(text="๑๒๓ สวัสดี", no_speech_prob=0.88, avg_logprob=-0.40, compression_ratio=1.0),
    ]
    res_mixed = stt.transcribe_with_metadata(loud_audio)
    assert transcribe_kwargs_log[-1]["language"] == "en"
    assert transcribe_kwargs_log[-1]["vad_filter"] is True
    assert res_mixed["rejected"] is False
    assert res_mixed["text"] == "good night"
    assert "สวัสดี" not in res_mixed["text"]

    # Case B: All segments have no_speech_prob > 0.75 -> rejected cleanly
    seg_scenario["segments"] = [
        SimpleNamespace(text="๑๒๓", no_speech_prob=0.82, avg_logprob=-0.30, compression_ratio=1.0),
    ]
    res_high_ns = stt.transcribe_with_metadata(loud_audio)
    assert res_high_ns["rejected"] is True
    assert res_high_ns["text"] == ""

    # Case C: Punctuation-only transcript -> rejected cleanly
    seg_scenario["segments"] = [
        SimpleNamespace(text="... ! ? ,", no_speech_prob=0.10, avg_logprob=-0.20, compression_ratio=1.0),
    ]
    res_punct = stt.transcribe_with_metadata(loud_audio)
    assert res_punct["rejected"] is True
    assert res_punct["text"] == ""

    # Case D: POST /api/voice rejects punctuation-only / empty transcripts without calling process_command
    reset_arbitration_state()
    fake_keyring = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    host_token = "tok-whisper-guard-2026"
    srv_dir = tmp_path / "srv_stt"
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
            "pi_node": {"suppress_during_gaming_shield": False},
            "stt": {"language": "en", "vad_filter": True},
        }),
        encoding="utf-8",
    )

    llm_calls = {"n": 0}
    mem = SemanticMemory(db_path=str(srv_dir / "stt.db"))
    fake_llm = SimpleNamespace(
        memory=mem,
        stt=stt,
        tts=None,
        dispatcher=None,
        model_manager=None,
        document_rag=None,
        vram_governor=None,
        window_engine=None,
    )
    fake_hub = SimpleNamespace(
        llm=fake_llm,
        process_command=lambda *a, **k: (llm_calls.__setitem__("n", llm_calls["n"] + 1) or {"status": "success"}),
    )
    app = srv.create_app(hub=fake_hub, config_path=str(cfg_file))
    client = TestClient(app)

    wav_bytes = pcm_to_wav_bytes((loud_audio * 32767.0).astype(np.int16).tobytes(), sample_rate=16000)
    r = client.post(
        "/api/voice",
        headers={"Authorization": f"Bearer {host_token}", "X-Libra-Client": "pi_node"},
        files={"audio": ("u.wav", wav_bytes, "audio/wav")},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "unrecognized"
    assert body["transcribed_text"] == ""
    assert llm_calls["n"] == 0


def test_subbrain_passes_en_vad_filter_and_drops_high_no_speech_and_punctuation():
    """
    Verifies `remote_node/sub_brain.py`:
      - Passes `language="en"` and `vad_filter=True` to Faster-Whisper
      - Drops segments with `no_speech_prob > 0.75`
      - Rejects empty / punctuation-only transcripts so Ollama is never called on silence hallucinations
    """
    from remote_node.sub_brain import create_subbrain_app, transcribe_audio_with_whisper_model

    calls: List[Dict[str, Any]] = []

    class FakeSubWhisper:
        def __init__(self, segments):
            self._segments = segments

        def transcribe(self, audio_np, **kwargs):
            calls.append(dict(kwargs))
            return iter(self._segments), SimpleNamespace(language="en")

    audio = np.ones(16000, dtype=np.float32) * 0.2

    # 1. Good segment kept, high no_speech_prob (>0.75) Thai hallucination dropped
    mdl1 = FakeSubWhisper([
        SimpleNamespace(text="good morning", no_speech_prob=0.10),
        SimpleNamespace(text="สวัสดี 123", no_speech_prob=0.80),
    ])
    txt1 = transcribe_audio_with_whisper_model(mdl1, audio)
    assert calls[-1]["language"] == "en"
    assert calls[-1]["vad_filter"] is True
    assert txt1 == "good morning"

    # 2. Only high no_speech_prob segments -> returns ""
    mdl2 = FakeSubWhisper([
        SimpleNamespace(text="๑๒๓", no_speech_prob=0.90),
    ])
    assert transcribe_audio_with_whisper_model(mdl2, audio) == ""

    # 3. Punctuation-only transcript -> returns ""
    mdl3 = FakeSubWhisper([
        SimpleNamespace(text="... --- !!!", no_speech_prob=0.05),
    ])
    assert transcribe_audio_with_whisper_model(mdl3, audio) == ""

    # 4. POST /subbrain/voice with punctuation-only transcript returns unrecognized without calling LLM
    ollama_calls = {"n": 0}
    app = create_subbrain_app(
        transcriber=lambda _arr: "...",
        llm_fn=lambda _q: (ollama_calls.__setitem__("n", ollama_calls["n"] + 1) or "should not run"),
        tts_fn=lambda _t: "",
    )
    client = TestClient(app)
    resp = client.post("/subbrain/voice", data={"transcript": "... !!!"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "unrecognized"
    assert body["transcript"] == ""
    assert body["reply_text"] == ""
    assert ollama_calls["n"] == 0


def test_capture_utterance_preserves_8_chunks_640ms_pre_onset_audio(tmp_path):
    """
    Verifies Phase-1 rolling pre-onset buffer retains 8 chunks (~640ms @ 80ms/chunk)
    so a quiet opening word ('What', 'Good', 'Open') is preserved when speech onset
    crosses the RMS threshold on the second syllable.
    """
    from pi_node.intent_handler import PiLocalIntentHandler

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "pi_node": {
                "utterance_start_timeout_sec": 3.5,
                "wake_ack_post_delay_sec": 0.08,
                "utterance_silence_sec": 1.4,
                "utterance_max_sec": 7.5,
            }
        }),
        encoding="utf-8",
    )

    # 2 early quiet chunks (amps 10, 11) + 8 pre-onset opening-word chunks (amps 101..108, all < 350 RMS)
    # + 4 loud onset chunks (amp 1500) + 20 trailing silent chunks
    pre_early = [_make_pcm_chunk(10), _make_pcm_chunk(11)]
    pre_opening_word = [_make_pcm_chunk(101 + i) for i in range(8)]
    loud_onset = [_make_pcm_chunk(1500)] * 4
    trailing_silence = [_make_pcm_chunk(0)] * 20

    fake_stream = _FakeMicStream(pre_early + pre_opening_word + loud_onset + trailing_silence)
    handler = PiLocalIntentHandler(project_root=str(tmp_path), config_path="config.json")
    pcm = handler.capture_utterance_pcm(stream_factory=lambda: fake_stream)
    arr = np.frombuffer(pcm, dtype=np.int16)

    # All 8 pre-onset chunks (640ms) MUST be preserved in order before the onset chunk
    for i in range(8):
        expected_amp = 101 + i
        assert int(np.sum(arr == expected_amp)) == 1280, f"Pre-onset chunk {i} (amp={expected_amp}) was clipped!"
    # Earlier chunks outside the 8-chunk window should not be included
    assert int(np.sum(arr == 10)) == 0
    assert int(np.sum(arr == 11)) == 0


@pytest.mark.parametrize(
    "query",
    [
        "What time is it?",
        "what's the time",
        "time is it.",
        "current time",
        "tell me the time",
    ],
)
def test_subbrain_deterministic_kl_time_fast_path_handles_clipped_and_full_queries(query, monkeypatch, caplog):
    """
    Verifies POST /subbrain/voice intercepts full and clipped time queries before Ollama,
    returns live Asia/Kuala_Lumpur time, never invokes the LLM, and logs the matched `fast_time` route.
    """
    import datetime as dt
    from zoneinfo import ZoneInfo
    from remote_node.sub_brain import create_subbrain_app

    monkeypatch.setenv("SUBBRAIN_TIMEZONE", "Asia/Kuala_Lumpur")
    llm_calls = {"n": 0}
    app = create_subbrain_app(
        llm_fn=lambda _q: (llm_calls.__setitem__("n", llm_calls["n"] + 1) or "LLM SHOULD NOT RUN"),
        tts_fn=lambda _t: "",
    )
    client = TestClient(app)

    expected_now = dt.datetime.now(ZoneInfo("Asia/Kuala_Lumpur"))
    expected_hour = expected_now.hour % 12 or 12
    expected_ampm = "AM" if expected_now.hour < 12 else "PM"

    with caplog.at_level(logging.INFO, logger="libra.sub_brain"):
        resp = client.post("/subbrain/voice", data={"transcript": query})

    assert resp.status_code == 200
    body = resp.json()
    assert llm_calls["n"] == 0, f"Time query {query!r} should never call Ollama!"
    assert body["fast_path"] is True
    assert body["route"] == "fast_time"
    assert f"{expected_hour}:" in body["reply_text"] and expected_ampm in body["reply_text"]
    assert any("fast_time" in rec.message and query in rec.message for rec in caplog.records)


@pytest.mark.parametrize(
    "phrase",
    [
        "Good morning.",
        "morning.",
        "good morning libra",
        "hey libra good morning",
    ],
)
def test_subbrain_good_morning_handles_full_and_clipped_morning_and_pi_executes_wol_and_volume(phrase, tmp_path, caplog):
    """
    Verifies:
      - POST /subbrain/voice intercepts full and clipped 'morning.' BEFORE LLM
      - Returns KL weather briefing + pi_action {'set_volume_pct': 75, 'wake_pc': True}
      - Logs transcript and route `good_morning`
      - PiLocalIntentHandler restores S2816 volume to 75% and fires WoL magic packet on that response
    """
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient
    from pi_node.wol import WolResult
    from remote_node.sub_brain import create_subbrain_app

    llm_calls = {"n": 0}
    sub_app = create_subbrain_app(
        default_city="Kuala Lumpur",
        weather_fn=lambda city="Kuala Lumpur": f"In {city}, it is 29 degrees Celsius and sunny.",
        llm_fn=lambda _q: (llm_calls.__setitem__("n", llm_calls["n"] + 1) or "LLM SHOULD NOT RUN"),
        tts_fn=lambda _t: "",
    )
    sub_client = TestClient(sub_app)

    with caplog.at_level(logging.INFO, logger="libra.sub_brain"):
        resp = sub_client.post("/subbrain/voice", data={"transcript": phrase})

    assert resp.status_code == 200
    body = resp.json()
    assert llm_calls["n"] == 0
    assert body["status"] == "good_morning"
    assert body["intent"] == "GOOD_MORNING"
    assert body["route"] == "good_morning"
    assert "Kuala Lumpur" in body["reply_text"] and "29 degrees" in body["reply_text"]
    assert body["pi_action"] == {"set_volume_pct": 75, "wake_pc": True}
    assert any("good_morning" in rec.message and phrase in rec.message for rec in caplog.records)

    # End-to-end PiLocalIntentHandler consuming the exact sub_brain response when PC is asleep
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "pi_node": {
                "pc_mac": "AA:BB:CC:DD:EE:FF",
                "pc_base_url": "http://100.64.0.10:8765",
                "ubuntu_subbrain_url": "http://100.87.162.69:8795",
                "morning_volume_pct": 75,
                "default_city": "Kuala Lumpur",
                "ack_enabled": False,
            }
        }),
        encoding="utf-8",
    )

    class AsleepPcHTTP:
        def get(self, url, timeout=None):
            raise ConnectionError("PC asleep")

    class SubBrainAdapterHTTP:
        def get(self, url, timeout=None):
            return sub_client.get("/subbrain/health")

        def post(self, url, headers=None, files=None, data=None, timeout=None):
            return sub_client.post("/subbrain/voice", data={"transcript": phrase})

    vols: List[int] = []
    wols: List[str] = []
    spoken: List[str] = []
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        config_path="config.json",
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), config_path="config.json", http_client=AsleepPcHTTP()),
        subbrain_http=SubBrainAdapterHTTP(),
        wol_sender=lambda mac, **kw: (wols.append(mac) or WolResult(ok=True, mac=mac, broadcast="255.255.255.255", port=9, packets_sent=3)),
        volume_setter=lambda pct, **kw: (vols.append(pct) or True),
        weather_fetcher=lambda city="Kuala Lumpur": f"In {city}, it is 29 degrees Celsius and sunny.",
        speaker=lambda txt, **kw: (spoken.append(txt) or True),
        enable_wake_readiness_poll=False,
    )
    pcm = _make_pcm_chunk(1000)
    res = handler.forward_pcm_to_pc(pcm)
    assert res.handled is True
    assert res.intent == "macro_good_morning"
    assert vols == [75]
    assert wols == ["AA:BB:CC:DD:EE:FF"]
    assert any("Kuala Lumpur" in s for s in spoken)

