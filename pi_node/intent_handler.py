"""
Project Libra — Raspberry Pi 4 Local Voice Intent Handler (Phase 2, Day 9).

Handles post-wake voice utterances locally on the Pi 4 without blocking the
Day 8 `PiWakeWordService` audio loop:
  - Matches "open my desktop" / "wake my PC" / "turn on my computer" intents
  - Dispatches Wake-on-LAN magic packets to the Main PC's 2.5GbE MAC
  - Confirms aloud via the Pi 4 speaker
  - Leaves non-WoL utterances cleanly marked `handled=False` for Day 10
    (PC handoff) and Day 11 (offline fallback)
"""

from __future__ import annotations

import base64
import collections
import io
import logging
import os
import re
import subprocess
import threading
import time
import wave
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

import numpy as np

from core.config_manager import load_section
from pi_node.offline_fallback import OfflineFallbackResult, PiOfflineFallback
from pi_node.pc_handoff import PiPCHandoffClient, ReadinessResult, VoiceForwardResult, fetch_fast_weather, pcm_to_wav_bytes
from pi_node.wol import WolResult, send_wol_packet, set_alsa_volume, speak_local

logger = logging.getLogger("libra.pi_intent")

DEFAULT_PI_NODE_CONFIG: Dict[str, Any] = {
    "pc_mac": "",
    "wol_broadcast": "255.255.255.255",
    "wol_port": 9,
    "wol_repeat_count": 3,
    "pc_health_timeout_sec": 0.5,
    "wake_queue_timeout_sec": 60.0,
    "wake_queue_poll_interval_sec": 2.0,
    "ubuntu_subbrain_url": "",
    "ubuntu_subbrain_token": "",
    "ubuntu_health_timeout_sec": 1.0,
    "piper_model": "en_US-amy-medium",
    "piper_http_url": "",
    "default_volume_pct": 20,
    "night_volume_pct": 15,
    "good_night_volume_pct": 15,
    "morning_volume_pct": 20,
    "morning_app": "",
    "good_morning_app": "",
    "alsa_mixer_control": "Master",
    "alsa_card": "S2816",
    "default_city": "Kuala Lumpur",
    "ack_enabled": True,
    "utterance_start_timeout_sec": 3.5,
    "wake_ack_post_delay_sec": 0.08,
    "utterance_max_sec": 7.5,
    "utterance_silence_sec": 1.4,
    "tts_command": "espeak-ng",
    "output_device_index": None,
}

# Strict local Wake-on-LAN intent patterns (must refer to waking/opening/turning on the PC/desktop)
_WOL_INTENT_RE = re.compile(
    r"\b(?:open|wake(?:\s+up)?|turn\s+on|power\s+on|boot(?:\s+up)?|start(?:\s+up)?)\s+"
    r"(?:my\s+|the\s+)?(?:desktop|pc|computer|workstation|main\s+pc)\b",
    re.IGNORECASE,
)

# Negative guard so "close/shut down my desktop" or "open chrome on my desktop" never triggers WoL
_WOL_EXCLUDE_RE = re.compile(
    r"\b(?:close|shut\s*down|turn\s+off|sleep|lock|restart|reboot)\b"
    r"|(?<!turn\s)(?<!power\s)\bon\s+(?:my\s+|the\s+)?(?:desktop|pc|computer)\b",
    re.IGNORECASE,
)

# Phase 2B.2: Desktop-control command detector for Wake-and-Queue when PC is asleep
_DESKTOP_CMD_RE = re.compile(
    r"\b(?:open|launch|start|close|quit|play)\s+"
    r"(?:spotify|notepad|chrome|firefox|discord|steam|valorant|vscode|vs\s*code|code|calculator|explorer|obs|blender|word|excel|terminal|browser)\b",
    re.IGNORECASE,
)

# Phase 2B.4: Bedside Macros
_GOOD_NIGHT_RE = re.compile(r"\b(?:good\s*night|going\s+to\s+sleep|bedtime\s+mode)\b", re.IGNORECASE)
_GOOD_MORNING_RE = re.compile(r"\b(?:good\s*morning|morning\s+libra|wake\s+up\s+(?:my\s+)?pc)\b", re.IGNORECASE)

# Phase 2B.0: Known Whisper noise hallucinations on low-confidence wake triggers (score < 0.65)
_NOISE_HALLUCINATIONS = frozenset({
    "thank you",
    "thanks",
    "thank you for watching",
    "thanks for watching",
    "you",
    "bye",
    "goodbye",
    "you're welcome",
    "mbc",
    "subtitles by",
    "silence",
    "hmm",
    "huh",
    "uh",
    "um",
})


def is_noise_transcript(transcript: str, wake_score: float = 1.0) -> bool:
    """
    Phase 2B.0 noise-transcript guard:
    If Whisper returns empty text, punctuation-only, single-character artifacts,
    or known hallucination phrases from a low-confidence wake (`score < 0.65`),
    returns True so the Pi 4 stays silent instead of speaking an error.
    """
    raw = str(transcript or "").strip()
    alpha_clean = re.sub(r"[^a-zA-Z0-9\s']", "", raw).strip().lower()
    if not alpha_clean or len(alpha_clean) <= 1:
        return True
    if float(wake_score) < 0.65 and alpha_clean in _NOISE_HALLUCINATIONS:
        return True
    return False


def match_desktop_control_intent(transcript: str) -> bool:
    """Returns True if `transcript` is a desktop app/control command (not plain WoL)."""
    clean = str(transcript or "").strip()
    if not clean or match_wol_intent(clean):
        return False
    return bool(_DESKTOP_CMD_RE.search(clean))


def match_good_night_macro(transcript: str) -> bool:
    return bool(_GOOD_NIGHT_RE.search(str(transcript or "").strip()))


def match_good_morning_macro(transcript: str) -> bool:
    clean = str(transcript or "").strip()
    if _GOOD_MORNING_RE.search(clean):
        return True
    norm = re.sub(r"[^a-zA-Z0-9\s]", " ", clean.lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    return norm in ("morning", "good morning", "goodmorning", "morning libra", "good morning libra", "hey libra good morning")


def match_wol_intent(transcript: str) -> bool:
    """Returns True iff `transcript` expresses a Wake-on-LAN / 'open my desktop' command."""
    clean = str(transcript or "").strip()
    if not clean:
        return False
    if _WOL_EXCLUDE_RE.search(clean):
        return False
    return bool(_WOL_INTENT_RE.search(clean))


@dataclass(frozen=True)
class IntentResult:
    intent: str
    handled: bool
    ok: bool
    transcript: str = ""
    spoken_text: str = ""
    wol_result: Optional[WolResult] = None
    voice_result: Optional[VoiceForwardResult] = None
    fallback_result: Optional[OfflineFallbackResult] = None
    error: str = ""


class PiLocalIntentHandler:
    """
    Lightweight Pi 4 local intent dispatcher plugged into `PiWakeWordService.on_wake`.
    - Handles Wake-on-LAN ("open my desktop") locally and spawns a non-blocking
      `/api/health` readiness poller announcing "Desktop is ready." when the PC wakes.
    - Forwards non-WoL utterances to the Main PC's `/api/voice` over Tailscale while awake.
    - Leaves offline non-WoL utterances cleanly marked `intent="pc_offline", handled=False`
      for Day 11 Offline Fallback.
    """

    def __init__(
        self,
        *,
        project_root: str,
        config_path: str = "config.json",
        transcriber: Optional[Callable[[bytes], str]] = None,
        audio_capturer: Optional[Callable[[], bytes]] = None,
        wol_sender: Optional[Callable[..., WolResult]] = None,
        speaker: Optional[Callable[..., bool]] = None,
        kokoro_player: Optional[Callable[[bytes], bool]] = None,
        ack_player: Optional[Callable[[bytes], bool]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        volume_setter: Optional[Callable[..., bool]] = None,
        weather_fetcher: Optional[Callable[..., str]] = None,
        subbrain_http: Optional[Any] = None,
        pc_handoff: Optional[PiPCHandoffClient] = None,
        offline_fallback: Optional[PiOfflineFallback] = None,
        enable_wake_readiness_poll: bool = True,
        on_result: Optional[Callable[[IntentResult], None]] = None,
        on_pc_ready: Optional[Callable[[ReadinessResult], None]] = None,
    ):
        self.project_root = project_root
        self.config_path = config_path
        self._transcriber = transcriber
        self._audio_capturer = audio_capturer
        self._wol_sender = wol_sender or send_wol_packet
        self._speaker = speaker or speak_local
        self._kokoro_player = kokoro_player or self._play_wav_via_aplay
        self._ack_player = ack_player or self._kokoro_player
        self._sleep_fn = sleep_fn
        self._volume_setter = volume_setter or set_alsa_volume
        self._weather_fetcher = weather_fetcher or fetch_fast_weather
        self._subbrain_http = subbrain_http
        self.pc_handoff = pc_handoff or PiPCHandoffClient(
            project_root=project_root,
            config_path=config_path,
        )
        self.offline_fallback = offline_fallback or PiOfflineFallback(
            project_root=project_root,
            config_path=config_path,
        )
        self.enable_wake_readiness_poll = bool(enable_wake_readiness_poll)
        self._on_result = on_result
        self._on_pc_ready = on_pc_ready
        self._busy_lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._poll_stop_event = threading.Event()
        self._session_id: Optional[str] = None
        self.last_result: Optional[IntentResult] = None

    def load_config(self) -> Dict[str, Any]:
        cfg = load_section(
            "pi_node",
            defaults=DEFAULT_PI_NODE_CONFIG,
            project_root=self.project_root,
            config_path=self.config_path,
        )
        env_mac = os.environ.get("LIBRA_PC_MAC", "").strip()
        if env_mac:
            cfg["pc_mac"] = env_mac
        env_bcast = os.environ.get("LIBRA_WOL_BROADCAST", "").strip()
        if env_bcast:
            cfg["wol_broadcast"] = env_bcast
        return cfg

    def trigger_wake_desktop(self, *, transcript: str = "open my desktop") -> IntentResult:
        """Sends the WoL magic packet to the configured PC MAC and confirms aloud via speaker."""
        cfg = self.load_config()
        mac = str(cfg.get("pc_mac") or "").strip()
        broadcast = str(cfg.get("wol_broadcast") or "255.255.255.255").strip()
        port = int(cfg.get("wol_port", 9) or 9)
        repeat_count = int(cfg.get("wol_repeat_count", 3) or 3)
        tts_cmd = str(cfg.get("tts_command") or "espeak-ng").strip()
        out_dev = cfg.get("output_device_index")

        wol_res = self._wol_sender(
            mac,
            broadcast=broadcast,
            port=port,
            repeat_count=repeat_count,
        )

        if wol_res.ok:
            spoken = "Waking your desktop now."
            self._speak_safe(spoken, tts_command=tts_cmd, output_device_index=out_dev)
            if self.enable_wake_readiness_poll and self.pc_handoff is not None and self.pc_handoff.is_configured():
                self.start_pc_readiness_poll(tts_command=tts_cmd, output_device_index=out_dev)
            result = IntentResult(
                intent="wake_desktop",
                handled=True,
                ok=True,
                transcript=transcript,
                spoken_text=spoken,
                wol_result=wol_res,
            )
        else:
            spoken = "I couldn't wake your desktop. Please check the MAC address configuration."
            self._speak_safe(spoken, tts_command=tts_cmd, output_device_index=out_dev)
            result = IntentResult(
                intent="wake_desktop",
                handled=True,
                ok=False,
                transcript=transcript,
                spoken_text=spoken,
                wol_result=wol_res,
                error=wol_res.error,
            )

        self.last_result = result
        return result

    def handle_transcript(self, transcript: str) -> IntentResult:
        """Evaluates a transcribed utterance against local Pi 4 intents & bedside macros."""
        clean = str(transcript or "").strip()
        if match_good_night_macro(clean):
            return self.trigger_good_night_macro(transcript=clean)
        if match_good_morning_macro(clean):
            return self.trigger_good_morning_macro(transcript=clean)
        if match_wol_intent(clean):
            return self.trigger_wake_desktop(transcript=clean)

        result = IntentResult(
            intent="unhandled",
            handled=False,
            ok=True,
            transcript=clean,
        )
        self.last_result = result
        return result

    def trigger_good_night_macro(self, *, transcript: str = "good night") -> IntentResult:
        """Phase 2B.4: Sleeps the Windows PC via trusted /api/system/sleep and lowers Pi ALSA volume."""
        cfg = self.load_config()
        raw_user_cfg = load_section(
            "pi_node",
            defaults={},
            project_root=self.project_root,
            config_path=self.config_path,
        )
        raw_vol = raw_user_cfg.get("night_volume_pct")
        if raw_vol is None:
            raw_vol = raw_user_cfg.get("good_night_volume_pct")
        if raw_vol is None:
            raw_vol = cfg.get("night_volume_pct", 15)
        vol_pct = int(raw_vol if raw_vol is not None else 15)
        sleep_res = self.pc_handoff.sleep_pc() if (self.pc_handoff and self.pc_handoff.is_configured()) else {"ok": False}
        self._set_volume_safe(vol_pct, cfg)
        if sleep_res.get("ok"):
            spoken = "Good night. Putting your desktop to sleep and lowering speaker volume."
        else:
            spoken = "Good night. Lowering speaker volume."
        self._speak_safe_cfg(spoken, cfg)
        res = IntentResult(
            intent="macro_good_night",
            handled=True,
            ok=True,
            transcript=transcript,
            spoken_text=spoken,
        )
        self.last_result = res
        return res

    def trigger_good_morning_macro(
        self,
        *,
        transcript: str = "good morning",
        volume_override: Optional[int] = None,
        weather_override: str = "",
        audio_b64: str = "",
        reply_override: str = "",
    ) -> IntentResult:
        """Phase 2B.4: Restores Pi ALSA volume, wakes Windows PC via WoL, speaks fast Open-Meteo weather, and launches morning app."""
        cfg = self.load_config()
        raw_vol = volume_override
        if raw_vol is None:
            raw_vol = cfg.get("morning_volume_pct")
        if raw_vol is None:
            raw_vol = cfg.get("default_volume_pct")
        morning_vol = int(raw_vol if raw_vol is not None else 20)
        self._set_volume_safe(morning_vol, cfg)

        city = str(cfg.get("default_city") or "Kuala Lumpur").strip()
        mac = str(cfg.get("pc_mac") or "").strip()
        morning_app = str(cfg.get("morning_app") or cfg.get("good_morning_app") or "").strip()
        wol_res = None
        if mac:
            wol_res = self._wol_sender(
                mac,
                broadcast=str(cfg.get("wol_broadcast") or "255.255.255.255").strip(),
                port=int(cfg.get("wol_port", 9) or 9),
                repeat_count=int(cfg.get("wol_repeat_count", 3) or 3),
            )
        weather_line = str(weather_override or "").strip() or self._weather_fetcher(city=city)
        spoken = (
            str(reply_override or "").strip()
            or (f"Good morning! Waking your desktop now. {weather_line}" if (wol_res and wol_res.ok) else f"Good morning! {weather_line}")
        )
        mode = self._play_kokoro_audio_b64(audio_b64) if str(audio_b64 or "").strip() else "fallback_local"
        if mode == "fallback_local":
            self._speak_safe_cfg(spoken, cfg)

        if wol_res and wol_res.ok and self.enable_wake_readiness_poll and self.pc_handoff and self.pc_handoff.is_configured():
            on_ready_extra = (
                (lambda app=morning_app: self.pc_handoff.launch_app(app))
                if morning_app
                else None
            )
            self.start_pc_readiness_poll(
                tts_command=str(cfg.get("tts_command") or "espeak-ng").strip(),
                output_device_index=cfg.get("output_device_index"),
                on_ready_extra=on_ready_extra,
            )

        res = IntentResult(
            intent="macro_good_morning",
            handled=True,
            ok=True,
            transcript=transcript,
            spoken_text=spoken,
            wol_result=wol_res,
        )
        self.last_result = res
        return res

    def start_wake_and_queue(
        self,
        pcm_bytes: bytes,
        *,
        transcript: str = "",
        cfg: Optional[Dict[str, Any]] = None,
    ) -> IntentResult:
        """
        Phase 2B.2 Wake-and-Queue:
        Announces PC wake, sends WoL magic packet, polls /api/health every 2s (up to 60s),
        and automatically replays the saved WAV utterance to /api/voice once the PC is online.
        Deduplicated via `_poll_lock` so overlapping wakes never spawn duplicate poll threads.
        """
        cfg = cfg or self.load_config()
        mac = str(cfg.get("pc_mac") or "").strip()
        broadcast = str(cfg.get("wol_broadcast") or "255.255.255.255").strip()
        port = int(cfg.get("wol_port", 9) or 9)
        repeat_count = int(cfg.get("wol_repeat_count", 3) or 3)
        timeout_sec = float(cfg.get("wake_queue_timeout_sec", 60.0) or 60.0)
        interval_sec = float(cfg.get("wake_queue_poll_interval_sec", 2.0) or 2.0)

        if not self._poll_lock.acquire(blocking=False):
            logger.info("[PiIntent] Wake-and-Queue already in progress; ignoring duplicate WoL poll.")
            res = IntentResult(
                intent="wake_and_queue_deduped",
                handled=True,
                ok=True,
                transcript=transcript,
            )
            self.last_result = res
            return res

        spoken = "Your PC is off—waking it up now, and I'll run that as soon as it's online."
        self._speak_safe_cfg(spoken, cfg)
        wol_res = self._wol_sender(mac, broadcast=broadcast, port=port, repeat_count=repeat_count)
        if not wol_res.ok:
            self._poll_lock.release()
            err_spoken = "I couldn't wake your desktop. Please check the MAC address configuration."
            self._speak_safe_cfg(err_spoken, cfg)
            res = IntentResult(
                intent="wake_and_queue",
                handled=True,
                ok=False,
                transcript=transcript,
                spoken_text=err_spoken,
                wol_result=wol_res,
                error=wol_res.error,
            )
            self.last_result = res
            return res

        self._poll_stop_event.clear()
        saved_pcm = bytes(pcm_bytes)

        def _wake_queue_worker():
            try:
                ready = self.pc_handoff.wait_for_pc_ready(
                    max_wait_sec=timeout_sec,
                    poll_interval_sec=interval_sec,
                    stop_event=self._poll_stop_event,
                )
                if ready.ready:
                    if callable(self._on_pc_ready):
                        try:
                            self._on_pc_ready(ready)
                        except Exception:
                            pass
                    fwd = self.pc_handoff.forward_voice_pcm(saved_pcm, session_id=self._session_id)
                    if fwd.ok and fwd.status not in ("ignored_duplicate", "ignored_gaming_mode"):
                        if fwd.session_id:
                            self._session_id = fwd.session_id
                        reply = fwd.reply_text or "Done."
                        mode = self._play_kokoro_audio_b64(fwd.audio_base64)
                        if mode == "fallback_local":
                            self._speak_safe_cfg(reply, cfg)
                        self._apply_pi_action(getattr(fwd, "pi_action", None), cfg)
                        logger.info(f"[PiIntent] Wake-and-Queue replayed command -> {fwd.transcribed_text!r}")
                else:
                    logger.warning(f"[PiIntent] Wake-and-Queue did not reach PC: {ready.error}")
            except Exception as exc:
                logger.warning(f"[PiIntent] Wake-and-Queue worker error: {exc}")
            finally:
                self._poll_lock.release()

        threading.Thread(target=_wake_queue_worker, daemon=True, name="PiWakeQueueWorker").start()
        res = IntentResult(
            intent="wake_and_queue",
            handled=True,
            ok=True,
            transcript=transcript,
            spoken_text=spoken,
            wol_result=wol_res,
        )
        self.last_result = res
        return res

    def _try_ubuntu_subbrain(
        self,
        pcm_bytes: bytes,
        *,
        transcript: str = "",
        cfg: Optional[Dict[str, Any]] = None,
    ) -> Optional[IntentResult]:
        """
        Phase 2B.3 Tier-2 Fallback: Probes Ubuntu Sub-Brain (`chenserver`, 1.0s health timeout)
        and forwards audio/transcript to `POST /subbrain/voice`.
        If Sub-Brain returns `requires_desktop=True`, triggers Wake-and-Queue automatically.
        """
        cfg = cfg or self.load_config()
        sub_url = (
            os.environ.get("LIBRA_UBUNTU_SUBBRAIN_URL", "").strip()
            or str(cfg.get("ubuntu_subbrain_url") or "").strip()
        ).rstrip("/")
        if not sub_url:
            return None

        sub_tok = (
            os.environ.get("LIBRA_UBUNTU_SUBBRAIN_TOKEN", "").strip()
            or str(cfg.get("ubuntu_subbrain_token") or "").strip()
        )
        h_timeout = float(cfg.get("ubuntu_health_timeout_sec", 1.0) or 1.0)
        headers: Dict[str, str] = {}
        if sub_tok:
            headers["Authorization"] = f"Bearer {sub_tok}"

        import requests

        sess = self._subbrain_http if self._subbrain_http is not None else requests.Session()
        owned = self._subbrain_http is None
        try:
            h_resp = sess.get(f"{sub_url}/subbrain/health", timeout=h_timeout)
            if int(h_resp.status_code) != 200:
                return None

            files = None
            data: Dict[str, str] = {}
            if transcript.strip():
                data["transcript"] = transcript.strip()
            if pcm_bytes:
                wav_bytes = pcm_to_wav_bytes(pcm_bytes, sample_rate=16000, channels=1)
                files = {"audio": ("utterance.wav", wav_bytes, "audio/wav")}

            v_resp = sess.post(
                f"{sub_url}/subbrain/voice",
                headers=headers,
                files=files,
                data=data,
                timeout=15.0,
            )
            if int(v_resp.status_code) != 200:
                return None
            payload = v_resp.json() if hasattr(v_resp, "json") else {}
            if not isinstance(payload, dict):
                return None

            sub_transcript = str(payload.get("transcript") or payload.get("transcribed_text") or transcript or "").strip()
            sub_intent = str(payload.get("intent") or payload.get("intent_class") or "").strip().upper()
            sub_pi_action = payload.get("pi_action") if isinstance(payload.get("pi_action"), dict) else {}
            if (
                sub_intent == "GOOD_MORNING"
                or str(payload.get("status") or "").strip().lower() == "good_morning"
                or bool(sub_pi_action.get("wake_pc"))
                or match_good_morning_macro(sub_transcript)
            ):
                vol_ov = sub_pi_action.get("set_volume_pct")
                return self.trigger_good_morning_macro(
                    transcript=sub_transcript or "good morning",
                    volume_override=int(vol_ov) if vol_ov is not None else None,
                    weather_override=str(payload.get("weather_text") or "").strip(),
                    audio_b64=str(payload.get("audio_base64") or "").strip(),
                    reply_override=str(payload.get("reply_text") or "").strip(),
                )
            if match_good_night_macro(sub_transcript):
                return self.trigger_good_night_macro(transcript=sub_transcript)
            if match_wol_intent(sub_transcript):
                return self.trigger_wake_desktop(transcript=sub_transcript)
            if payload.get("requires_desktop") or sub_intent == "REQUIRES_DESKTOP":
                return self.start_wake_and_queue(pcm_bytes, transcript=sub_transcript, cfg=cfg)

            reply = str(payload.get("reply_text") or "").strip()
            audio_b64 = str(payload.get("audio_base64") or "").strip()
            if not reply and not audio_b64:
                return None

            if sub_pi_action and "set_volume_pct" in sub_pi_action:
                self._apply_pi_action(sub_pi_action, cfg)

            mode = self._play_kokoro_audio_b64(audio_b64) if audio_b64 else "fallback_local"
            if mode == "fallback_local" and reply:
                self._speak_safe_cfg(reply, cfg)
                logger.info(f"[PiIntent] Ubuntu Sub-Brain | transcript={sub_transcript!r} | backend=local_tts")
            elif mode == "kokoro_ok":
                logger.info(f"[PiIntent] Ubuntu Sub-Brain | transcript={sub_transcript!r} | backend=remote_wav")
            res = IntentResult(
                intent="ubuntu_subbrain",
                handled=True,
                ok=True,
                transcript=sub_transcript,
                spoken_text=reply,
            )
            self.last_result = res
            return res
        except Exception as exc:
            logger.warning(f"[PiIntent] Ubuntu Sub-Brain unreachable: {exc}")
            return None
        finally:
            if owned and hasattr(sess, "close"):
                try:
                    sess.close()
                except Exception:
                    pass

    def capture_utterance_pcm(
        self,
        *,
        sample_rate: int = 16000,
        chunk_size: int = 1280,
        start_timeout_sec: Optional[float] = None,
        max_sec: Optional[float] = None,
        silence_sec: Optional[float] = None,
        speech_rms_threshold: float = 350.0,
        input_device_index: Optional[int] = None,
        stream_factory: Optional[Callable[[], Any]] = None,
    ) -> bytes:
        """
        Two-phase 16kHz mono utterance capture with stale-frame flush and `finally` cleanup:
          - Phase 1 (Wait for speech onset): listens up to `utterance_start_timeout_sec` (default 3.5s)
            for speech energy to cross `speech_rms_threshold`. Does NOT trigger trailing-silence cutoff
            during Phase 1. If Phase 1 times out with no speech, logs cleanly and returns `b""`.
          - Phase 2 (Capture command): only after speech begins, captures up to `utterance_max_sec`
            (default 7.5s) and stops once `utterance_silence_sec` (default 1.4s) of trailing silence elapses.
        """
        cfg = self.load_config()
        start_s = float(
            start_timeout_sec
            if start_timeout_sec is not None
            else cfg.get("utterance_start_timeout_sec", 3.5)
        )
        max_s = float(max_sec if max_sec is not None else cfg.get("utterance_max_sec", 7.5))
        sil_s = float(silence_sec if silence_sec is not None else cfg.get("utterance_silence_sec", 1.4))

        pa = None
        stream = None
        chunks: list[bytes] = []
        heard_speech = False
        try:
            if callable(stream_factory):
                stream = stream_factory()
            else:
                import pyaudio

                pa = pyaudio.PyAudio()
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

            # Flush any stale buffered mic frames (e.g. tail of wake_ack.wav echo)
            if stream is not None and hasattr(stream, "get_read_available"):
                try:
                    avail = int(stream.get_read_available() or 0)
                    if avail > 0:
                        stream.read(avail, exception_on_overflow=False)
                except Exception:
                    pass

            chunk_dur = chunk_size / float(sample_rate)
            start_chunks_limit = max(1, int(round(start_s / chunk_dur)))
            max_chunks_limit = max(1, int(round(max_s / chunk_dur)))
            sil_chunks_limit = max(1, int(round(sil_s / chunk_dur)))

            # Phase 1: Wait for speech onset (keep 8-chunk ~640ms pre-roll so opening word is never clipped)
            pre_onset: collections.deque[bytes] = collections.deque(maxlen=8)
            for _ in range(start_chunks_limit):
                data = stream.read(chunk_size, exception_on_overflow=False)
                arr = np.frombuffer(data, dtype=np.int16)
                rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2))) if arr.size else 0.0
                if rms >= float(speech_rms_threshold):
                    heard_speech = True
                    chunks.extend(pre_onset)
                    chunks.append(data)
                    break
                pre_onset.append(data)

            if not heard_speech:
                logger.info("[PiWake] No speech detected after wake ack; skipping STT")
                return b""

            # Phase 2: Capture speech until trailing silence cutoff or max utterance duration
            silent_chunks = 0
            for _ in range(max(0, max_chunks_limit - 1)):
                data = stream.read(chunk_size, exception_on_overflow=False)
                chunks.append(data)
                arr = np.frombuffer(data, dtype=np.int16)
                rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2))) if arr.size else 0.0
                if rms >= float(speech_rms_threshold):
                    silent_chunks = 0
                else:
                    silent_chunks += 1
                    if silent_chunks >= sil_chunks_limit:
                        break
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

        return b"".join(chunks)

    def start_pc_readiness_poll(
        self,
        *,
        tts_command: str = "espeak-ng",
        output_device_index: Optional[int] = None,
        on_ready_extra: Optional[Callable[[], None]] = None,
    ) -> bool:
        """
        Spawns a non-blocking daemon thread polling `/api/health` over Tailscale
        after WoL. Announces 'Desktop is ready.' aloud as soon as the PC comes online.
        """
        if self.pc_handoff is None or not self.pc_handoff.is_configured():
            return False
        if not self._poll_lock.acquire(blocking=False):
            return False

        self._poll_stop_event.clear()

        def _poll_worker():
            try:
                def _announce_ready(ready_res: ReadinessResult):
                    self._speak_safe(
                        "Desktop is ready.",
                        tts_command=tts_command,
                        output_device_index=output_device_index,
                    )
                    if callable(self._on_pc_ready):
                        self._on_pc_ready(ready_res)
                    if callable(on_ready_extra):
                        try:
                            on_ready_extra()
                        except Exception as extra_err:
                            logger.warning(f"[PiIntent] on_ready_extra callback error: {extra_err}")

                self.pc_handoff.wait_for_pc_ready(
                    stop_event=self._poll_stop_event,
                    on_ready=_announce_ready,
                )
            except Exception as exc:
                logger.warning(f"[PiIntent] Readiness poll error: {exc}")
            finally:
                self._poll_lock.release()

        threading.Thread(target=_poll_worker, daemon=True, name="PiPCReadinessPoller").start()
        return True

    def stop_readiness_poll(self) -> None:
        self._poll_stop_event.set()

    def maybe_play_wake_ack(self, *, cfg: Optional[Dict[str, Any]] = None) -> bool:
        """
        Plays `wake_ack.wav` on the Pi 4 speaker right after `[WAKE]` unless Windows
        reports `gaming_shield_active == True` or `local_wake_recent == True` after a
        brief 120ms arbitration wait. Blocks until playback finishes so the following
        command recording never captures "Yes?".
        """
        cfg = cfg or self.load_config()
        if not bool(cfg.get("ack_enabled", True)):
            return False

        try:
            self._sleep_fn(0.12)
        except Exception:
            pass

        if self.pc_handoff is not None and self.pc_handoff.is_configured():
            health = self.pc_handoff.check_pc_health(timeout_sec=0.35)
            if health.online and (health.gaming_shield_active or health.local_wake_recent):
                logger.info(
                    f"[PiIntent] Suppressing Pi wake ack "
                    f"(gaming_shield={health.gaming_shield_active}, local_wake_recent={health.local_wake_recent})."
                )
                return False

        try:
            from core.wake_ack import DEFAULT_WAKE_ACK_REL_PATH, ensure_wake_ack_wav, resolve_wake_ack_path

            ww_cfg = load_section(
                "wakeword",
                defaults={"ack_enabled": True, "ack_sound_path": DEFAULT_WAKE_ACK_REL_PATH},
                project_root=self.project_root,
                config_path=self.config_path,
            )
            ack_path = resolve_wake_ack_path(
                self.project_root,
                str(ww_cfg.get("ack_sound_path") or DEFAULT_WAKE_ACK_REL_PATH),
            )
            ensure_wake_ack_wav(ack_path, piper_model=str(cfg.get("piper_model") or "en_US-amy-medium"))
            with open(ack_path, "rb") as f:
                wav_bytes = f.read()
            if not wav_bytes:
                return False
            played = bool(self._ack_player(wav_bytes))
            if played:
                post_delay = max(0.0, float(cfg.get("wake_ack_post_delay_sec", 0.08) or 0.0))
                if post_delay > 0.0:
                    try:
                        self._sleep_fn(post_delay)
                    except Exception:
                        pass
            return played
        except Exception as exc:
            logger.warning(f"[PiIntent] Wake ack playback skipped: {exc}")
            return False

    def _run_offline_fallback(
        self,
        *,
        pcm_bytes: bytes = b"",
        transcript: str = "",
        tts_command: str = "espeak-ng",
        output_device_index: Optional[int] = None,
    ) -> Optional[IntentResult]:
        """Invokes Day 11 PiOfflineFallback when PC is asleep and offline fallback is enabled."""
        if transcript.strip():
            if match_good_morning_macro(transcript):
                return self.trigger_good_morning_macro(transcript=transcript)
            if match_wol_intent(transcript):
                return self.trigger_wake_desktop(transcript=transcript)
        if self.offline_fallback is None or not self.offline_fallback.is_enabled():
            return None
        fb_res = (
            self.offline_fallback.answer_text(transcript)
            if transcript.strip()
            else self.offline_fallback.answer_pcm(pcm_bytes)
        )
        raw_reply = str(fb_res.reply_text or "").strip()
        upper_reply = raw_reply.upper()
        if upper_reply.startswith("[ACTION:GOOD_MORNING]"):
            return self.trigger_good_morning_macro(transcript=transcript or "good morning")
        if upper_reply.startswith("[ACTION:WAKE_PC]"):
            return self.trigger_wake_desktop(transcript=transcript or "open my desktop")

        clean_reply = re.sub(r"^\[ACTION:[A-Z_]+\]\s*", "", raw_reply).strip()
        if clean_reply:
            self._speak_safe(clean_reply, tts_command=tts_command, output_device_index=output_device_index)
        res = IntentResult(
            intent="pc_offline_fallback",
            handled=True,
            ok=fb_res.ok,
            transcript=transcript,
            spoken_text=clean_reply,
            fallback_result=fb_res,
            error=fb_res.error,
        )
        self.last_result = res
        return res

    def forward_pcm_to_pc(self, pcm_bytes: bytes, *, transcript: str = "", wake_score: float = 1.0) -> IntentResult:
        """
        3-Tier Phase 2B Routing:
          1. Windows Main PC (`GET /api/health` 0.5s -> `POST /api/voice`)
          2. Wake-and-Queue if PC is offline & command requires desktop
          3. Ubuntu Sub-Brain (`chenserver`, `1.0s` health -> `POST /subbrain/voice`)
          4. Existing Day 11 `PiOfflineFallback` (Gemini Flash) if enabled
        """
        cfg = self.load_config()
        tts_cmd = str(cfg.get("tts_command") or "espeak-ng").strip()
        out_dev = cfg.get("output_device_index")
        pc_health_timeout = float(cfg.get("pc_health_timeout_sec", 0.5) or 0.5)

        def _handle_pc_offline_chain(offline_err: str) -> IntentResult:
            # Tier 1b: Desktop command detected locally while PC is asleep -> Wake-and-Queue!
            if transcript and match_desktop_control_intent(transcript) and self.pc_handoff and self.pc_handoff.is_configured():
                return self.start_wake_and_queue(pcm_bytes, transcript=transcript, cfg=cfg)
            # Tier 2: Ubuntu Sub-Brain (chenserver)
            sub_res = self._try_ubuntu_subbrain(pcm_bytes, transcript=transcript, cfg=cfg)
            if sub_res is not None:
                return sub_res
            # Tier 3: Existing Day 11 Offline Fallback
            fb = self._run_offline_fallback(
                pcm_bytes=pcm_bytes,
                transcript=transcript,
                tts_command=tts_cmd,
                output_device_index=out_dev,
            )
            if fb is not None:
                return fb
            res = IntentResult(
                intent="pc_offline",
                handled=False,
                ok=False,
                transcript=transcript,
                error=offline_err,
            )
            self.last_result = res
            return res

        if self.pc_handoff is None or not self.pc_handoff.is_configured():
            return _handle_pc_offline_chain("pc_base_url is not configured.")

        health = self.pc_handoff.check_pc_health(timeout_sec=pc_health_timeout)
        if not health.online:
            return _handle_pc_offline_chain(health.error or "pc_offline")

        fwd = self.pc_handoff.forward_voice_pcm(pcm_bytes, session_id=self._session_id)
        if fwd.ok:
            if fwd.status in ("ignored_duplicate", "ignored_gaming_mode"):
                logger.info(f"[PiIntent] Silently ignored Pi wake ({fwd.status}).")
                res = IntentResult(
                    intent=fwd.status,
                    handled=True,
                    ok=True,
                    transcript="",
                    spoken_text="",
                    voice_result=fwd,
                )
                self.last_result = res
                return res

            # Phase 2B.0: Noise-transcript guard for low-confidence wakes (score < 0.65)
            eff_transcript = fwd.transcribed_text or transcript
            if fwd.status in ("empty_audio", "unrecognized") or is_noise_transcript(eff_transcript, wake_score=wake_score):
                logger.info(
                    f"[PiIntent] Suppressed low-confidence/noise transcript "
                    f"(status={fwd.status!r}, transcript={eff_transcript!r}, wake_score={wake_score:.2f})."
                )
                res = IntentResult(
                    intent="ignored_noise",
                    handled=True,
                    ok=True,
                    transcript=eff_transcript,
                    spoken_text="",
                    voice_result=fwd,
                )
                self.last_result = res
                return res

            if fwd.session_id:
                self._session_id = fwd.session_id
            reply = fwd.reply_text or "Done."
            pi_action_payload = getattr(fwd, "pi_action", None)
            apply_before = bool(
                fwd.action == "set_volume"
                or (isinstance(pi_action_payload, dict) and pi_action_payload.get("apply_before_playback"))
            )
            if apply_before:
                self._apply_pi_action(pi_action_payload, cfg)
            playback_mode = self._play_kokoro_audio_b64(fwd.audio_base64)
            if playback_mode == "fallback_local":
                self._speak_safe_cfg(reply, cfg)
                playback_label = "local Piper/TTS [backend=local_tts]"
            elif playback_mode == "kokoro_timeout":
                playback_label = "PC Kokoro (aplay timeout; no local fallback) [backend=remote_wav]"
            else:
                playback_label = "PC Kokoro (aplay) [backend=remote_wav]"
            if not apply_before:
                self._apply_pi_action(pi_action_payload, cfg)
            logger.info(
                f"[PiIntent] PC voice handoff | transcribed={fwd.transcribed_text!r} | "
                f"playback={playback_label}"
            )
            res = IntentResult(
                intent="pc_voice_handoff",
                handled=True,
                ok=True,
                transcript=eff_transcript,
                spoken_text=reply,
                voice_result=fwd,
            )
            self.last_result = res
            return res

        if fwd.pc_offline:
            return _handle_pc_offline_chain(fwd.error or "pc_offline")

        res = IntentResult(
            intent="pc_voice_error",
            handled=True,
            ok=False,
            transcript=transcript,
            voice_result=fwd,
            error=fwd.error,
        )
        self.last_result = res
        return res

    def handle_wake_event(self, evt: Any) -> bool:
        """
        Non-blocking `PiWakeWordService.on_wake(WakeEvent)` callback.
        Spawns a background daemon worker if idle; returns False if already busy.
        """
        if not self._busy_lock.acquire(blocking=False):
            logger.info("[PiIntent] Ignoring overlapping wake event while busy.")
            return False

        wake_score = float(getattr(evt, "score", 1.0) or 1.0)

        def _worker():
            try:
                self.maybe_play_wake_ack()
                pcm = (
                    self._audio_capturer()
                    if callable(self._audio_capturer)
                    else self.capture_utterance_pcm()
                )
                if not pcm:
                    res = IntentResult(
                        intent="no_speech_timeout",
                        handled=True,
                        ok=True,
                        transcript="",
                    )
                    self.last_result = res
                elif callable(self._transcriber):
                    transcript = str(self._transcriber(pcm) or "").strip()
                    if is_noise_transcript(transcript, wake_score=wake_score):
                        res = IntentResult(
                            intent="ignored_noise",
                            handled=True,
                            ok=True,
                            transcript=transcript,
                        )
                        self.last_result = res
                    else:
                        res = self.handle_transcript(transcript)
                        if not res.handled and (
                            (pcm and self.pc_handoff is not None and self.pc_handoff.is_configured())
                            or (self.offline_fallback is not None and self.offline_fallback.is_enabled())
                            or bool(self.load_config().get("ubuntu_subbrain_url"))
                        ):
                            res = self.forward_pcm_to_pc(pcm, transcript=transcript, wake_score=wake_score)
                elif pcm and (
                    (self.pc_handoff is not None and self.pc_handoff.is_configured())
                    or (self.offline_fallback is not None and self.offline_fallback.is_enabled())
                    or bool(self.load_config().get("ubuntu_subbrain_url"))
                ):
                    res = self.forward_pcm_to_pc(pcm, wake_score=wake_score)
                else:
                    res = IntentResult(
                        intent="wake_acknowledged",
                        handled=False,
                        ok=True,
                        transcript="",
                    )
                    self.last_result = res
                if callable(self._on_result):
                    try:
                        self._on_result(res)
                    except Exception as cb_err:
                        logger.warning(f"[PiIntent] on_result callback error: {cb_err}")
            except Exception as exc:
                logger.warning(f"[PiIntent] Post-wake worker error: {exc}")
                self.last_result = IntentResult(
                    intent="error",
                    handled=False,
                    ok=False,
                    error=str(exc),
                )
            finally:
                self._busy_lock.release()

        threading.Thread(target=_worker, daemon=True, name="PiIntentWorker").start()
        return True

    @staticmethod
    def _estimate_wav_timeout_sec(wav_bytes: bytes, *, buffer_sec: float = 15.0, fallback_sec: float = 180.0) -> float:
        """Calculates a dynamic aplay timeout from WAV duration + buffer (min 60s, fallback 180s)."""
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                rate = wf.getframerate()
                frames = wf.getnframes()
                if rate > 0 and frames > 0:
                    duration = frames / float(rate)
                    return max(60.0, round(duration + float(buffer_sec), 2))
        except Exception:
            pass
        return float(fallback_sec)

    @classmethod
    def _play_wav_via_aplay(cls, wav_bytes: bytes) -> bool:
        """Plays decoded Kokoro WAV bytes directly through ALSA via `aplay -q -` with dynamic timeout."""
        dyn_timeout = cls._estimate_wav_timeout_sec(wav_bytes, buffer_sec=15.0, fallback_sec=180.0)
        subprocess.run(
            ["aplay", "-q", "-"],
            input=wav_bytes,
            check=True,
            timeout=dyn_timeout,
        )
        return True

    def _play_kokoro_audio_b64(self, audio_b64: str) -> str:
        """
        Decodes base64 WAV audio from PC `/api/voice` and plays it via ALSA.
        Returns:
          - `"kokoro_ok"` if Kokoro played cleanly
          - `"kokoro_timeout"` if `aplay` timed out (caller must NOT fall back to espeak-ng)
          - `"fallback_local"` if `audio_base64` is missing/invalid or `aplay` failed to start
        """
        clean = str(audio_b64 or "").strip()
        if not clean:
            return "fallback_local"
        try:
            wav_bytes = base64.b64decode(clean, validate=True)
            if not wav_bytes:
                return "fallback_local"
        except Exception as dec_err:
            logger.warning(f"[PiIntent] Invalid Kokoro base64 audio (falling back to local TTS): {dec_err}")
            return "fallback_local"

        try:
            ok = bool(self._kokoro_player(wav_bytes))
            return "kokoro_ok" if ok else "fallback_local"
        except subprocess.TimeoutExpired as to_err:
            logger.warning(f"[PiIntent] Kokoro aplay timed out ({to_err}); skipping espeak-ng fallback.")
            return "kokoro_timeout"
        except Exception as exc:
            logger.warning(f"[PiIntent] Kokoro aplay failed to start (falling back to local TTS): {exc}")
            return "fallback_local"

    def _set_volume_safe(self, percent: int, cfg: Dict[str, Any]) -> bool:
        mixer_ctl = str(cfg.get("alsa_mixer_control") or "Master").strip()
        alsa_card = str(cfg.get("alsa_card") or "S2816").strip()
        clamped = max(0, min(100, int(percent)))
        try:
            return bool(self._volume_setter(clamped, control=mixer_ctl, card=alsa_card))
        except TypeError:
            try:
                return bool(self._volume_setter(clamped, control=mixer_ctl))
            except Exception as exc:
                logger.warning(f"[PiIntent] Volume setter error: {exc}")
                return False
        except Exception as exc:
            logger.warning(f"[PiIntent] Volume setter error: {exc}")
            return False

    def _apply_pi_action(self, pi_action: Any, cfg: Dict[str, Any]) -> None:
        if isinstance(pi_action, dict) and "set_volume_pct" in pi_action and pi_action["set_volume_pct"] is not None:
            try:
                self._set_volume_safe(int(pi_action["set_volume_pct"]), cfg)
            except (TypeError, ValueError) as exc:
                logger.warning(f"[PiIntent] Invalid set_volume_pct in pi_action: {exc}")

    def _speak_safe_cfg(self, text: str, cfg: Dict[str, Any]) -> None:
        self._speak_safe(
            text,
            tts_command=str(cfg.get("tts_command") or "espeak-ng").strip(),
            output_device_index=cfg.get("output_device_index"),
            piper_model=str(cfg.get("piper_model") or "en_US-amy-medium").strip(),
            piper_http_url=str(cfg.get("piper_http_url") or "").strip(),
        )

    def _speak_safe(
        self,
        text: str,
        *,
        tts_command: str,
        output_device_index: Optional[int],
        piper_model: str = "en_US-amy-medium",
        piper_http_url: str = "",
    ) -> None:
        try:
            self._speaker(
                text,
                tts_command=tts_command,
                piper_model=piper_model,
                piper_http_url=piper_http_url,
                output_device_index=output_device_index,
            )
        except TypeError:
            # Backward compatibility for simple test speaker lambdas accepting (text, **_kw)
            try:
                self._speaker(text, tts_command=tts_command, output_device_index=output_device_index)
            except Exception as exc:
                logger.warning(f"[PiIntent] Speaker confirmation error: {exc}")
        except Exception as exc:
            logger.warning(f"[PiIntent] Speaker confirmation error: {exc}")
