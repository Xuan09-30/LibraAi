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
import io
import logging
import os
import re
import subprocess
import threading
import wave
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

import numpy as np

from core.config_manager import load_section
from pi_node.offline_fallback import OfflineFallbackResult, PiOfflineFallback
from pi_node.pc_handoff import PiPCHandoffClient, ReadinessResult, VoiceForwardResult
from pi_node.wol import WolResult, send_wol_packet, speak_local

logger = logging.getLogger("libra.pi_intent")

DEFAULT_PI_NODE_CONFIG: Dict[str, Any] = {
    "pc_mac": "",
    "wol_broadcast": "255.255.255.255",
    "wol_port": 9,
    "wol_repeat_count": 3,
    "utterance_max_sec": 4.5,
    "utterance_silence_sec": 0.9,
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
        """Evaluates a transcribed utterance against local Pi 4 intents."""
        clean = str(transcript or "").strip()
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

    def capture_utterance_pcm(
        self,
        *,
        sample_rate: int = 16000,
        chunk_size: int = 1280,
        max_sec: Optional[float] = None,
        silence_sec: Optional[float] = None,
        input_device_index: Optional[int] = None,
    ) -> bytes:
        """Captures a short bounded 16kHz mono utterance with RMS silence cutoff and `finally` cleanup."""
        cfg = self.load_config()
        max_s = float(max_sec if max_sec is not None else cfg.get("utterance_max_sec", 4.5))
        sil_s = float(silence_sec if silence_sec is not None else cfg.get("utterance_silence_sec", 0.9))

        import pyaudio

        pa = pyaudio.PyAudio()
        stream = None
        chunks = []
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
            chunk_dur = chunk_size / float(sample_rate)
            max_chunks = max(1, int(round(max_s / chunk_dur)))
            sil_chunks_limit = max(1, int(round(sil_s / chunk_dur)))
            heard_speech = False
            silent_chunks = 0

            for _ in range(max_chunks):
                data = stream.read(chunk_size, exception_on_overflow=False)
                chunks.append(data)
                arr = np.frombuffer(data, dtype=np.int16)
                rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2))) if arr.size else 0.0
                if rms >= 350.0:
                    heard_speech = True
                    silent_chunks = 0
                elif heard_speech:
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

    def _run_offline_fallback(
        self,
        *,
        pcm_bytes: bytes = b"",
        transcript: str = "",
        tts_command: str = "espeak-ng",
        output_device_index: Optional[int] = None,
    ) -> Optional[IntentResult]:
        """Invokes Day 11 PiOfflineFallback when PC is asleep and offline fallback is enabled."""
        if self.offline_fallback is None or not self.offline_fallback.is_enabled():
            return None
        fb_res = (
            self.offline_fallback.answer_text(transcript)
            if transcript.strip()
            else self.offline_fallback.answer_pcm(pcm_bytes)
        )
        if fb_res.reply_text:
            self._speak_safe(fb_res.reply_text, tts_command=tts_command, output_device_index=output_device_index)
        res = IntentResult(
            intent="pc_offline_fallback",
            handled=True,
            ok=fb_res.ok,
            transcript=transcript,
            spoken_text=fb_res.reply_text,
            fallback_result=fb_res,
            error=fb_res.error,
        )
        self.last_result = res
        return res

    def forward_pcm_to_pc(self, pcm_bytes: bytes, *, transcript: str = "") -> IntentResult:
        """
        Checks PC health over Tailscale and forwards `pcm_bytes` to `POST /api/voice`
        when the PC is awake. When the PC is asleep, delegates to Day 11 PiOfflineFallback
        if enabled, otherwise returns `intent='pc_offline', handled=False`.
        """
        cfg = self.load_config()
        tts_cmd = str(cfg.get("tts_command") or "espeak-ng").strip()
        out_dev = cfg.get("output_device_index")

        if self.pc_handoff is None or not self.pc_handoff.is_configured():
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
                error="pc_base_url is not configured.",
            )
            self.last_result = res
            return res

        health = self.pc_handoff.check_pc_health()
        if not health.online:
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
                error=health.error or "pc_offline",
            )
            self.last_result = res
            return res

        fwd = self.pc_handoff.forward_voice_pcm(pcm_bytes, session_id=self._session_id)
        if fwd.ok:
            if fwd.status == "ignored_duplicate":
                logger.info("[PiIntent] Ignored duplicate wake (Windows PC is actively handling this turn).")
                res = IntentResult(
                    intent="ignored_duplicate",
                    handled=True,
                    ok=True,
                    transcript="",
                    spoken_text="",
                    voice_result=fwd,
                )
                self.last_result = res
                return res
            if fwd.session_id:
                self._session_id = fwd.session_id
            reply = fwd.reply_text or "Done."
            playback_mode = self._play_kokoro_audio_b64(fwd.audio_base64)
            if playback_mode == "fallback_local":
                self._speak_safe(reply, tts_command=tts_cmd, output_device_index=out_dev)
                playback_label = "local espeak-ng"
            elif playback_mode == "kokoro_timeout":
                playback_label = "PC Kokoro (aplay timeout; no espeak-ng fallback)"
            else:
                playback_label = "PC Kokoro (aplay)"
            logger.info(
                f"[PiIntent] PC voice handoff | transcribed={fwd.transcribed_text!r} | "
                f"playback={playback_label}"
            )
            res = IntentResult(
                intent="pc_voice_handoff",
                handled=True,
                ok=True,
                transcript=fwd.transcribed_text or transcript,
                spoken_text=reply,
                voice_result=fwd,
            )
            self.last_result = res
            return res

        if fwd.pc_offline:
            fb = self._run_offline_fallback(
                pcm_bytes=pcm_bytes,
                transcript=transcript,
                tts_command=tts_cmd,
                output_device_index=out_dev,
            )
            if fb is not None:
                return fb

        res = IntentResult(
            intent="pc_offline" if fwd.pc_offline else "pc_voice_error",
            handled=not fwd.pc_offline,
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

        def _worker():
            try:
                pcm = (
                    self._audio_capturer()
                    if callable(self._audio_capturer)
                    else self.capture_utterance_pcm()
                )
                if callable(self._transcriber):
                    transcript = str(self._transcriber(pcm) or "").strip()
                    res = self.handle_transcript(transcript)
                    if not res.handled and (
                        (pcm and self.pc_handoff is not None and self.pc_handoff.is_configured())
                        or (self.offline_fallback is not None and self.offline_fallback.is_enabled())
                    ):
                        res = self.forward_pcm_to_pc(pcm, transcript=transcript)
                elif pcm and (
                    (self.pc_handoff is not None and self.pc_handoff.is_configured())
                    or (self.offline_fallback is not None and self.offline_fallback.is_enabled())
                ):
                    res = self.forward_pcm_to_pc(pcm)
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

    def _speak_safe(self, text: str, *, tts_command: str, output_device_index: Optional[int]) -> None:
        try:
            self._speaker(
                text,
                tts_command=tts_command,
                output_device_index=output_device_index,
            )
        except Exception as exc:
            logger.warning(f"[PiIntent] Speaker confirmation error: {exc}")
