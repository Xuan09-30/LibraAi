"""
Project Libra — Speaker Voice-Lock Verifier Trainer (Phase 2, Day 8).

Records (optional) and validates 16kHz mono WAV clips of the owner's voice
saying "Hey Libra" (positive) + ambient/other-speaker clips (negative), then
trains openWakeWord's `custom_verifier_model` (`Hey_Libra_verifier.pkl`)
atomically so both the Main PC and Raspberry Pi 4 ignore speakers/friends.

Usage:
  1) Record clips interactively:
       python scripts/train_voice_verifier.py --record-positive 6 --record-negative 6
  2) Train verifier from existing WAV folders:
       python scripts/train_voice_verifier.py \\
           --positive-dir assets/wakewords/voice_lock/positive \\
           --negative-dir assets/wakewords/voice_lock/negative \\
           --output assets/wakewords/Hey_Libra_verifier.pkl
"""

from __future__ import annotations

import argparse
import os
import sys
import wave
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

DEFAULT_MODEL_PATH = os.path.join(PROJECT_ROOT, "assets", "wakewords", "Hey_Libra.onnx")
DEFAULT_OUTPUT_PATH = os.path.join(PROJECT_ROOT, "assets", "wakewords", "Hey_Libra_verifier.pkl")
DEFAULT_CLIPS_ROOT = os.path.join(PROJECT_ROOT, "assets", "wakewords", "voice_lock")
MIN_CLIPS_PER_CLASS = 3
SAMPLE_RATE = 16000


@dataclass(frozen=True)
class ClipValidationResult:
    valid_paths: List[str]
    rejected: List[Tuple[str, str]]


def validate_wav_clips(directory: str, *, min_duration_sec: float = 0.4) -> ClipValidationResult:
    """Validates all .wav files in `directory` (readable 16-bit PCM, non-empty)."""
    valid: List[str] = []
    rejected: List[Tuple[str, str]] = []
    if not directory or not os.path.isdir(directory):
        return ClipValidationResult(valid_paths=[], rejected=[(str(directory), "directory_not_found")])

    for entry in sorted(os.listdir(directory)):
        if not entry.lower().endswith(".wav"):
            continue
        full = os.path.join(directory, entry)
        if not os.path.isfile(full):
            continue
        try:
            with wave.open(full, "rb") as wf:
                n_channels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                rate = wf.getframerate()
                n_frames = wf.getnframes()
                duration = (n_frames / float(rate)) if rate > 0 else 0.0
                if sampwidth != 2:
                    rejected.append((full, f"unsupported_sample_width:{sampwidth}"))
                    continue
                if n_channels not in (1, 2):
                    rejected.append((full, f"unsupported_channels:{n_channels}"))
                    continue
                if rate <= 0 or duration < min_duration_sec:
                    rejected.append((full, f"too_short:{duration:.2f}s"))
                    continue
                valid.append(full)
        except Exception as exc:
            rejected.append((full, f"invalid_wav:{exc}"))

    return ClipValidationResult(valid_paths=valid, rejected=rejected)


def record_wav_clip(
    output_path: str,
    *,
    duration_sec: float = 2.5,
    sample_rate: int = SAMPLE_RATE,
    chunk_size: int = 1024,
    input_device_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Records a 16kHz mono 16-bit PCM WAV clip via PyAudio with guaranteed cleanup."""
    import pyaudio

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    pa = pyaudio.PyAudio()
    stream = None
    frames: List[bytes] = []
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
        total_chunks = max(1, int(round((sample_rate / float(chunk_size)) * duration_sec)))
        for _ in range(total_chunks):
            data = stream.read(chunk_size, exception_on_overflow=False)
            frames.append(data)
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

    raw_pcm = b"".join(frames)
    samples = np.frombuffer(raw_pcm, dtype=np.int16)
    rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) if len(samples) else 0.0
    peak = float(np.max(np.abs(samples))) if len(samples) else 0.0

    with wave.open(output_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(raw_pcm)

    return {
        "path": output_path,
        "duration_sec": round(len(samples) / float(sample_rate), 2),
        "rms": round(rms, 1),
        "peak": round(peak, 1),
    }


def train_voice_lock_verifier(
    positive_dir: str,
    negative_dir: str,
    *,
    model_path: str = DEFAULT_MODEL_PATH,
    output_path: str = DEFAULT_OUTPUT_PATH,
    min_clips: int = MIN_CLIPS_PER_CLASS,
    trainer_fn: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """
    Validates reference WAV clips and trains openWakeWord's `custom_verifier_model`
    atomically (writes to `.tmp` then replaces `output_path` so crashes never corrupt
    an existing verifier).
    """
    if not os.path.isfile(model_path):
        raise FileNotFoundError(f"Base wake-word model not found: {model_path}")

    pos_res = validate_wav_clips(positive_dir)
    neg_res = validate_wav_clips(negative_dir)

    if len(pos_res.valid_paths) < min_clips:
        raise ValueError(
            f"Need at least {min_clips} valid positive WAV clips in '{positive_dir}' "
            f"(found {len(pos_res.valid_paths)}; rejected {len(pos_res.rejected)})."
        )
    if len(neg_res.valid_paths) < min_clips:
        raise ValueError(
            f"Need at least {min_clips} valid negative WAV clips in '{negative_dir}' "
            f"(found {len(neg_res.valid_paths)}; rejected {len(neg_res.rejected)})."
        )

    if trainer_fn is None:
        from openwakeword.custom_verifier_model import train_custom_verifier as _train_cv
        trainer_fn = _train_cv

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    tmp_out = f"{output_path}.tmp"
    try:
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
        trainer_fn(
            positive_reference_clips=pos_res.valid_paths,
            negative_reference_clips=neg_res.valid_paths,
            output_path=tmp_out,
            model_name=model_path,
        )
        if not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) == 0:
            raise RuntimeError("Verifier trainer completed without writing a non-empty model file.")
        os.replace(tmp_out, output_path)
    finally:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass

    return {
        "status": "trained",
        "output_path": os.path.abspath(output_path),
        "model_path": os.path.abspath(model_path),
        "positive_clips": len(pos_res.valid_paths),
        "negative_clips": len(neg_res.valid_paths),
        "rejected_positive": len(pos_res.rejected),
        "rejected_negative": len(neg_res.rejected),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Train openWakeWord speaker voice-lock verifier for Hey_Libra.onnx")
    parser.add_argument("--positive-dir", default=os.path.join(DEFAULT_CLIPS_ROOT, "positive"))
    parser.add_argument("--negative-dir", default=os.path.join(DEFAULT_CLIPS_ROOT, "negative"))
    parser.add_argument("--model", default=DEFAULT_MODEL_PATH)
    parser.add_argument("--output", default=DEFAULT_OUTPUT_PATH)
    parser.add_argument("--record-positive", type=int, default=0, help="Interactively record N positive 'Hey Libra' clips")
    parser.add_argument("--record-negative", type=int, default=0, help="Interactively record N negative/ambient speech clips")
    parser.add_argument("--duration", type=float, default=2.5, help="Recording duration per clip in seconds")
    parser.add_argument("--device-index", type=int, default=None, help="Optional PyAudio input device index")
    parser.add_argument("--skip-train", action="store_true", help="Only record clips without training yet")
    args = parser.parse_args(argv)

    if args.record_positive > 0:
        os.makedirs(args.positive_dir, exist_ok=True)
        for i in range(1, args.record_positive + 1):
            input(f"[Positive {i}/{args.record_positive}] Press Enter and say 'Hey Libra'...")
            out_wav = os.path.join(args.positive_dir, f"pos_{i:02d}.wav")
            info = record_wav_clip(out_wav, duration_sec=args.duration, input_device_index=args.device_index)
            print(f"  Saved {out_wav} ({info['duration_sec']}s, rms={info['rms']}, peak={info['peak']})")

    if args.record_negative > 0:
        os.makedirs(args.negative_dir, exist_ok=True)
        for i in range(1, args.record_negative + 1):
            input(f"[Negative {i}/{args.record_negative}] Press Enter for ambient/other speech ({args.duration}s)...")
            out_wav = os.path.join(args.negative_dir, f"neg_{i:02d}.wav")
            info = record_wav_clip(out_wav, duration_sec=args.duration, input_device_index=args.device_index)
            print(f"  Saved {out_wav} ({info['duration_sec']}s, rms={info['rms']}, peak={info['peak']})")

    if args.skip_train:
        return 0

    res = train_voice_lock_verifier(
        positive_dir=args.positive_dir,
        negative_dir=args.negative_dir,
        model_path=args.model,
        output_path=args.output,
    )
    print(f"[VoiceLock] Trained verifier -> {res['output_path']} "
          f"(pos={res['positive_clips']}, neg={res['negative_clips']})")
    print("[VoiceLock] Copy Hey_Libra_verifier.pkl to your Pi 4 assets/wakewords/ directory to enable Voice Lock on both nodes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
