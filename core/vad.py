import collections
import json
import os
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

try:
    import torch
    TORCH_AVAILABLE = True
except ImportError:
    torch = None
    TORCH_AVAILABLE = False

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

DEFAULT_VAD_CONFIG: Dict[str, Any] = {
    "silence_cutoff_sec": 1.0,
    "speech_threshold": 0.50,
    "min_speech_frames": 3,
    "barge_in_enabled": True,
    "barge_in_speech_threshold": 0.65,
    "barge_in_consecutive_frames": 5,
    "barge_in_min_rms": 0.03,
    "barge_in_grace_sec": 0.45,
    "barge_in_false_trigger_limit": 3,
    "barge_in_false_trigger_window_sec": 30.0,
}

MIN_SILENCE_CUTOFF_SEC = 0.3
MAX_SILENCE_CUTOFF_SEC = 3.0


def load_vad_config(project_root: str = PROJECT_ROOT) -> Dict[str, Any]:
    """Loads VAD and barge-in settings from config.json with optional config.local.json overrides."""
    merged = dict(DEFAULT_VAD_CONFIG)
    for fname in ("config.json", "config.local.json"):
        path = os.path.join(project_root, fname)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            vad_cfg = data.get("vad")
            if isinstance(vad_cfg, dict):
                merged.update(vad_cfg)
        except Exception:
            pass
    return merged


def _load_cpu_silero_model() -> Any:
    """
    Loads Silero VAD strictly on CPU (ONNX preferred).
    Tries the offline pip-installed `silero_vad` package first so it works without internet,
    falling back to `torch.hub` only if needed. Never allocates GPU VRAM.
    """
    try:
        from silero_vad import load_silero_vad
        return load_silero_vad(onnx=True)
    except Exception:
        pass

    if TORCH_AVAILABLE and torch is not None:
        model, _ = torch.hub.load(
            repo_or_dir="snakers4/silero-vad",
            model="silero_vad",
            onnx=True,
            trust_repo=True,
        )
        return model

    raise ImportError("Install `silero-vad` (and `onnxruntime` or `torch`) to use SileroVADDetector.")


def _pcm_to_float32(pcm_16k_int16: bytes | np.ndarray) -> np.ndarray:
    if isinstance(pcm_16k_int16, np.ndarray):
        arr = pcm_16k_int16.flatten()
        if arr.dtype == np.int16:
            return arr.astype(np.float32) / 32768.0
        return arr.astype(np.float32)
    return np.frombuffer(pcm_16k_int16, dtype=np.int16).astype(np.float32) / 32768.0


class SileroVADDetector:
    """
    CPU-only Silero VAD end-of-speech detector with:
      - Tunable silence cutoff (default 1.0s, range 0.3s - 3.0s)
      - Click/pop noise rejection via min_speech_frames hysteresis
      - Proper LSTM hidden state reset between utterances
      - Live `last_prob` exposure for WakeWordBooster & telemetry
      - Pre-roll / barge-in audio seeding
    """

    def __init__(
        self,
        sample_rate: int = 16000,
        silence_cutoff_sec: Optional[float] = None,
        speech_threshold: Optional[float] = None,
        min_speech_frames: Optional[int] = None,
        model: Optional[Any] = None,
        config_override: Optional[Dict[str, Any]] = None,
    ):
        cfg = load_vad_config()
        if isinstance(config_override, dict):
            cfg.update(config_override)

        self.sample_rate = int(sample_rate)
        self.device = "cpu"  # Strictly CPU-only (zero GPU VRAM)
        # 512 samples at 16kHz = 32ms per frame
        self.frame_samples = 512
        self.frame_duration_sec = self.frame_samples / float(self.sample_rate)

        eff_silence = cfg["silence_cutoff_sec"] if silence_cutoff_sec is None else silence_cutoff_sec
        eff_thresh = cfg["speech_threshold"] if speech_threshold is None else speech_threshold
        eff_min_frames = cfg["min_speech_frames"] if min_speech_frames is None else min_speech_frames

        self.silence_cutoff_sec = self._clamp_silence(eff_silence)
        self.speech_threshold = self._clamp_threshold(eff_thresh)
        self.min_speech_frames = max(1, int(eff_min_frames))
        self.max_silence_frames = max(1, int(round(self.silence_cutoff_sec / self.frame_duration_sec)))

        self.model = model if model is not None else _load_cpu_silero_model()
        self.last_prob: float = 0.0
        self._lock = threading.RLock()
        self.reset()

    @staticmethod
    def _clamp_silence(sec: float) -> float:
        return round(max(MIN_SILENCE_CUTOFF_SEC, min(MAX_SILENCE_CUTOFF_SEC, float(sec))), 3)

    @staticmethod
    def _clamp_threshold(prob: float) -> float:
        return round(max(0.20, min(0.90, float(prob))), 3)

    def set_silence_cutoff(self, silence_cutoff_sec: float) -> float:
        """Updates the silence cutoff duration (clamped to 0.3s - 3.0s) at runtime."""
        with self._lock:
            self.silence_cutoff_sec = self._clamp_silence(silence_cutoff_sec)
            self.max_silence_frames = max(1, int(round(self.silence_cutoff_sec / self.frame_duration_sec)))
            return self.silence_cutoff_sec

    def set_speech_threshold(self, speech_threshold: float) -> float:
        """Updates the Silero speech probability threshold (clamped to 0.20 - 0.90) at runtime."""
        with self._lock:
            self.speech_threshold = self._clamp_threshold(speech_threshold)
            return self.speech_threshold

    def _reset_model_states(self):
        if self.model is None:
            return
        for method_name in ("reset_states", "reset"):
            fn = getattr(self.model, method_name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                break

    def reset(self):
        with self._lock:
            self.consecutive_silence = 0
            self.consecutive_speech_frames = 0
            self.has_spoken = False
            self.last_prob = 0.0
            self.audio_buffer: List[np.ndarray] = []
            self._pending_speech_chunks: List[np.ndarray] = []
            self._reset_model_states()

    def seed_audio(self, audio_float32: np.ndarray, mark_spoken: bool = False):
        """
        Pre-populates the utterance buffer with pre-roll or barge-in speech frames.
        When `mark_spoken=True`, enters active speech state immediately so the user
        can finish speaking after interrupting TTS.
        """
        if audio_float32 is None or len(audio_float32) == 0:
            return
        with self._lock:
            self.audio_buffer.append(np.asarray(audio_float32, dtype=np.float32).flatten())
            if mark_spoken:
                self.has_spoken = True
                self.consecutive_silence = 0
                self.consecutive_speech_frames = self.min_speech_frames

    def score_chunk(self, chunk_float32: np.ndarray) -> float:
        """Runs a single CPU Silero VAD forward pass and returns speech probability in [0, 1]."""
        if TORCH_AVAILABLE and torch is not None:
            inp: Any = torch.from_numpy(np.asarray(chunk_float32, dtype=np.float32))
        else:
            inp = np.asarray(chunk_float32, dtype=np.float32)

        raw = self.model(inp, self.sample_rate)
        if hasattr(raw, "item"):
            prob = float(raw.item())
        else:
            prob = float(raw)
        self.last_prob = prob
        return prob

    def process_chunk(self, pcm_16k_int16: bytes | np.ndarray) -> Tuple[bool, Optional[np.ndarray]]:
        """
        Accepts 512 samples (32 ms at 16 kHz) of 16-bit mono PCM (or float32 ndarray).
        Returns: (is_utterance_complete, full_audio_float32_or_None)
        """
        chunk = _pcm_to_float32(pcm_16k_int16)
        if chunk.size == 0:
            return False, None

        with self._lock:
            speech_prob = self.score_chunk(chunk)
            is_speech = speech_prob >= self.speech_threshold

            if is_speech:
                self.consecutive_silence = 0
                self.consecutive_speech_frames += 1
                if not self.has_spoken:
                    self._pending_speech_chunks.append(chunk)
                    if self.consecutive_speech_frames >= self.min_speech_frames:
                        self.has_spoken = True
                        self.audio_buffer.extend(self._pending_speech_chunks)
                        self._pending_speech_chunks.clear()
                else:
                    self.audio_buffer.append(chunk)
                return False, None

            # Non-speech frame
            if not self.has_spoken:
                # Reject transient single/double-frame clicks or pops cleanly
                self.consecutive_speech_frames = 0
                self._pending_speech_chunks.clear()
                return False, None

            self.consecutive_silence += 1
            self.audio_buffer.append(chunk)

            if self.consecutive_silence >= self.max_silence_frames:
                full_audio = np.concatenate(self.audio_buffer, axis=0)
                self.reset()
                return True, full_audio

            return False, None


class BargeInController:
    """
    Natural-speech barge-in detector with NLMS echo cancellation and session safeguard.

    Guarantees:
      - Runs strictly on CPU (uses CPU Silero VAD + optional in-memory NLMS AEC).
      - Skips AEC processing AND disables free-speech barge-in completely in Gaming Mode.
      - Respects `vad.barge_in_enabled` config switch.
      - Session safeguard: if barge-in triggers `false_trigger_limit` times (default 3)
        within `false_trigger_window_sec` (default 30s) without a real transcribed
        utterance following, auto-disables free-speech barge-in for the rest of the
        session and returns a clear explanation for the user.
    """

    def __init__(
        self,
        vad_model: Optional[Any] = None,
        aec: Optional[Any] = None,
        config_override: Optional[Dict[str, Any]] = None,
        clock: Callable[[], float] = time.time,
    ):
        cfg = load_vad_config()
        if isinstance(config_override, dict):
            cfg.update(config_override)

        self.config = cfg
        self.enabled: bool = bool(cfg.get("barge_in_enabled", True))
        self.speech_threshold: float = float(cfg.get("barge_in_speech_threshold", 0.65))
        self.consecutive_frames_required: int = max(1, int(cfg.get("barge_in_consecutive_frames", 5)))
        self.min_rms: float = float(cfg.get("barge_in_min_rms", 0.03))
        self.grace_sec: float = float(cfg.get("barge_in_grace_sec", 0.45))
        self.false_trigger_limit: int = max(1, int(cfg.get("barge_in_false_trigger_limit", 3)))
        self.false_trigger_window_sec: float = float(cfg.get("barge_in_false_trigger_window_sec", 30.0))

        self.aec = aec
        self._clock = clock
        self._vad = SileroVADDetector(
            sample_rate=16000,
            silence_cutoff_sec=1.0,
            speech_threshold=self.speech_threshold,
            min_speech_frames=1,
            model=vad_model if vad_model is not None else _load_cpu_silero_model(),
        )
        self.device = "cpu"
        self.auto_disabled_for_session: bool = False
        self.auto_disable_reason: str = ""
        self._consecutive_hits: int = 0
        self._preroll: collections.deque = collections.deque(maxlen=12)
        self._false_trigger_timestamps: collections.deque = collections.deque()
        self._lock = threading.RLock()

    def is_active(self, in_game: bool = False) -> bool:
        """Returns True only when free-speech barge-in is enabled, not auto-disabled, and not in Gaming Mode."""
        if in_game or not self.enabled or self.auto_disabled_for_session:
            return False
        try:
            from core.vram_governor import get_vram_governor
            if get_vram_governor().is_gaming_lite_mode():
                return False
        except Exception:
            pass
        return True

    def reset_utterance(self):
        """Resets per-playback detection counters and VAD LSTM state."""
        with self._lock:
            self._consecutive_hits = 0
            self._preroll.clear()
            self._vad.reset()

    def feed_tts_reference(self, speaker_pcm_bytes: bytes, source_rate: int = 24000, in_game: bool = False):
        """
        Feeds active TTS playback PCM into the NLMS echo canceller reference buffer.
        Skipped entirely in Gaming Mode or when barge-in is disabled (zero overhead).
        """
        if not self.is_active(in_game=in_game) or self.aec is None or not speaker_pcm_bytes:
            return
        try:
            self.aec.feed_reference_audio(speaker_pcm_bytes, source_rate=source_rate)
        except Exception:
            pass

    def process_chunk(
        self,
        mic_pcm_bytes: bytes,
        elapsed_playback_sec: float = 1.0,
        in_game: bool = False,
    ) -> Tuple[bool, Optional[np.ndarray]]:
        """
        Evaluates a 512-sample 16 kHz mic frame during active TTS playback.
        Returns (triggered, captured_preroll_float32_or_None).
        Skips AEC and VAD completely in Gaming Mode or during grace period.
        """
        if not self.is_active(in_game=in_game):
            return False, None
        if elapsed_playback_sec < self.grace_sec:
            return False, None
        if not mic_pcm_bytes:
            return False, None

        cleaned_bytes = mic_pcm_bytes
        if self.aec is not None:
            try:
                cleaned_bytes = self.aec.cancel_echo_nlms(mic_pcm_bytes)
            except Exception:
                cleaned_bytes = mic_pcm_bytes

        chunk_f32 = _pcm_to_float32(cleaned_bytes)
        if chunk_f32.size == 0:
            return False, None

        rms = float(np.sqrt(np.mean(chunk_f32 ** 2)))
        with self._lock:
            self._preroll.append(chunk_f32)
            if rms < self.min_rms:
                self._consecutive_hits = 0
                return False, None

            prob = self._vad.score_chunk(chunk_f32)
            if prob >= self.speech_threshold:
                self._consecutive_hits += 1
            else:
                self._consecutive_hits = 0

            if self._consecutive_hits >= self.consecutive_frames_required:
                captured = np.concatenate(list(self._preroll), axis=0)
                self._consecutive_hits = 0
                self._preroll.clear()
                self._vad.reset()
                return True, captured

        return False, None

    def record_barge_in_outcome(self, transcribed_text: Optional[str]) -> Optional[str]:
        """
        Records whether a speech barge-in was followed by a real transcribed utterance.
        If `false_trigger_limit` (default 3) false triggers occur within
        `false_trigger_window_sec` (default 30s), auto-disables free-speech barge-in
        for the remainder of the session and returns an explanatory message for the user.
        """
        clean_text = (transcribed_text or "").strip()
        # Require at least 2 alphanumeric chars to count as a real utterance
        has_real_utterance = len([ch for ch in clean_text if ch.isalnum()]) >= 2
        if has_real_utterance:
            return None

        now = float(self._clock())
        with self._lock:
            cutoff = now - self.false_trigger_window_sec
            while self._false_trigger_timestamps and self._false_trigger_timestamps[0] < cutoff:
                self._false_trigger_timestamps.popleft()

            self._false_trigger_timestamps.append(now)

            if len(self._false_trigger_timestamps) >= self.false_trigger_limit and not self.auto_disabled_for_session:
                self.auto_disabled_for_session = True
                self.auto_disable_reason = (
                    f"I've turned off free-speech barge-in for the rest of this session after "
                    f"{self.false_trigger_limit} false interruptions in {int(self.false_trigger_window_sec)} seconds "
                    f"with no speech detected (likely speaker echo or background noise). "
                    f"You can still say 'Hey Libra' or 'Stop' to interrupt me."
                )
                return self.auto_disable_reason
        return None