import gc
import os
import threading
import time
import random
import logging
import warnings
from datetime import datetime
from typing import Optional, Dict, Any, Generator
from zoneinfo import ZoneInfo

try:
    import torch
    TORCH_AVAILABLE = True
except ImportError:
    torch = None
    TORCH_AVAILABLE = False
import numpy as np

# Bypass cuDNN sub-library version mismatch while keeping GPU CUDA acceleration
if TORCH_AVAILABLE and torch is not None and torch.cuda.is_available():
    torch.backends.cudnn.enabled = False
    torch.backends.cuda.matmul.allow_tf32 = True

# Suppress phonemizer and PyTorch deprecation warnings
logging.getLogger("phonemizer").setLevel(logging.ERROR)
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning)

from core.text_cleaner import normalize_for_tts

try:
    from kokoro import KPipeline
    KOKORO_AVAILABLE = True
except ImportError:
    KOKORO_AVAILABLE = False


BACKCHANNEL_PHRASES = {
    "data_science": [
        "Pulling up the data...",
        "Running the statistical analysis now...",
        "Crunching the dataset..."
    ],
    "deep_research": [
        "Looking into that now...",
        "Synthesizing the research...",
        "Scanning the latest sources..."
    ],
    "document_rag": [
        "Checking the files...",
        "Reading through the document...",
        "Scanning those pages now..."
    ],
    "default": [
        "Looking into that now...",
        "One moment while I check...",
        "Processing that right now..."
    ]
}

HEAVY_ROUTES = {
    "data_science",
    "deep_research",
    "document_rag",
    "security_scan",
    "web_search",
    "create_skill"
}


class KokoroTTS:
    def __init__(self, voice="af_heart", lang_code="a", device="cuda", lazy_load: bool = False):
        """Initializes Kokoro-82M TTS pipeline with CUDA priority, Acoustic Backchanneling & Circadian Prosody."""
        self.voice = voice
        self.lang_code = lang_code
        cuda_ok = bool(TORCH_AVAILABLE and torch is not None and torch.cuda.is_available())
        self.device = "cuda" if (cuda_ok and device == "cuda") else "cpu"
        self._normal_device = self.device
        self.sample_rate = 24000
        self.pipeline = None
        self.is_offloaded = False
        self._lock = threading.RLock()
        self.timezone = ZoneInfo("Asia/Kuala_Lumpur")

        if lazy_load:
            return

        if not KOKORO_AVAILABLE:
            print("[Kokoro Warning]: kokoro package not found.")
            return

        self._load_pipeline(self.device)

    def _load_pipeline(self, target_device: str):
        with self._lock:
            print(f"[Kokoro TTS] Loading 82M model onto {target_device} (Voice: {self.voice})...")
            try:
                self.device = target_device
                self.pipeline = KPipeline(
                    repo_id="hexgrad/Kokoro-82M",
                    lang_code=self.lang_code,
                    device=self.device,
                )
                self.is_offloaded = False
                print(f"[Kokoro TTS] Engine online on {self.device.upper()}.")
            except Exception as e:
                print(f"[Kokoro CUDA Warning]: {e}. Retrying on CPU...")
                self.device = "cpu"
                self.pipeline = KPipeline(
                    repo_id="hexgrad/Kokoro-82M",
                    lang_code=self.lang_code,
                    device="cpu",
                )
                self.is_offloaded = False

    def offload_from_gpu(self, dry_run: bool = False) -> bool:
        """Releases Kokoro CUDA pipeline from VRAM during Gaming Light Mode."""
        with self._lock:
            self.pipeline = None
            self.device = "cpu"
            self.is_offloaded = True
            if not dry_run:
                gc.collect()
                if TORCH_AVAILABLE and torch is not None and torch.cuda.is_available():
                    try:
                        torch.cuda.empty_cache()
                    except Exception:
                        pass
            print("[Kokoro TTS] Offloaded from GPU VRAM for Gaming Mode.")
            return True

    def switch_to_cpu_fallback(self, dry_run: bool = False) -> bool:
        """Offloads GPU and reloads Kokoro on CPU (used when Piper TTS is unavailable)."""
        with self._lock:
            self.offload_from_gpu(dry_run=dry_run)
            if not dry_run and KOKORO_AVAILABLE:
                self._load_pipeline("cpu")
            return True

    def restore_to_gpu(self, dry_run: bool = False) -> bool:
        """Restores Kokoro back to its normal device (CUDA) after Gaming Mode ends."""
        with self._lock:
            self.device = self._normal_device
            self.is_offloaded = False
            if not dry_run and KOKORO_AVAILABLE:
                self._load_pipeline(self._normal_device)
            return True

    def get_prosody_config(
        self,
        urgency: str = "normal",
        current_hour: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Computes Dynamic Prosody & Circadian Mode parameters (v8.0):
          - Standard voice: speed=1.05, pitch=1.0, gain=1.0
          - Urgent/Tactical: speed=1.18, pitch=1.0, gain=1.0
          - Night Mode (local time in Asia/Kuala_Lumpur between 23:00 and 06:00):
            reduces synthesis volume gain by 30% (gain=0.70), sets speed=0.95.
        """
        if current_hour is None:
            now_kl = datetime.now(self.timezone)
            hour = now_kl.hour
        else:
            hour = int(current_hour)

        is_night = (hour >= 23 or hour < 6)

        if str(urgency).lower() in ("high", "urgent", "tactical"):
            return {
                "mode": "urgent",
                "speed": 1.18,
                "pitch": 1.0,
                "gain": 1.0,
                "night_mode": False
            }

        if is_night:
            return {
                "mode": "night",
                "speed": 0.95,
                "pitch": 1.0,
                "gain": 0.70,
                "night_mode": True
            }

        return {
            "mode": "normal",
            "speed": 1.05,
            "pitch": 1.0,
            "gain": 1.0,
            "night_mode": False
        }

    def get_backchannel_bridge(
        self,
        route_or_task: str = "default",
        expected_latency_sec: float = 1.5
    ) -> Optional[Dict[str, Any]]:
        """
        Acoustic Backchanneling (v8.0):
        If an incoming query is classified as a heavy task (expected latency > 1.2s),
        immediately generates a short, natural vocal bridge ("Looking into that now...",
        "Pulling up the data...", "Checking the files...") in < 5ms so TTFA is < 300ms.
        """
        t0 = time.perf_counter()
        route_key = (route_or_task or "default").lower().strip()
        if expected_latency_sec <= 1.2 and route_key not in HEAVY_ROUTES:
            return None

        pool = BACKCHANNEL_PHRASES.get(route_key, BACKCHANNEL_PHRASES["default"])
        phrase = pool[0]

        # Generate a fast 200ms soft acoustic chime/envelope or PCM preview buffer (<5ms)
        n_samples = int(self.sample_rate * 0.20)
        t_axis = np.linspace(0.0, 0.20, n_samples, endpoint=False, dtype=np.float32)
        envelope = np.sin(np.pi * t_axis / 0.20) * 0.15
        wave = envelope * np.sin(2.0 * np.pi * 440.0 * t_axis)
        pcm_bytes = (wave * 32767.0).astype(np.int16).tobytes()

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "triggered": True,
            "phrase": phrase,
            "route": route_key,
            "pcm_bytes": pcm_bytes,
            "ttfa_ms": elapsed_ms
        }

    def synthesize_stream(
        self,
        text: str,
        urgency: str = "normal",
        current_hour: Optional[int] = None
    ) -> Generator[bytes, None, None]:
        """Yields raw int16 PCM bytes per sentence with dynamic circadian & urgency prosody."""
        clean_text = normalize_for_tts(text)
        if not clean_text.strip():
            return

        prosody = self.get_prosody_config(urgency=urgency, current_hour=current_hour)
        speed = prosody["speed"]
        gain = prosody["gain"]

        with self._lock:
            if not self.pipeline:
                return
            generator = self.pipeline(clean_text, voice=self.voice, speed=speed)
            for _, _, audio in generator:
                if audio is None or len(audio) == 0:
                    continue

                audio_np = audio.cpu().numpy() if hasattr(audio, "cpu") else np.array(audio)
                audio_scaled = np.clip(audio_np * gain, -1.0, 1.0)
                audio_int16 = (audio_scaled * 32767).astype(np.int16)
                yield audio_int16.tobytes()

    def speak(self, text: str, urgency: str = "normal", current_hour: Optional[int] = None) -> bool:
        """Synthesizes `text` via `synthesize_stream` and plays PCM audio safely via PyAudio."""
        clean_text = normalize_for_tts(text or "")
        if not clean_text.strip() or not self.pipeline:
            return False
        try:
            import pyaudio
        except ImportError:
            return False

        pa = None
        stream = None
        played = False
        try:
            with self._lock:
                chunks = list(self.synthesize_stream(clean_text, urgency=urgency, current_hour=current_hour))
            if not chunks:
                return False
            pa = pyaudio.PyAudio()
            stream = pa.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=int(self.sample_rate or 24000),
                output=True,
            )
            for pcm in chunks:
                if pcm:
                    stream.write(pcm)
                    played = True
            return played
        except Exception as exc:
            print(f"[Kokoro TTS Playback Warning]: {exc}")
            return False
        finally:
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            if pa is not None:
                try:
                    pa.terminate()
                except Exception:
                    pass
