"""
Phase 2, Day 8 Verification Tests — Pi 4 Audio, OpenWakeWord Service & Speaker Voice Lock:
- core/wakeword_loader.py: Hey_Libra.onnx + custom_verifier_models voice lock & graceful fallbacks
- scripts/train_voice_verifier.py: WAV clip validation, fail-closed checks, atomic .pkl output
- pi_node/audio_check.py: RMS/Peak dBFS classification (too_quiet / optimal / clipping) & 440Hz tone
- pi_node/wakeword_service.py: 1280-sample framing, threshold & cooldown gating, finally cleanup
- pi_node/libra-wakeword.service: systemd unit directives
"""

from __future__ import annotations

import json
import os
import sys
import types
import wave
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def _write_wav(path: Path, duration_sec: float = 1.0, sample_rate: int = 16000, amplitude: int = 5000, sampwidth: int = 2):
    n = int(round(sample_rate * duration_sec))
    t = np.arange(n, dtype=np.float32) / float(sample_rate)
    samples = (np.sin(2.0 * np.pi * 440.0 * t) * amplitude).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        if sampwidth == 2:
            wf.writeframes(samples.tobytes())
        else:
            wf.writeframes(bytes([128] * n))


# ---------------------------------------------------------------------------
# 1. Shared WakeWord & Voice-Lock Loader (core/wakeword_loader.py)
# ---------------------------------------------------------------------------


def test_wakeword_loader_activates_voice_lock_when_verifier_exists(tmp_path):
    from core.wakeword_loader import load_openwakeword_model

    ww_dir = tmp_path / "assets" / "wakewords"
    ww_dir.mkdir(parents=True)
    libra_onnx = ww_dir / "Hey_Libra.onnx"
    stop_onnx = ww_dir / "stop.onnx"
    verifier_pkl = ww_dir / "Hey_Libra_verifier.pkl"
    libra_onnx.write_bytes(b"onnx-libra")
    stop_onnx.write_bytes(b"onnx-stop")
    verifier_pkl.write_bytes(b"pkl-verifier")

    (tmp_path / "config.json").write_text(
        json.dumps({
            "wakeword": {
                "model_path": "assets/wakewords/Hey_Libra.onnx",
                "stop_model_path": "assets/wakewords/stop.onnx",
                "verifier_model_path": "assets/wakewords/Hey_Libra_verifier.pkl",
                "voice_lock_enabled": True,
                "custom_verifier_threshold": 0.35,
                "detection_threshold": 0.52,
            }
        }),
        encoding="utf-8",
    )

    init_calls: List[Dict[str, Any]] = []

    class FakeOWWModel:
        def __init__(self, **kwargs):
            init_calls.append(kwargs)

    res = load_openwakeword_model(str(tmp_path), include_stop=True, model_cls=FakeOWWModel)
    assert res.model is not None
    assert res.voice_lock_active is True
    assert "VOICE LOCK" in res.status_label
    assert res.custom_verifier_threshold == pytest.approx(0.35)
    assert res.detection_threshold == pytest.approx(0.52)
    assert len(init_calls) == 1
    assert init_calls[0]["custom_verifier_models"] == {"Hey_Libra": str(verifier_pkl)}
    assert init_calls[0]["custom_verifier_threshold"] == pytest.approx(0.35)


def test_wakeword_loader_falls_back_gracefully_on_missing_or_corrupt_verifier(tmp_path):
    from core.wakeword_loader import load_openwakeword_model

    ww_dir = tmp_path / "assets" / "wakewords"
    ww_dir.mkdir(parents=True)
    (ww_dir / "Hey_Libra.onnx").write_bytes(b"onnx-libra")
    (tmp_path / "config.json").write_text(json.dumps({"wakeword": {"voice_lock_enabled": True}}), encoding="utf-8")

    # Case A: Verifier .pkl missing -> loads base model cleanly
    calls: List[Dict[str, Any]] = []

    class FakeModelOK:
        def __init__(self, **kwargs):
            calls.append(kwargs)

    res_missing = load_openwakeword_model(str(tmp_path), include_stop=False, model_cls=FakeModelOK)
    assert res_missing.model is not None
    assert res_missing.voice_lock_active is False
    assert "VOICE LOCK" not in res_missing.status_label
    assert "custom_verifier_models" not in calls[0]

    # Case B: Corrupt verifier .pkl -> raises on verifier init, falls back to base model
    (ww_dir / "Hey_Libra_verifier.pkl").write_bytes(b"corrupt")

    class FakeModelCorruptVerifier:
        def __init__(self, **kwargs):
            if "custom_verifier_models" in kwargs:
                raise RuntimeError("corrupt pickle")

    res_corrupt = load_openwakeword_model(str(tmp_path), include_stop=False, model_cls=FakeModelCorruptVerifier)
    assert res_corrupt.model is not None
    assert res_corrupt.voice_lock_active is False
    assert "fallback" in res_corrupt.error.lower()

    # Case C: No .onnx models at all -> clean offline status
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    res_none = load_openwakeword_model(str(empty_root), model_cls=FakeModelOK)
    assert res_none.model is None
    assert "NO MODELS" in res_none.status_label


# ---------------------------------------------------------------------------
# 2. Voice-Lock Verifier Trainer (scripts/train_voice_verifier.py)
# ---------------------------------------------------------------------------


def test_train_voice_verifier_validation_and_atomic_output(tmp_path):
    from scripts.train_voice_verifier import train_voice_lock_verifier, validate_wav_clips

    pos_dir = tmp_path / "pos"
    neg_dir = tmp_path / "neg"
    pos_dir.mkdir()
    neg_dir.mkdir()
    model_path = tmp_path / "Hey_Libra.onnx"
    model_path.write_bytes(b"fake-onnx")
    out_pkl = tmp_path / "Hey_Libra_verifier.pkl"

    # Too-short clip and corrupt WAV are rejected
    _write_wav(pos_dir / "short.wav", duration_sec=0.1)
    (pos_dir / "corrupt.wav").write_bytes(b"not-a-wav")
    for i in range(3):
        _write_wav(pos_dir / f"ok_{i}.wav", duration_sec=1.0)

    v_pos = validate_wav_clips(str(pos_dir))
    assert len(v_pos.valid_paths) == 3
    assert len(v_pos.rejected) == 2

    # Only 2 negative clips -> fails closed with ValueError
    for i in range(2):
        _write_wav(neg_dir / f"neg_{i}.wav", duration_sec=1.0)
    with pytest.raises(ValueError, match="at least 3 valid negative"):
        train_voice_lock_verifier(str(pos_dir), str(neg_dir), model_path=str(model_path), output_path=str(out_pkl))

    # Add 3rd negative clip -> atomic training succeeds
    _write_wav(neg_dir / "neg_2.wav", duration_sec=1.0)
    captured = {}

    def fake_trainer(positive_reference_clips, negative_reference_clips, output_path, model_name):
        captured["pos"] = positive_reference_clips
        captured["neg"] = negative_reference_clips
        captured["model_name"] = model_name
        Path(output_path).write_bytes(b"trained-verifier-bytes")

    res = train_voice_lock_verifier(
        str(pos_dir),
        str(neg_dir),
        model_path=str(model_path),
        output_path=str(out_pkl),
        trainer_fn=fake_trainer,
    )
    assert res["status"] == "trained"
    assert res["positive_clips"] == 3
    assert res["negative_clips"] == 3
    assert out_pkl.read_bytes() == b"trained-verifier-bytes"
    assert not (tmp_path / "Hey_Libra_verifier.pkl.tmp").exists()

    # If trainer crashes, .tmp is cleaned up and existing out_pkl stays intact
    def failing_trainer(**kwargs):
        Path(kwargs["output_path"]).write_bytes(b"partial")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        train_voice_lock_verifier(
            str(pos_dir),
            str(neg_dir),
            model_path=str(model_path),
            output_path=str(out_pkl),
            trainer_fn=failing_trainer,
        )
    assert not (tmp_path / "Hey_Libra_verifier.pkl.tmp").exists()
    assert out_pkl.read_bytes() == b"trained-verifier-bytes"


# ---------------------------------------------------------------------------
# 3. Pi 4 Audio Check (pi_node/audio_check.py)
# ---------------------------------------------------------------------------


def test_pi_audio_check_level_classification_and_tone():
    from pi_node.audio_check import analyze_pcm_levels, generate_test_tone_pcm

    # Silence -> too_quiet
    quiet = analyze_pcm_levels(np.zeros(1600, dtype=np.int16))
    assert quiet["status"] == "too_quiet"

    # Normal speech (~ -15 dBFS) -> optimal
    t = np.arange(1600, dtype=np.float32) / 16000.0
    mid = (np.sin(2.0 * np.pi * 300.0 * t) * 8000.0).astype(np.int16)
    opt = analyze_pcm_levels(mid)
    assert opt["status"] == "optimal"

    # Saturated signal -> clipping
    hot = np.full(1600, 32500, dtype=np.int16)
    clip = analyze_pcm_levels(hot)
    assert clip["status"] == "clipping"

    # 440Hz tone PCM byte length (0.5s at 16kHz * 2 bytes/sample = 16000 bytes)
    tone = generate_test_tone_pcm(freq_hz=440.0, duration_sec=0.5, sample_rate=16000)
    assert isinstance(tone, bytes)
    assert len(tone) == 16000


# ---------------------------------------------------------------------------
# 4. Pi 4 Wake-Word Service & systemd Unit (pi_node/wakeword_service.py)
# ---------------------------------------------------------------------------


def test_pi_wakeword_service_cooldown_voice_lock_and_cleanup(tmp_path, monkeypatch):
    from pi_node.wakeword_service import PiWakeWordService, WakeEvent

    ww_dir = tmp_path / "assets" / "wakewords"
    ww_dir.mkdir(parents=True)
    (ww_dir / "Hey_Libra.onnx").write_bytes(b"onnx")
    (ww_dir / "Hey_Libra_verifier.pkl").write_bytes(b"pkl")
    (tmp_path / "config.json").write_text(json.dumps({"wakeword": {"voice_lock_enabled": True}}), encoding="utf-8")

    scores = iter([0.20, 0.85, 0.90, 0.88])

    class FakeModel:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def predict(self, _frame):
            return {"Hey_Libra": next(scores, 0.0)}

    events: List[WakeEvent] = []
    svc = PiWakeWordService(
        project_root=str(tmp_path),
        cooldown_sec=2.5,
        detection_threshold=0.50,
        on_wake=events.append,
        model_cls=FakeModel,
    )
    res = svc.load_model()
    assert res.voice_lock_active is True

    chunk = (np.ones(1280, dtype=np.int16) * 1000).tobytes()
    # Frame 1: score 0.20 -> no trigger
    assert svc.process_pcm_chunk(chunk, now_ts=10.0) is None
    # Frame 2: score 0.85 -> triggers!
    e1 = svc.process_pcm_chunk(chunk, now_ts=11.0)
    assert e1 is not None and e1.voice_lock_active is True and e1.score == pytest.approx(0.85)
    # Frame 3: score 0.90 within 2.5s cooldown -> suppressed!
    assert svc.process_pcm_chunk(chunk, now_ts=12.0) is None
    # Frame 4: score 0.88 after cooldown -> triggers again!
    e2 = svc.process_pcm_chunk(chunk, now_ts=14.0)
    assert e2 is not None and len(events) == 2

    # Verify PyAudio cleanup runs in `finally` on run_forever() stop
    cleanup_flags = {"stopped": False, "closed": False, "terminated": False}

    class FakeStream:
        def read(self, _n, exception_on_overflow=False):
            svc.stop()
            return chunk

        def stop_stream(self):
            cleanup_flags["stopped"] = True

        def close(self):
            cleanup_flags["closed"] = True

    class FakePyAudio:
        def open(self, **_kw):
            return FakeStream()

        def terminate(self):
            cleanup_flags["terminated"] = True

    fake_pa_mod = types.SimpleNamespace(PyAudio=FakePyAudio, paInt16=8)
    monkeypatch.setitem(sys.modules, "pyaudio", fake_pa_mod)

    rc = svc.run_forever()
    assert rc == 0
    assert cleanup_flags == {"stopped": True, "closed": True, "terminated": True}


def test_pi_systemd_unit_file_is_valid():
    unit = Path(PROJECT_ROOT) / "pi_node" / "libra-wakeword.service"
    assert unit.is_file()
    txt = unit.read_text(encoding="utf-8")
    for required in ("[Unit]", "[Service]", "[Install]", "ExecStart=", "pi_node.wakeword_service", "Restart=on-failure", "NoNewPrivileges=true"):
        assert required in txt
