"""
Project Libra — Pre-rendered Wake-Word Acknowledgment Clip Helper.

Generates and plays a crisp ~0.38s wake-word acknowledgment WAV (`assets/sounds/wake_ack.wav`):
  1. Uses Kokoro or Piper TTS to synthesize "Yes?" when available.
  2. Falls back to a clean, soft dual-tone chime WAV when no TTS model is present.
"""

from __future__ import annotations

import io
import logging
import os
import shutil
import subprocess
import wave
from typing import Any, Callable, Optional, Tuple

import numpy as np

logger = logging.getLogger("libra.wake_ack")

DEFAULT_WAKE_ACK_REL_PATH = "assets/sounds/wake_ack.wav"


def synthesize_chime_wav_bytes(*, sample_rate: int = 24000, duration_sec: float = 0.36) -> bytes:
    """Synthesizes a soft, crisp dual-tone chime as 16-bit mono WAV bytes (zero external deps)."""
    n_samples = max(1, int(round(sample_rate * duration_sec)))
    t = np.linspace(0.0, duration_sec, n_samples, endpoint=False, dtype=np.float32)

    # Gentle two-note rising chime (C6 -> E6) with smooth attack/decay envelope
    half = n_samples // 2
    sig = np.zeros(n_samples, dtype=np.float32)

    t1 = t[:half]
    env1 = np.minimum(1.0, t1 / 0.015) * np.exp(-t1 * 12.0)
    sig[:half] = 0.32 * env1 * np.sin(2.0 * np.pi * 1046.5 * t1)

    t2 = t[half:] - t[half]
    env2 = np.minimum(1.0, t2 / 0.015) * np.exp(-t2 * 10.0)
    sig[half:] = 0.34 * env2 * np.sin(2.0 * np.pi * 1318.5 * t2)

    pcm = np.clip(sig * 32767.0, -32768, 32767).astype(np.int16).tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm)
    return buf.getvalue()


def _try_piper_wav(text: str, *, piper_model: str = "en_US-amy-medium", timeout_sec: float = 10.0) -> bytes:
    piper_bin = shutil.which("piper")
    if not (piper_bin and piper_model and text.strip()):
        return b""
    try:
        proc = subprocess.run(
            [piper_bin, "--model", str(piper_model), "--output_file", "-"],
            input=text.strip().encode("utf-8"),
            capture_output=True,
            timeout=timeout_sec,
            check=True,
        )
        return proc.stdout or b""
    except Exception as exc:
        logger.debug(f"[WakeAck] Piper generation unavailable, using fallback: {exc}")
        return b""


def _trim_pcm_silence(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 24000,
    threshold: int = 300,
    pad_sec: float = 0.025,
) -> bytes:
    """Trims leading/trailing near-silence from 16-bit mono PCM so wake ack plays with zero lag."""
    if not pcm_bytes:
        return b""
    samples = np.frombuffer(pcm_bytes, dtype=np.int16)
    if samples.size == 0:
        return b""
    active = np.where(np.abs(samples) > int(threshold))[0]
    if active.size == 0:
        return pcm_bytes
    pad = max(0, int(round(sample_rate * pad_sec)))
    start = max(0, int(active[0]) - pad)
    end = min(int(samples.size), int(active[-1]) + 1 + pad)
    return samples[start:end].tobytes()


def _pcm_to_wav_bytes(pcm_bytes: bytes, *, sample_rate: int = 24000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(int(channels))
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _try_kokoro_wav(text: str, tts_engine: Any) -> bytes:
    if tts_engine is None or not str(text or "").strip():
        return b""
    try:
        synth_fn = getattr(tts_engine, "synthesize_wav_bytes", None)
        if callable(synth_fn):
            raw = synth_fn(text)
            if raw:
                return bytes(raw)
        stream_fn = getattr(tts_engine, "synthesize_stream", None)
        if callable(stream_fn):
            chunks = [bytes(c) for c in stream_fn(text) if c]
            pcm = b"".join(chunks)
            if pcm:
                rate = int(getattr(tts_engine, "sample_rate", 24000) or 24000)
                trimmed = _trim_pcm_silence(pcm, sample_rate=rate)
                return _pcm_to_wav_bytes(trimmed, sample_rate=rate, channels=1)
    except Exception as exc:
        logger.debug(f"[WakeAck] Kokoro generation unavailable, using fallback: {exc}")
    return b""


def ensure_wake_ack_wav(
    output_path: str,
    *,
    text: str = "Yes?",
    piper_model: str = "en_US-amy-medium",
    tts_engine: Any = None,
    allow_piper: bool = True,
    overwrite: bool = False,
) -> str:
    """
    Ensures `output_path` exists as a valid 16-bit mono WAV clip.
    Tries Kokoro -> Piper -> clean soft chime fallback.
    """
    out = os.path.abspath(output_path)
    if not overwrite and os.path.isfile(out) and os.path.getsize(out) > 44:
        return out

    os.makedirs(os.path.dirname(out), exist_ok=True)

    wav_bytes = _try_kokoro_wav(text, tts_engine)
    if not wav_bytes and allow_piper:
        wav_bytes = _try_piper_wav(text, piper_model=piper_model)
    if not wav_bytes:
        wav_bytes = synthesize_chime_wav_bytes()

    tmp_path = out + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(wav_bytes)
    os.replace(tmp_path, out)
    return out


def load_wav_pcm_and_rate(wav_path: str) -> Tuple[bytes, int, int]:
    """Reads raw PCM frames, sample rate, and channel count from a WAV file."""
    with wave.open(wav_path, "rb") as wf:
        pcm = wf.readframes(wf.getnframes())
        return pcm, int(wf.getframerate()), int(wf.getnchannels())


def resolve_wake_ack_path(project_root: str, configured_path: str = DEFAULT_WAKE_ACK_REL_PATH) -> str:
    rel = str(configured_path or DEFAULT_WAKE_ACK_REL_PATH).strip() or DEFAULT_WAKE_ACK_REL_PATH
    if os.path.isabs(rel):
        return rel
    return os.path.abspath(os.path.join(project_root, rel))


def play_wav_blocking_pyaudio(wav_path: str, *, pyaudio_mod: Any) -> float:
    """Plays `wav_path` synchronously via PyAudio so callers can pause/drain mic capture."""
    if not wav_path or not os.path.isfile(wav_path) or pyaudio_mod is None:
        return 0.0
    pcm, rate, channels = load_wav_pcm_and_rate(wav_path)
    if not pcm or rate <= 0:
        return 0.0
    duration = len(pcm) / float(max(1, rate * channels * 2))
    pa = pyaudio_mod.PyAudio()
    stream = None
    try:
        stream = pa.open(
            format=pyaudio_mod.paInt16,
            channels=channels,
            rate=rate,
            output=True,
        )
        stream.write(pcm)
    finally:
        if stream is not None:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        try:
            pa.terminate()
        except Exception:
            pass
    return duration
