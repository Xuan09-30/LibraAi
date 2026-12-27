"""
Project Libra — Ubuntu Sub-Brain Voice Fallback Service (Phase 2B.3).

Designed to run on `chenserver` (100.87.162.69, Tailscale/loopback bound) when
the Windows Main PC is asleep/off:
  - `GET /subbrain/health` — fast health probe (<1s)
  - `POST /subbrain/voice` — transcribes WAV via faster-whisper (`tiny`/`base`),
    classifies intent into:
      * `SIMPLE_QA`        (Fast-Path Open-Meteo weather/time <2s, or small local Ollama e.g. `qwen3:1.7b`)
      * `REQUIRES_DESKTOP` (returns `requires_desktop=True` so Pi 4 triggers Wake-and-Queue)
      * `NEEDS_MAIN_BRAIN` (replies "My main brain is asleep right now—want me to wake your PC?")
    and synthesizes reply audio via local Piper TTS when available.
"""

from __future__ import annotations

import base64
import datetime
import hmac
import ipaddress
import io
import logging
import os
import re
import shutil
import subprocess
import time
import wave
from typing import Any, Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import requests
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from pi_node.pc_handoff import fetch_fast_weather
from pi_node.wol import parse_speaker_volume_command

logger = logging.getLogger("libra.sub_brain")

DEFAULT_SUBBRAIN_PORT = 8795
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
DEFAULT_OLLAMA_MODEL = "qwen3:1.7b"
DEFAULT_CITY = "Kuala Lumpur"
DEFAULT_WHISPER_LANGUAGE = "en"
DEFAULT_MAX_NO_SPEECH_PROB = 0.75
DEFAULT_TIMEZONE = "Asia/Kuala_Lumpur"
DEFAULT_MORNING_VOLUME_PCT = 20

_THINK_TAG_RE = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL | re.IGNORECASE)

_WEATHER_RE = re.compile(
    r"\b(?:weather|rain|raining|umbrella|forecast|temperature|hot|humid|storm|sunny|cloudy)\b",
    re.IGNORECASE,
)
_TIME_RE = re.compile(
    r"\b(?:what\s+time\s+is\s+it|what(?:'s|s|\s+is)\s+the\s+time|time\s+is\s+it|current\s+time|tell\s+me\s+the\s+time|what(?:'s|s|\s+is)\s+the\s+date|what\s+day\s+is\s+it)\b",
    re.IGNORECASE,
)
_DESKTOP_CONTROL_RE = re.compile(
    r"\b(?:open|launch|start|close|quit|kill|minimize|maximize|switch\s+to|focus)\s+"
    r"(?:spotify|notepad|chrome|firefox|discord|steam|valorant|vscode|vs\s*code|code|calculator|explorer|obs|blender|word|excel|terminal|browser)\b"
    r"|\b(?:type|click|press|take\s+a?\s*screenshot|play\s+.+\s+on\s+(?:my\s+)?(?:pc|desktop|computer|spotify))\b",
    re.IGNORECASE,
)
_MAIN_BRAIN_RE = re.compile(
    r"\b(?:deep\s+research|refactor|debug\s+my\s+code|analyze\s+(?:this|my)\s+(?:pdf|document|repo|codebase)|"
    r"write\s+a\s+(?:full|complete)\s+(?:app|script|program)|search\s+my\s+(?:files|vault|notes))\b",
    re.IGNORECASE,
)
_GOOD_MORNING_RE = re.compile(
    r"\b(?:good\s*morning|morning\s+libra|wake\s+up\s+(?:my\s+)?pc)\b",
    re.IGNORECASE,
)
_EXACT_GOOD_MORNING_PHRASES = frozenset({
    "morning",
    "good morning",
    "goodmorning",
    "morning libra",
    "good morning libra",
    "hey libra good morning",
    "hey good morning",
    "hi good morning",
    "hey morning",
    "wake up my pc",
    "wake up pc",
})


def _normalize_route_text(transcript: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9\s']", " ", str(transcript or "").lower())
    return re.sub(r"\s+", " ", clean).strip()


def _match_good_morning(transcript: str) -> bool:
    raw = str(transcript or "").strip()
    if not raw:
        return False
    if _GOOD_MORNING_RE.search(raw):
        return True
    norm = _normalize_route_text(raw).replace("'", "")
    return norm in _EXACT_GOOD_MORNING_PHRASES


def _match_time_query(transcript: str) -> bool:
    norm = _normalize_route_text(transcript)
    if not norm:
        return False
    return bool(_TIME_RE.search(norm))


def _get_subbrain_now() -> datetime.datetime:
    tz_name = (os.getenv("SUBBRAIN_TIMEZONE", DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE).strip()
    try:
        return datetime.datetime.now(ZoneInfo(tz_name))
    except (ZoneInfoNotFoundError, Exception):
        return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))


def _format_spoken_time(now: datetime.datetime) -> str:
    hour12 = now.hour % 12 or 12
    ampm = "AM" if now.hour < 12 else "PM"
    return f"It's {hour12}:{now.minute:02d} {ampm}."


def is_allowed_subbrain_bind_host(host: str) -> bool:
    """S3-aligned bind guard: allows only loopback or Tailscale CGNAT (100.64.0.0/10)."""
    clean = str(host or "").strip().lower()
    if clean in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(clean)
        return ip.is_loopback or (ip in ipaddress.ip_network("100.64.0.0/10"))
    except ValueError:
        return False


def classify_subbrain_intent(transcript: str) -> str:
    """
    Classifies a voice transcript into one of:
      - `GOOD_MORNING`     (triggers Pi 4 asleep-PC Good Morning routine)
      - `REQUIRES_DESKTOP` (needs Windows PC -> triggers Pi 4 Wake-and-Queue)
      - `NEEDS_MAIN_BRAIN` (heavy task -> offer to wake Main PC)
      - `SIMPLE_QA`        (fast-path weather/time or small local Ollama)
    """
    clean = str(transcript or "").strip()
    if not clean:
        return "SIMPLE_QA"
    if _match_good_morning(clean):
        return "GOOD_MORNING"
    if parse_speaker_volume_command(clean) is not None:
        return "SET_VOLUME"
    if _DESKTOP_CONTROL_RE.search(clean):
        return "REQUIRES_DESKTOP"
    if _MAIN_BRAIN_RE.search(clean):
        return "NEEDS_MAIN_BRAIN"
    return "SIMPLE_QA"


def _is_meaningful_transcript(text: str) -> bool:
    """Rejects empty or punctuation-only transcripts (prevents silence hallucinations)."""
    clean = str(text or "").strip()
    return bool(clean and re.search(r"[a-zA-Z0-9]", clean))


def transcribe_audio_with_whisper_model(
    model: Any,
    audio_np: np.ndarray,
    *,
    language: Optional[str] = None,
    vad_filter: bool = True,
    max_no_speech_prob: float = DEFAULT_MAX_NO_SPEECH_PROB,
) -> str:
    """
    Runs Faster-Whisper with `language="en"` (configurable via `SUBBRAIN_WHISPER_LANGUAGE`)
    and `vad_filter=True`, dropping segments with `no_speech_prob > max_no_speech_prob`
    and empty/punctuation-only transcripts.
    """
    if model is None or audio_np is None or getattr(audio_np, "size", 0) == 0:
        return ""
    eff_lang = (
        str(language).strip()
        if language is not None
        else (os.environ.get("SUBBRAIN_WHISPER_LANGUAGE", DEFAULT_WHISPER_LANGUAGE).strip() or DEFAULT_WHISPER_LANGUAGE)
    )
    kwargs: Dict[str, Any] = {
        "beam_size": 1,
        "vad_filter": bool(vad_filter),
        "condition_on_previous_text": False,
        "temperature": 0.0,
    }
    if eff_lang and eff_lang.lower() != "auto":
        kwargs["language"] = eff_lang

    segments, _ = model.transcribe(audio_np, **kwargs)
    kept_parts = []
    for seg in segments:
        ns_prob = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
        if ns_prob > float(max_no_speech_prob):
            continue
        seg_text = str(getattr(seg, "text", "") or "").strip()
        if seg_text:
            kept_parts.append(seg_text)

    combined = " ".join(kept_parts).strip()
    if not _is_meaningful_transcript(combined):
        return ""
    return combined


def _strip_think_tags(text: str) -> str:
    return _THINK_TAG_RE.sub("", str(text or "")).strip()


def _wav_bytes_to_float32_16k(wav_bytes: bytes) -> np.ndarray:
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            if wf.getnchannels() > 1:
                arr = arr.reshape(-1, wf.getnchannels()).mean(axis=1)
            return arr
    except Exception:
        return np.array([], dtype=np.float32)


def synthesize_piper_wav_b64(text: str, *, piper_model: str = "en_US-amy-medium", timeout_sec: float = 12.0) -> str:
    """Synthesizes WAV audio via local Piper CLI and returns base64 string (or '' if unavailable)."""
    clean = str(text or "").strip()
    piper_bin = shutil.which("piper")
    if not (clean and piper_bin and piper_model):
        return ""
    try:
        proc = subprocess.run(
            [piper_bin, "--model", str(piper_model), "--output_file", "-"],
            input=clean.encode("utf-8"),
            capture_output=True,
            timeout=timeout_sec,
            check=True,
        )
        if proc.stdout:
            return base64.b64encode(proc.stdout).decode("ascii")
    except Exception as exc:
        logger.warning(f"[SubBrain] Piper synthesis skipped: {exc}")
    return ""


def _answer_fast_path(
    transcript: str,
    *,
    default_city: str = DEFAULT_CITY,
    weather_fn: Optional[Callable[[str], str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Handles time/date and weather queries deterministically in <2s without LLM latency."""
    if _match_time_query(transcript):
        now = _get_subbrain_now()
        return "fast_time", _format_spoken_time(now)
    if _WEATHER_RE.search(transcript):
        fn = weather_fn or (lambda city: fetch_fast_weather(city=city, timeout_sec=2.5))
        return "fast_weather", fn(default_city)
    return None, None


def _query_local_ollama(
    transcript: str,
    *,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    model: str = DEFAULT_OLLAMA_MODEL,
    default_city: str = DEFAULT_CITY,
    timeout_sec: float = 12.0,
) -> str:
    payload = {
        "model": model,
        "stream": False,
        "think": False,
        "options": {"num_predict": 120, "temperature": 0.4},
        "messages": [
            {
                "role": "system",
                "content": (
                    f"You are Libra's lightweight Ubuntu sub-brain (location: {default_city}). "
                    "Answer in 1 to 2 crisp, natural spoken sentences with no markdown."
                ),
            },
            {"role": "user", "content": transcript},
        ],
    }
    resp = requests.post(ollama_url, json=payload, timeout=timeout_sec)
    resp.raise_for_status()
    data = resp.json()
    content = (data.get("message") or {}).get("content") or ""
    cleaned = _strip_think_tags(content)
    return cleaned or "I'm not sure about that right now."


def create_subbrain_app(
    *,
    token: str = "",
    ollama_url: str = DEFAULT_OLLAMA_URL,
    ollama_model: str = DEFAULT_OLLAMA_MODEL,
    default_city: str = DEFAULT_CITY,
    piper_model: str = "en_US-amy-medium",
    transcriber: Optional[Callable[[np.ndarray], str]] = None,
    llm_fn: Optional[Callable[[str], str]] = None,
    weather_fn: Optional[Callable[[str], str]] = None,
    tts_fn: Optional[Callable[[str], str]] = None,
) -> FastAPI:
    app = FastAPI(title="Project Libra Ubuntu Sub-Brain", docs_url=None, redoc_url=None)
    expected_token = str(token or os.environ.get("SUBBRAIN_TOKEN", "")).strip()

    def _require_optional_auth(authorization: Optional[str] = Header(None)) -> None:
        if not expected_token:
            return
        provided = ""
        if authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        if not provided or not hmac.compare_digest(provided, expected_token):
            raise HTTPException(status_code=401, detail="Unauthorized sub-brain request.")

    def _default_transcribe(audio_np: np.ndarray) -> str:
        if audio_np.size == 0:
            return ""
        try:
            from faster_whisper import WhisperModel

            mdl_name = os.environ.get("SUBBRAIN_WHISPER_MODEL", "tiny")
            model = getattr(app.state, "_whisper_model", None)
            if model is None:
                model = WhisperModel(mdl_name, device="cpu", compute_type="int8")
                app.state._whisper_model = model
            segments_text = transcribe_audio_with_whisper_model(model, audio_np)
            return segments_text
        except Exception as exc:
            logger.warning(f"[SubBrain] Whisper transcription failed: {exc}")
            return ""

    stt_callable = transcriber or _default_transcribe
    llm_callable = llm_fn or (
        lambda q: _query_local_ollama(q, ollama_url=ollama_url, model=ollama_model, default_city=default_city)
    )
    tts_callable = tts_fn or (lambda txt: synthesize_piper_wav_b64(txt, piper_model=piper_model))

    @app.get("/subbrain/health")
    async def get_subbrain_health():
        return {
            "status": "ok",
            "service": "libra_subbrain",
            "model": ollama_model,
            "default_city": default_city,
            "timestamp": time.time(),
        }

    @app.post("/subbrain/voice", dependencies=[Depends(_require_optional_auth)])
    async def post_subbrain_voice(
        audio: Optional[UploadFile] = File(None),
        transcript: Optional[str] = Form(None),
    ):
        t0 = time.perf_counter()
        text = str(transcript or "").strip()
        if not text and audio is not None:
            try:
                raw_bytes = await audio.read()
                if raw_bytes:
                    audio_np = _wav_bytes_to_float32_16k(raw_bytes)
                    text = str(stt_callable(audio_np) or "").strip()
            finally:
                try:
                    await audio.close()
                except Exception:
                    pass

        if not _is_meaningful_transcript(text):
            return JSONResponse({
                "status": "unrecognized",
                "intent": "SIMPLE_QA",
                "intent_class": "SIMPLE_QA",
                "requires_desktop": False,
                "transcript": "",
                "transcribed_text": "",
                "reply_text": "",
                "audio_base64": "",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            })

        intent_class = classify_subbrain_intent(text)
        if intent_class == "GOOD_MORNING":
            w_fn = weather_fn or (lambda city: fetch_fast_weather(city=city, timeout_sec=2.5))
            try:
                weather_line = str(w_fn(default_city) or "").strip()
            except Exception as w_err:
                logger.warning(f"[SubBrain] Good morning weather fetch failed: {w_err}")
                weather_line = ""
            reply = (
                f"Good morning! Waking your desktop now. {weather_line}"
                if weather_line
                else "Good morning! Waking your desktop now."
            )
            audio_b64 = tts_callable(reply)
            morning_vol = int(os.getenv("SUBBRAIN_MORNING_VOLUME_PCT", str(DEFAULT_MORNING_VOLUME_PCT)) or DEFAULT_MORNING_VOLUME_PCT)
            logger.info("[SubBrain] transcript=%r | route=good_morning | intent=GOOD_MORNING", text)
            return JSONResponse({
                "status": "good_morning",
                "intent": "GOOD_MORNING",
                "intent_class": "GOOD_MORNING",
                "route": "good_morning",
                "fast_path": True,
                "requires_desktop": False,
                "transcript": text,
                "transcribed_text": text,
                "reply_text": reply,
                "weather_text": weather_line,
                "audio_base64": audio_b64,
                "pi_action": {"set_volume_pct": morning_vol, "wake_pc": True},
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            })

        if intent_class == "SET_VOLUME":
            vol_pct = parse_speaker_volume_command(text)
            if vol_pct is not None:
                reply = "Speaker volume muted." if vol_pct == 0 else f"Speaker volume set to {vol_pct} percent."
                audio_b64 = tts_callable(reply)
                logger.info("[SubBrain] transcript=%r | route=set_volume | intent=SET_VOLUME | pct=%d", text, vol_pct)
                return JSONResponse({
                    "status": "success",
                    "intent": "SET_VOLUME",
                    "intent_class": "SET_VOLUME",
                    "route": "set_volume",
                    "fast_path": True,
                    "requires_desktop": False,
                    "transcript": text,
                    "transcribed_text": text,
                    "reply_text": reply,
                    "audio_base64": audio_b64,
                    "pi_action": {"set_volume_pct": vol_pct, "apply_before_playback": True},
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                })

        if intent_class == "REQUIRES_DESKTOP":
            logger.info("[SubBrain] transcript=%r | route=requires_desktop | intent=REQUIRES_DESKTOP", text)
            return JSONResponse({
                "status": "requires_desktop",
                "intent": "REQUIRES_DESKTOP",
                "intent_class": "REQUIRES_DESKTOP",
                "route": "requires_desktop",
                "requires_desktop": True,
                "transcript": text,
                "transcribed_text": text,
                "reply_text": "",
                "audio_base64": "",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            })

        if intent_class == "NEEDS_MAIN_BRAIN":
            reply = "My main brain is asleep right now—want me to wake your PC?"
            audio_b64 = tts_callable(reply)
            logger.info("[SubBrain] transcript=%r | route=needs_main_brain | intent=NEEDS_MAIN_BRAIN", text)
            return JSONResponse({
                "status": "needs_main_brain",
                "intent": "NEEDS_MAIN_BRAIN",
                "intent_class": "NEEDS_MAIN_BRAIN",
                "route": "needs_main_brain",
                "requires_desktop": False,
                "transcript": text,
                "transcribed_text": text,
                "reply_text": reply,
                "audio_base64": audio_b64,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            })

        # SIMPLE_QA: Deterministic time/weather fast-path first (<2s), else small local Ollama
        fast_route, fast_reply = _answer_fast_path(text, default_city=default_city, weather_fn=weather_fn)
        fast_path = fast_reply is not None
        route = fast_route or "llm"
        if fast_reply is not None:
            reply = fast_reply
        else:
            try:
                reply = str(llm_callable(text) or "").strip() or "I couldn't find a quick answer for that."
            except Exception as exc:
                logger.warning(f"[SubBrain] Local Ollama error: {exc}")
                reply = "My main brain is asleep and my local sub-brain is busy right now."

        logger.info("[SubBrain] transcript=%r | route=%s | intent=SIMPLE_QA", text, route)
        audio_b64 = tts_callable(reply)
        return JSONResponse({
            "status": "success",
            "intent": "SIMPLE_QA",
            "intent_class": "SIMPLE_QA",
            "route": route,
            "requires_desktop": False,
            "fast_path": fast_path,
            "transcript": text,
            "transcribed_text": text,
            "reply_text": reply,
            "audio_base64": audio_b64,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        })

    return app


if __name__ == "__main__":
    import uvicorn

    bind_host = os.environ.get("SUBBRAIN_HOST", "127.0.0.1").strip()
    bind_port = int(os.environ.get("SUBBRAIN_PORT", str(DEFAULT_SUBBRAIN_PORT)))
    if not is_allowed_subbrain_bind_host(bind_host) and os.environ.get("SUBBRAIN_ALLOW_UNSAFE_BIND") != "1":
        raise SystemExit(
            f"Refusing to bind Ubuntu Sub-Brain on non-Tailscale/non-loopback host {bind_host!r}. "
            "Use 127.0.0.1 or your Tailscale 100.x.y.z IP."
        )
    app = create_subbrain_app(
        ollama_url=os.environ.get("SUBBRAIN_OLLAMA_URL", DEFAULT_OLLAMA_URL),
        ollama_model=os.environ.get("SUBBRAIN_OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL),
        default_city=os.environ.get("SUBBRAIN_DEFAULT_CITY", DEFAULT_CITY),
        piper_model=os.environ.get("SUBBRAIN_PIPER_MODEL", "en_US-amy-medium"),
    )
    uvicorn.run(app, host=bind_host, port=bind_port)
