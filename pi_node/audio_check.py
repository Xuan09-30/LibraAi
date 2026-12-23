"""
Project Libra — Raspberry Pi 4 Audio Level & Mic/Speaker Check (Phase 2, Day 8).

Verifies microphone capture levels (RMS / Peak dBFS, flagging too-quiet or clipping)
and plays a clean 440Hz speaker test tone with guaranteed PyAudio cleanup.

Usage on Pi 4:
  python -m pi_node.audio_check --list-devices
  python -m pi_node.audio_check --mic-seconds 3.0 --play-tone
"""

from __future__ import annotations

import argparse
import math
import sys
from typing import Any, Dict, List, Optional

import numpy as np

SAMPLE_RATE = 16000


def analyze_pcm_levels(samples: np.ndarray) -> Dict[str, Any]:
    """
    Computes RMS, Peak, and dBFS metrics from int16 PCM samples and classifies
    mic gain health as `too_quiet`, `optimal`, or `clipping`.
    """
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return {
            "rms": 0.0,
            "peak": 0.0,
            "rms_dbfs": -120.0,
            "peak_dbfs": -120.0,
            "status": "too_quiet",
            "advice": "No audio samples captured. Check ALSA mic device selection and mute state.",
        }

    rms = float(np.sqrt(np.mean(arr ** 2)))
    peak = float(np.max(np.abs(arr)))
    rms_dbfs = 20.0 * math.log10(max(rms, 1e-6) / 32768.0)
    peak_dbfs = 20.0 * math.log10(max(peak, 1e-6) / 32768.0)

    if peak_dbfs >= -1.0 or peak >= 31000.0:
        status = "clipping"
        advice = "Mic gain is clipping. Lower capture gain in alsamixer."
    elif rms_dbfs < -45.0:
        status = "too_quiet"
        advice = "Mic signal is very quiet. Raise capture gain in alsamixer or move closer."
    else:
        status = "optimal"
        advice = "Mic level is in the optimal range for openWakeWord."

    return {
        "rms": round(rms, 2),
        "peak": round(peak, 2),
        "rms_dbfs": round(rms_dbfs, 2),
        "peak_dbfs": round(peak_dbfs, 2),
        "status": status,
        "advice": advice,
    }


def generate_test_tone_pcm(
    freq_hz: float = 440.0,
    duration_sec: float = 0.6,
    sample_rate: int = SAMPLE_RATE,
    amplitude: float = 0.25,
) -> bytes:
    """Generates a clean 16-bit mono PCM sine wave with short fade-in/out to avoid speaker clicks."""
    n_samples = max(1, int(round(sample_rate * duration_sec)))
    t = np.arange(n_samples, dtype=np.float32) / float(sample_rate)
    wave_f = np.sin(2.0 * np.pi * float(freq_hz) * t) * float(amplitude)

    fade = min(n_samples // 10, int(sample_rate * 0.02))
    if fade > 0:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        wave_f[:fade] *= ramp
        wave_f[-fade:] *= ramp[::-1]

    pcm = np.clip(wave_f * 32767.0, -32768, 32767).astype(np.int16)
    return pcm.tobytes()


def list_audio_devices() -> List[Dict[str, Any]]:
    """Lists available PyAudio input/output devices cleanly."""
    import pyaudio

    pa = pyaudio.PyAudio()
    devices: List[Dict[str, Any]] = []
    try:
        for idx in range(pa.get_device_count()):
            info = pa.get_device_info_by_index(idx)
            devices.append({
                "index": idx,
                "name": str(info.get("name", "")),
                "max_input_channels": int(info.get("maxInputChannels", 0)),
                "max_output_channels": int(info.get("maxOutputChannels", 0)),
                "default_sample_rate": int(info.get("defaultSampleRate", SAMPLE_RATE)),
            })
    finally:
        try:
            pa.terminate()
        except Exception:
            pass
    return devices


def measure_mic_levels(
    duration_sec: float = 3.0,
    *,
    sample_rate: int = SAMPLE_RATE,
    chunk_size: int = 1280,
    input_device_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Captures live audio for `duration_sec` and returns RMS/Peak dBFS diagnostics."""
    import pyaudio

    pa = pyaudio.PyAudio()
    stream = None
    chunks: List[bytes] = []
    try:
        kwargs: Dict[str, Any] = {
            "format": pyaudio.paInt16,
            "channels": 1,
            "rate": sample_rate,
            "input": True,
            "frames_per_buffer": chunk_size,
        }
        if input_device_index is not None:
            kwargs["input_device_index"] = int(input_device_index)
        stream = pa.open(**kwargs)
        n_chunks = max(1, int(round((sample_rate / float(chunk_size)) * duration_sec)))
        for _ in range(n_chunks):
            chunks.append(stream.read(chunk_size, exception_on_overflow=False))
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

    samples = np.frombuffer(b"".join(chunks), dtype=np.int16)
    return analyze_pcm_levels(samples)


def play_speaker_test_tone(
    *,
    freq_hz: float = 440.0,
    duration_sec: float = 0.6,
    sample_rate: int = SAMPLE_RATE,
    output_device_index: Optional[int] = None,
) -> bool:
    """Plays a short 440Hz test tone to verify speaker output on Pi 4."""
    import pyaudio

    pcm = generate_test_tone_pcm(freq_hz=freq_hz, duration_sec=duration_sec, sample_rate=sample_rate)
    pa = pyaudio.PyAudio()
    stream = None
    try:
        kwargs: Dict[str, Any] = {
            "format": pyaudio.paInt16,
            "channels": 1,
            "rate": sample_rate,
            "output": True,
        }
        if output_device_index is not None:
            kwargs["output_device_index"] = int(output_device_index)
        stream = pa.open(**kwargs)
        stream.write(pcm)
        return True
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


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Pi 4 microphone and speaker audio levels")
    parser.add_argument("--list-devices", action="store_true", help="List PyAudio/ALSA input and output devices")
    parser.add_argument("--mic-seconds", type=float, default=3.0, help="Seconds of mic audio to sample")
    parser.add_argument("--input-device", type=int, default=None, help="Input device index")
    parser.add_argument("--output-device", type=int, default=None, help="Output device index")
    parser.add_argument("--play-tone", action="store_true", help="Play a 440Hz speaker verification tone")
    args = parser.parse_args(argv)

    if args.list_devices:
        for dev in list_audio_devices():
            print(f"[{dev['index']:2d}] {dev['name']} (in={dev['max_input_channels']}, out={dev['max_output_channels']}, sr={dev['default_sample_rate']})")
        return 0

    if args.play_tone:
        print("[AudioCheck] Playing 440Hz speaker test tone...")
        play_speaker_test_tone(output_device_index=args.output_device)
        print("[AudioCheck] Speaker tone complete.")

    if args.mic_seconds > 0:
        print(f"[AudioCheck] Sampling microphone for {args.mic_seconds:.1f}s — speak 'Hey Libra' at normal distance...")
        res = measure_mic_levels(duration_sec=args.mic_seconds, input_device_index=args.input_device)
        print(
            f"[AudioCheck] Status={res['status'].upper()} | "
            f"RMS={res['rms_dbfs']} dBFS | Peak={res['peak_dbfs']} dBFS | {res['advice']}"
        )
        return 0 if res["status"] == "optimal" else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
