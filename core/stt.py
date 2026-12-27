import gc
import math
import os
import sys
import re
import importlib
import threading
from typing import Dict, Any
import numpy as np

# On Windows (Python 3.8+), DLLs from pip packages must be registered via os.add_dll_directory
def register_cuda_dlls():
    if sys.platform == "win32":
        # Search inside site-packages for torch/lib and nvidia CUDA/cuDNN DLL directories
        site_packages = [p for p in sys.path if "site-packages" in p]
        for sp in site_packages:
            torch_lib = os.path.join(sp, "torch", "lib")
            if os.path.isdir(torch_lib):
                try:
                    os.add_dll_directory(torch_lib)
                    os.environ["PATH"] = torch_lib + os.pathsep + os.environ.get("PATH", "")
                except Exception:
                    pass
            nvidia_dir = os.path.join(sp, "nvidia")
            if os.path.isdir(nvidia_dir):
                for root, _, files in os.walk(nvidia_dir):
                    if any(f.endswith(".dll") for f in files):
                        try:
                            os.add_dll_directory(root)
                            os.environ["PATH"] = root + os.pathsep + os.environ.get("PATH", "")
                        except Exception:
                            pass

register_cuda_dlls()

try:
    from faster_whisper import WhisperModel
    FASTER_WHISPER_AVAILABLE = True
except ImportError:
    WhisperModel = None
    FASTER_WHISPER_AVAILABLE = False
    try:
        whisper = importlib.import_module("whisper")
    except ImportError:
        whisper = None


class SpeechToText:
    MIN_PEAK_AMPLITUDE: float = 0.012
    MIN_RMS_ENERGY: float = 0.003
    MAX_NO_SPEECH_PROB: float = 0.60
    LOW_CONFIDENCE_NO_SPEECH_PROB: float = 0.45
    MIN_AVG_LOGPROB: float = -1.0
    LOW_CONFIDENCE_AVG_LOGPROB: float = -0.75
    MAX_COMPRESSION_RATIO: float = 2.4

    # Known Whisper silence/noise hallucinations
    ALWAYS_PHANTOM_PHRASES = frozenset({
        "thanks for watching",
        "thank you for watching",
        "please subscribe",
        "subscribe",
        "subtitles by",
        "amara org",
        "mbc",
        "uh",
        "um",
        "hmm",
        "hm",
        "mm",
        "ah",
        "oh",
    })
    LOW_CONF_PHANTOM_PHRASES = frozenset({
        "thank you",
        "thank you very much",
        "thanks",
        "you",
        "bye",
        "okay",
        "ok",
    })

    def __init__(
        self,
        model_size: str = "large-v3-turbo",
        device: str = "cuda",
        compute_type: str = "float16",
        initial_prompt: str = "Libra, Valorant, Riot, Steam, Fernando Alonso, Kepong, Kuala Lumpur, Qwen, benchmarks, benchmark, RTX 5070, RTX 5080, GPU, CPU, RAM, VRAM, Nvidia, DLSS, framerate, specs, hardware.",
        lazy_load: bool = False,
        language: str | None = None,
        vad_filter: bool | None = None,
        segment_no_speech_threshold: float | None = None,
    ):
        """Initializes Faster-Whisper on CUDA float16 with CPU fallback and Gaming Light Mode switching."""
        stt_cfg: Dict[str, Any] = {}
        try:
            from core.config_manager import load_section
            stt_cfg = load_section(
                "stt",
                defaults={"language": "en", "vad_filter": True, "max_no_speech_prob": 0.75},
            )
        except Exception:
            stt_cfg = {}

        cfg_lang = str(language if language is not None else stt_cfg.get("language", "en")).strip()
        self.language = None if cfg_lang.lower() == "auto" else (cfg_lang or "en")
        self.vad_filter = bool(vad_filter if vad_filter is not None else stt_cfg.get("vad_filter", True))
        self.segment_no_speech_threshold = float(
            segment_no_speech_threshold
            if segment_no_speech_threshold is not None
            else stt_cfg.get("max_no_speech_prob", 0.75)
        )
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self._normal_model_size = model_size
        self._normal_device = device
        self._normal_compute_type = compute_type
        self.light_mode = False
        self.cpu_threads = 2
        self._model_lock = threading.RLock()
        self.initial_prompt = initial_prompt
        self.use_faster = FASTER_WHISPER_AVAILABLE
        self.model = None
        self.last_transcription_meta: Dict[str, Any] = {}

        if lazy_load:
            return

        if not self.use_faster and whisper is None:
            raise ImportError("Install faster-whisper or openai-whisper to use speech recognition.")

        self._load_normal_model()

    def _release_model_memory(self):
        """Releases current Whisper model references and clears PyTorch CUDA cache."""
        self.model = None
        gc.collect()
        try:
            if "torch" in sys.modules:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
        except Exception:
            pass

    def _load_normal_model(self):
        self.model_size = self._normal_model_size
        self.device = self._normal_device
        self.compute_type = self._normal_compute_type
        print(f"[STT] Loading Whisper ({self.model_size}) on {self.device} ({self.compute_type})...")
        try:
            if self.use_faster:
                self.model = WhisperModel(
                    self.model_size,
                    device=self.device,
                    compute_type=self.compute_type,
                )
            else:
                self.model = whisper.load_model(self.model_size, device=self.device)
            print("[STT] GPU Whisper engine online.")
        except Exception as e:
            print(f"[STT Warning] GPU initialization failed ({e}). Falling back to CPU...")
            self.device = "cpu"
            self.compute_type = "int8"
            if self.use_faster:
                self.model = WhisperModel("small.en", device="cpu", compute_type="int8")
            else:
                self.model = whisper.load_model("small.en", device="cpu")
            print("[STT] CPU Fallback active.")

    def set_light_mode(
        self,
        enabled: bool,
        light_model: str = "small",
        cpu_threads: int = 2,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Switches STT between normal GPU mode and Gaming Light Mode (faster-whisper small/int8 on CPU).
        Releases CUDA VRAM immediately upon entering light mode and restores GPU mode on exit.
        """
        enabled = bool(enabled)
        with self._model_lock:
            if enabled == self.light_mode:
                return {
                    "light_mode": self.light_mode,
                    "model_size": self.model_size,
                    "device": self.device,
                    "compute_type": self.compute_type,
                    "cpu_threads": self.cpu_threads,
                    "changed": False,
                }

            self._release_model_memory()
            self.cpu_threads = max(1, int(cpu_threads))

            if enabled:
                self.light_mode = True
                self.model_size = light_model
                self.device = "cpu"
                self.compute_type = "int8"
                if not dry_run:
                    try:
                        if self.use_faster and WhisperModel is not None:
                            self.model = WhisperModel(
                                light_model,
                                device="cpu",
                                compute_type="int8",
                                cpu_threads=self.cpu_threads,
                            )
                        elif whisper is not None:
                            self.model = whisper.load_model(light_model, device="cpu")
                        print(f"[STT] Switched to Gaming Light Mode: {light_model} on CPU (int8, threads={self.cpu_threads}).")
                    except Exception as e:
                        print(f"[STT Light Mode Warning]: {e}")
            else:
                self.light_mode = False
                self.model_size = self._normal_model_size
                self.device = self._normal_device
                self.compute_type = self._normal_compute_type
                if not dry_run and (self.use_faster or whisper is not None):
                    self._load_normal_model()

            return {
                "light_mode": self.light_mode,
                "model_size": self.model_size,
                "device": self.device,
                "compute_type": self.compute_type,
                "cpu_threads": self.cpu_threads,
                "changed": True,
            }

    @staticmethod
    def _strip_wake_for_length(text: str) -> str:
        clean = re.sub(r"[^a-zA-Z0-9\s]", " ", (text or "").lower()).strip()
        clean = re.sub(r"^(?:hey\s+libra|libra|hey|okay|ok|um|uh)\b\s*", "", clean).strip()
        return clean

    def transcribe_with_metadata(self, audio_data: np.ndarray | bytes) -> Dict[str, Any]:
        """
        Transcribes PCM audio and returns both text and hallucination/confidence metadata.
        Rejects silence/hiss before peak normalization, high no_speech_prob, very low avg_logprob,
        high compression_ratio repetition loops, and known Whisper phantom phrases.
        """
        meta: Dict[str, Any] = {
            "text": "",
            "raw_text": "",
            "rejected": False,
            "reject_reason": None,
            "no_speech_prob": 0.0,
            "avg_logprob": 0.0,
            "compression_ratio": 1.0,
            "duration_sec": 0.0,
            "rms": 0.0,
            "peak": 0.0,
            "confidence": 0.0,
            "is_low_confidence": False,
            "is_short": True,
        }

        def _reject(reason: str, raw_text: str = "") -> Dict[str, Any]:
            meta["text"] = ""
            meta["raw_text"] = raw_text
            meta["rejected"] = True
            meta["reject_reason"] = reason
            self.last_transcription_meta = dict(meta)
            return meta

        if audio_data is None:
            return _reject("empty_audio")

        # Input handling: automatically convert raw int16 PCM bytes or numpy arrays into float32 normalized to [-1.0, 1.0].
        if isinstance(audio_data, (bytes, bytearray)):
            if len(audio_data) == 0:
                return _reject("empty_audio")
            audio_np = np.frombuffer(audio_data, dtype=np.int16).astype(np.float32) / 32768.0
        elif isinstance(audio_data, np.ndarray):
            if audio_data.size == 0:
                return _reject("empty_audio")
            audio_np = audio_data.flatten()
            if audio_np.dtype == np.int16:
                audio_np = audio_np.astype(np.float32) / 32768.0
            else:
                audio_np = audio_np.astype(np.float32)
                max_abs = float(np.max(np.abs(audio_np))) if len(audio_np) > 0 else 0.0
                if max_abs > 1.0:
                    audio_np = audio_np / 32768.0
        else:
            return _reject("invalid_audio_type")

        audio_np = np.clip(audio_np, -1.0, 1.0)
        if len(audio_np) == 0:
            return _reject("empty_audio")

        duration_sec = float(len(audio_np)) / 16000.0
        max_val = float(np.max(np.abs(audio_np)))
        rms_val = float(np.sqrt(np.mean(audio_np ** 2)))
        meta["duration_sec"] = round(duration_sec, 3)
        meta["peak"] = round(max_val, 5)
        meta["rms"] = round(rms_val, 5)

        # Reject near-silence / mic hiss BEFORE peak normalization so noise is never boosted to 95%
        if max_val < self.MIN_PEAK_AMPLITUDE or rms_val < self.MIN_RMS_ENERGY:
            return _reject("below_noise_floor")

        if max_val > self.MIN_PEAK_AMPLITUDE:
            audio_np = audio_np / max_val * 0.95

        text = ""
        no_speech_prob = 0.0
        avg_logprob = 0.0
        compression_ratio = 1.0
        try:
            with self._model_lock:
                if self.model is None:
                    return _reject("model_not_loaded")
                if self.use_faster:
                    transcribe_kwargs: Dict[str, Any] = {
                        "beam_size": 1,
                        "condition_on_previous_text": False,
                        "temperature": 0.0,
                        "initial_prompt": self.initial_prompt,
                        "vad_filter": self.vad_filter,
                    }
                    if self.language:
                        transcribe_kwargs["language"] = self.language
                    segments, info = self.model.transcribe(audio_np, **transcribe_kwargs)
                    raw_seg_list = list(segments)

                    # Drop individual segments whose no_speech_prob exceeds segment_no_speech_threshold (default 0.75)
                    seg_thresh = float(getattr(self, "segment_no_speech_threshold", 0.75))
                    seg_list = [
                        s for s in raw_seg_list
                        if float(getattr(s, "no_speech_prob", 0.0) or 0.0) <= seg_thresh
                    ]

                    if not seg_list:
                        if raw_seg_list:
                            no_speech_prob = max(
                                (float(getattr(s, "no_speech_prob", 1.0) or 1.0) for s in raw_seg_list),
                                default=1.0,
                            )
                        else:
                            no_speech_prob = float(getattr(info, "no_speech_prob", 1.0) or 1.0)
                    else:
                        seg_max_ns = max(
                            (float(getattr(s, "no_speech_prob", 0.0) or 0.0) for s in seg_list),
                            default=0.0,
                        )
                        info_ns = float(getattr(info, "no_speech_prob", 0.0) or 0.0)
                        no_speech_prob = max(seg_max_ns, info_ns)

                    if seg_list:
                        lps = [float(getattr(s, "avg_logprob", 0.0) or 0.0) for s in seg_list]
                        crs = [float(getattr(s, "compression_ratio", 1.0) or 1.0) for s in seg_list]
                        avg_logprob = sum(lps) / len(lps)
                        compression_ratio = max(crs)
                    text = " ".join([str(getattr(seg, "text", "") or "").strip() for seg in seg_list]).strip()
                else:
                    ow_kwargs: Dict[str, Any] = {
                        "fp16": (self.device == "cuda"),
                        "beam_size": 1,
                        "condition_on_previous_text": False,
                        "temperature": 0.0,
                        "initial_prompt": self.initial_prompt,
                    }
                    if self.language:
                        ow_kwargs["language"] = self.language
                    result = self.model.transcribe(audio_np, **ow_kwargs)
                    no_speech_prob = float(result.get("no_speech_prob", 0.0) or 0.0)
                    segs = result.get("segments") or []
                    if segs:
                        lps = [float(s.get("avg_logprob", 0.0) or 0.0) for s in segs if isinstance(s, dict)]
                        crs = [float(s.get("compression_ratio", 1.0) or 1.0) for s in segs if isinstance(s, dict)]
                        if lps:
                            avg_logprob = sum(lps) / len(lps)
                        if crs:
                            compression_ratio = max(crs)
                        no_speech_prob = max(
                            [no_speech_prob]
                            + [float(s.get("no_speech_prob", 0.0) or 0.0) for s in segs if isinstance(s, dict)]
                        )
                    text = str(result.get("text", "") or "").strip()
        except Exception as ex:
            print(f"[STT Error]: {ex}")
            return _reject(f"stt_exception:{type(ex).__name__}")

        lp_score = max(0.0, min(1.0, math.exp(avg_logprob))) if avg_logprob <= 0.0 else 1.0
        confidence = round(lp_score * (1.0 - min(1.0, max(0.0, no_speech_prob))), 4)
        meta["no_speech_prob"] = round(no_speech_prob, 4)
        meta["avg_logprob"] = round(avg_logprob, 4)
        meta["compression_ratio"] = round(compression_ratio, 4)
        meta["confidence"] = confidence
        meta["raw_text"] = text
        meta["is_low_confidence"] = bool(
            no_speech_prob > self.LOW_CONFIDENCE_NO_SPEECH_PROB
            or avg_logprob < self.LOW_CONFIDENCE_AVG_LOGPROB
            or confidence < 0.55
        )

        # Hard hallucination gates
        if no_speech_prob > self.MAX_NO_SPEECH_PROB:
            return _reject("high_no_speech_prob", raw_text=text)
        if avg_logprob < self.MIN_AVG_LOGPROB:
            return _reject("low_avg_logprob", raw_text=text)
        if compression_ratio > self.MAX_COMPRESSION_RATIO:
            return _reject("high_compression_ratio", raw_text=text)
        if not text:
            return _reject("empty_transcript")

        # Filter out repetitive hallucinations
        repetitions = re.findall(r'(\b[\w\s\']+\b)(?:\s*,\s*\1){2,}', text, re.IGNORECASE)
        if repetitions:
            return _reject("repetitive_hallucination", raw_text=text)

        # Filter out known Whisper silence/subtitle phantom phrases
        norm_phrase = re.sub(r"[^a-zA-Z0-9\s]", " ", text.lower()).strip()
        norm_phrase = re.sub(r"\s+", " ", norm_phrase)
        if not norm_phrase or norm_phrase in self.ALWAYS_PHANTOM_PHRASES:
            return _reject("whisper_phantom_phrase", raw_text=text)
        if norm_phrase in self.LOW_CONF_PHANTOM_PHRASES and (
            no_speech_prob > 0.35 or avg_logprob < -0.65 or duration_sec < 0.45
        ):
            return _reject("low_conf_phantom_phrase", raw_text=text)

        # Phonetic sanitation for common Whisper acoustic confusions
        text = re.sub(r"\bbatch\s*marks\b", "benchmarks", text, flags=re.IGNORECASE)
        text = re.sub(r"\bbatch\s*mark\b", "benchmark", text, flags=re.IGNORECASE)

        core_text = self._strip_wake_for_length(text)
        meta["is_short"] = bool(len(core_text) < 5 or len(core_text.split()) < 2)
        meta["text"] = text
        self.last_transcription_meta = dict(meta)
        return meta

    def transcribe(self, audio_data: np.ndarray | bytes) -> str:
        return self.transcribe_with_metadata(audio_data)["text"]