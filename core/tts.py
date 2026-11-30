import io
import os
import threading
import wave
from typing import Any, Generator, Optional

import numpy as np

try:
    import pyaudio
    PYAUDIO_AVAILABLE = True
except ImportError:
    pyaudio = None
    PYAUDIO_AVAILABLE = False

try:
    from piper.voice import PiperVoice
    PIPER_AVAILABLE = True
except ImportError:
    PiperVoice = None
    PIPER_AVAILABLE = False

from core.text_cleaner import normalize_for_tts


def _resample_int16_pcm(pcm_bytes: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linearly resamples 16-bit mono PCM bytes from src_rate to dst_rate."""
    if not pcm_bytes or src_rate == dst_rate or src_rate <= 0 or dst_rate <= 0:
        return pcm_bytes
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    if samples.size <= 1:
        return pcm_bytes
    target_len = max(1, int(round(samples.size * float(dst_rate) / float(src_rate))))
    x_old = np.linspace(0.0, 1.0, samples.size, dtype=np.float32)
    x_new = np.linspace(0.0, 1.0, target_len, dtype=np.float32)
    resampled = np.interp(x_new, x_old, samples)
    return np.clip(resampled, -32768.0, 32767.0).astype(np.int16).tobytes()


class TextToSpeech:
    """
    CPU-only Piper ONNX Text-to-Speech engine (0 GPU VRAM).
    Used as the lightweight Gaming Mode voice synthesizer (and standalone fallback).
    """

    def __init__(
        self,
        model_rel_path: str = "assets/voices/en_US-amy-medium.onnx",
        lazy_load: bool = False,
        init_audio_output: bool = True,
    ):
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        self.model_path = os.path.join(base_dir, model_rel_path)
        self.device = "cpu"
        self.sample_rate = 22050
        self.voice = None
        self.audio = None
        self._lock = threading.RLock()

        if not lazy_load:
            self.load_voice()

        if init_audio_output and PYAUDIO_AVAILABLE and pyaudio is not None:
            try:
                self.audio = pyaudio.PyAudio()
            except Exception:
                self.audio = None

    @classmethod
    def is_available(cls, model_rel_path: str = "assets/voices/en_US-amy-medium.onnx") -> bool:
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        return bool(PIPER_AVAILABLE and os.path.exists(os.path.join(base_dir, model_rel_path)))

    def load_voice(self) -> bool:
        """Loads Piper ONNX voice strictly on CPU (use_cuda=False)."""
        with self._lock:
            if self.voice is not None:
                return True
            if not PIPER_AVAILABLE or PiperVoice is None:
                print("[Piper TTS Warning]: piper-tts package is not installed.")
                return False
            if not os.path.exists(self.model_path):
                print(f"[Piper TTS Warning]: voice model not found at {self.model_path}")
                return False
            try:
                print(f"[Piper TTS] Loading CPU voice model ({os.path.basename(self.model_path)})...")
                try:
                    self.voice = PiperVoice.load(self.model_path, use_cuda=False)
                except TypeError:
                    self.voice = PiperVoice.load(self.model_path)
                cfg = getattr(self.voice, "config", None)
                if cfg is not None and getattr(cfg, "sample_rate", None):
                    self.sample_rate = int(cfg.sample_rate)
                print(f"[Piper TTS] CPU voice ready (sample_rate={self.sample_rate}Hz, 0 VRAM).")
                return True
            except Exception as e:
                print(f"[Piper TTS Load Error]: {e}")
                self.voice = None
                return False

    def _synthesize_wav_bytes(self, text: str) -> tuple[bytes, int]:
        """Synthesizes text to raw 16-bit mono PCM bytes + native sample rate."""
        if not self.voice and not self.load_voice():
            return b"", self.sample_rate

        # Piper v1.3+ exposes synthesize_wav or synthesize() yielding AudioChunk objects;
        # Piper v1.2 uses voice.synthesize(text, wav_file). Support both seamlessly.
        wav_io = io.BytesIO()
        try:
            if hasattr(self.voice, "synthesize_wav"):
                with wave.open(wav_io, "wb") as wav_file:
                    self.voice.synthesize_wav(text, wav_file)
            else:
                with wave.open(wav_io, "wb") as wav_file:
                    self.voice.synthesize(text, wav_file)
            wav_io.seek(0)
            with wave.open(wav_io, "rb") as wf:
                sr = wf.getframerate()
                pcm = wf.readframes(wf.getnframes())
                if pcm:
                    self.sample_rate = sr
                    return pcm, sr
        except TypeError:
            # Newer piper-tts: synthesize(text) returns an iterable of AudioChunk
            chunks = []
            sr = self.sample_rate
            for chunk in self.voice.synthesize(text):
                if hasattr(chunk, "audio_int16_bytes"):
                    chunks.append(chunk.audio_int16_bytes)
                    sr = int(getattr(chunk, "sample_rate", sr))
                elif isinstance(chunk, (bytes, bytearray)):
                    chunks.append(bytes(chunk))
            if chunks:
                self.sample_rate = sr
                return b"".join(chunks), sr
        except Exception as e:
            print(f"[Piper TTS Synthesis Error]: {e}")
        return b"", self.sample_rate

    def synthesize_stream(
        self,
        text: str,
        target_sample_rate: int = 24000,
        urgency: str = "normal",
        current_hour: Optional[int] = None,
    ) -> Generator[bytes, None, None]:
        """Yields 16-bit mono PCM bytes (resampled to target_sample_rate) on CPU."""
        clean_text = normalize_for_tts(text)
        if not clean_text or not clean_text.strip():
            return
        with self._lock:
            pcm, native_sr = self._synthesize_wav_bytes(clean_text)
        if not pcm:
            return
        if target_sample_rate and native_sr != target_sample_rate:
            pcm = _resample_int16_pcm(pcm, native_sr, target_sample_rate)
        yield pcm

    def speak(self, text: str):
        if not text:
            return
        pcm, sr = self._synthesize_wav_bytes(text)
        if not pcm or not self.audio:
            return
        stream = self.audio.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=sr,
            output=True,
        )
        chunk_bytes = 2048
        for i in range(0, len(pcm), chunk_bytes):
            stream.write(pcm[i:i + chunk_bytes])
        stream.stop_stream()
        stream.close()

    def terminate(self):
        if self.audio is not None:
            try:
                self.audio.terminate()
            except Exception:
                pass
            self.audio = None


class AdaptiveTTS:
    """
    Switches seamlessly between GPU KokoroTTS (Normal Mode) and CPU Piper TTS (Gaming Light Mode),
    falling back to CPU Kokoro if Piper is unavailable.
    """

    def __init__(
        self,
        kokoro_tts: Any,
        piper_tts: Optional[TextToSpeech] = None,
    ):
        self.kokoro = kokoro_tts
        self.piper = piper_tts
        self.light_mode = False
        self.active_backend = "kokoro_gpu" if getattr(kokoro_tts, "device", "cpu") == "cuda" else "kokoro_cpu"
        self.sample_rate = getattr(kokoro_tts, "sample_rate", 24000)
        self._lock = threading.RLock()

    @property
    def device(self) -> str:
        return "cpu" if self.light_mode else getattr(self.kokoro, "device", "cpu")

    def set_light_mode(self, enabled: bool, dry_run: bool = False) -> dict[str, Any]:
        enabled = bool(enabled)
        with self._lock:
            if enabled == self.light_mode:
                return {"light_mode": self.light_mode, "backend": self.active_backend, "changed": False}

            if enabled:
                self.light_mode = True
                if hasattr(self.kokoro, "offload_from_gpu"):
                    self.kokoro.offload_from_gpu(dry_run=dry_run)

                if self.piper is None and TextToSpeech.is_available():
                    self.piper = TextToSpeech(lazy_load=True, init_audio_output=False)

                if self.piper is not None and (dry_run or self.piper.load_voice()):
                    self.active_backend = "piper_cpu"
                else:
                    if hasattr(self.kokoro, "switch_to_cpu_fallback"):
                        self.kokoro.switch_to_cpu_fallback(dry_run=dry_run)
                    self.active_backend = "kokoro_cpu"
            else:
                self.light_mode = False
                if hasattr(self.kokoro, "restore_to_gpu"):
                    self.kokoro.restore_to_gpu(dry_run=dry_run)
                self.active_backend = "kokoro_gpu" if getattr(self.kokoro, "device", "cpu") == "cuda" else "kokoro_cpu"

            return {"light_mode": self.light_mode, "backend": self.active_backend, "changed": True}

    def synthesize_stream(
        self,
        text: str,
        urgency: str = "normal",
        current_hour: Optional[int] = None,
    ) -> Generator[bytes, None, None]:
        with self._lock:
            use_piper = self.light_mode and self.active_backend == "piper_cpu" and self.piper is not None
        if use_piper:
            yield from self.piper.synthesize_stream(
                text,
                target_sample_rate=self.sample_rate,
                urgency=urgency,
                current_hour=current_hour,
            )
            return
        if self.kokoro is not None:
            yield from self.kokoro.synthesize_stream(
                text,
                urgency=urgency,
                current_hour=current_hour,
            )

    def get_backchannel_bridge(self, *args, **kwargs):
        if self.kokoro is not None and hasattr(self.kokoro, "get_backchannel_bridge"):
            return self.kokoro.get_backchannel_bridge(*args, **kwargs)
        return None