"""
Project Libra — Raspberry Pi 4 OpenWakeWord Edge Service (Phase 2, Day 8).

Runs `Hey_Libra.onnx` (+ `Hey_Libra_verifier.pkl` speaker voice lock when present)
continuously on the Raspberry Pi 4 as a systemd service:
  - 16kHz mono 1280-sample framing with software AGC via `WakeWordBooster`
  - Cooldown gating so a single utterance never double-fires
  - Clean SIGTERM/SIGINT shutdown with guaranteed PyAudio stream cleanup in `finally`
  - Pluggable `on_wake(WakeEvent)` hook ready for Day 9 (WoL), Day 10 (PC handoff),
    and Day 11 (Offline Fallback)
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

import numpy as np

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.wakeword_booster import WakeWordBooster
from core.wakeword_loader import WakeWordLoadResult, load_openwakeword_model

logger = logging.getLogger("libra.pi_wakeword")


@dataclass(frozen=True)
class WakeEvent:
    model_name: str
    score: float
    threshold: float
    voice_lock_active: bool
    timestamp: float
    preroll_samples: int


class PiWakeWordService:
    """Headless openWakeWord + Voice-Lock listener designed for Raspberry Pi 4 systemd."""

    def __init__(
        self,
        *,
        project_root: str = PROJECT_ROOT,
        config_path: str = "config.json",
        sample_rate: int = 16000,
        chunk_size: int = 1280,
        cooldown_sec: float = 2.5,
        input_device_index: Optional[int] = None,
        on_wake: Optional[Callable[[WakeEvent], None]] = None,
        model_cls: Optional[Callable[..., Any]] = None,
        detection_threshold: Optional[float] = None,
    ):
        self.project_root = project_root
        self.config_path = config_path
        self.sample_rate = int(sample_rate)
        self.chunk_size = int(chunk_size)
        self.cooldown_sec = float(cooldown_sec)
        self.input_device_index = input_device_index
        self.on_wake = on_wake
        self._model_cls = model_cls
        self._threshold_override = detection_threshold

        self._stop_event = threading.Event()
        self._last_trigger_ts: float = 0.0
        self._load_result: Optional[WakeWordLoadResult] = None
        self.booster = WakeWordBooster(
            sample_rate=self.sample_rate,
            target_frame_size=1280,
            default_threshold=float(detection_threshold if detection_threshold is not None else 0.50),
        )
        self.stats: Dict[str, Any] = {
            "frames_processed": 0,
            "triggers": 0,
            "voice_lock_active": False,
            "status_label": "UNINITIALIZED",
        }

    def load_model(self) -> WakeWordLoadResult:
        from core.config_manager import load_section

        res = load_openwakeword_model(
            project_root=self.project_root,
            config_path=self.config_path,
            include_stop=False,
            model_cls=self._model_cls,
        )
        self._load_result = res
        pi_cfg = load_section(
            "pi_node",
            defaults={"wakeword_threshold": res.detection_threshold},
            project_root=self.project_root,
            config_path=self.config_path,
        )
        eff_thresh = (
            float(self._threshold_override)
            if self._threshold_override is not None
            else float(pi_cfg.get("wakeword_threshold") or res.detection_threshold)
        )
        self.booster.default_threshold = eff_thresh
        self.stats["voice_lock_active"] = bool(res.voice_lock_active)
        self.stats["status_label"] = res.status_label
        if res.model is not None and not res.voice_lock_active:
            logger.info(
                "[PiWakeWord] Voice Lock is inactive (voice_lock=False). "
                "To lock wake-word detection to your voice and prevent speaker/friend triggers, run: "
                "python scripts/train_voice_verifier.py --record-positive 6 --record-negative 6 "
                "and copy assets/wakewords/Hey_Libra_verifier.pkl to this Pi 4."
            )
        return res

    def process_pcm_chunk(self, pcm_bytes: bytes, *, now_ts: Optional[float] = None) -> Optional[WakeEvent]:
        """
        Feeds raw 16kHz int16 PCM bytes through AGC framing + openWakeWord prediction.
        Returns a `WakeEvent` when triggered (respecting cooldown), else `None`.
        """
        if self._load_result is None or self._load_result.model is None:
            return None

        frames = self.booster.process_chunk(pcm_bytes, apply_agc=True)
        triggered_event: Optional[WakeEvent] = None
        ts = time.monotonic() if now_ts is None else float(now_ts)

        for frame in frames:
            self.stats["frames_processed"] += 1
            preds = self._load_result.model.predict(frame)
            if not isinstance(preds, dict):
                continue

            for mdl_name, raw_score in preds.items():
                score = float(raw_score or 0.0)
                if score < self.booster.default_threshold:
                    continue
                if self._last_trigger_ts > 0.0 and (ts - self._last_trigger_ts) < self.cooldown_sec:
                    continue

                self._last_trigger_ts = ts
                self.stats["triggers"] += 1
                preroll = self.booster.get_preroll_audio()
                evt = WakeEvent(
                    model_name=str(mdl_name),
                    score=round(score, 4),
                    threshold=round(self.booster.default_threshold, 4),
                    voice_lock_active=bool(self._load_result.voice_lock_active),
                    timestamp=time.time(),
                    preroll_samples=int(len(preroll)),
                )
                triggered_event = evt
                if callable(self.on_wake):
                    try:
                        self.on_wake(evt)
                    except Exception as cb_err:
                        logger.warning(f"[PiWakeWord] on_wake callback error: {cb_err}")
                break

        return triggered_event

    def apply_startup_volume(self, *, volume_setter: Optional[Callable[..., bool]] = None) -> bool:
        """Applies `pi_node.default_volume_pct` (default 20%) to the S2816 speaker on startup."""
        from core.config_manager import load_section
        from pi_node.wol import set_alsa_volume

        pi_cfg = load_section(
            "pi_node",
            defaults={
                "default_volume_pct": 20,
                "alsa_mixer_control": "Master",
                "alsa_card": "S2816",
            },
            project_root=self.project_root,
            config_path=self.config_path,
        )
        raw_vol = pi_cfg.get("default_volume_pct")
        vol_pct = max(0, min(100, int(raw_vol if raw_vol is not None else 20)))
        mixer_ctl = str(pi_cfg.get("alsa_mixer_control") or "Master").strip()
        alsa_card = str(pi_cfg.get("alsa_card") or "S2816").strip()
        setter = volume_setter or set_alsa_volume
        try:
            ok = bool(setter(vol_pct, control=mixer_ctl, card=alsa_card))
            logger.info(f"[PiWakeWord] Applied startup speaker volume={vol_pct}% (card={alsa_card}, ok={ok})")
            return ok
        except Exception as exc:
            logger.warning(f"[PiWakeWord] Failed to apply startup speaker volume={vol_pct}%: {exc}")
            return False

    def stop(self):
        """Signals the audio loop to exit cleanly."""
        self._stop_event.set()

    def run_forever(self) -> int:
        """Opens the microphone stream and runs until `stop()` / SIGTERM / SIGINT."""
        self.apply_startup_volume()
        res = self.load_model()
        if res.model is None:
            logger.error(f"[PiWakeWord] Failed to load wake-word model: {res.error}")
            return 1

        logger.info(
            f"[PiWakeWord] Online: {res.status_label} "
            f"(threshold={self.booster.default_threshold:.2f}, cooldown={self.cooldown_sec:.1f}s)"
        )

        import pyaudio

        pa = pyaudio.PyAudio()
        stream = None
        try:
            kwargs: Dict[str, Any] = {
                "format": pyaudio.paInt16,
                "channels": 1,
                "rate": self.sample_rate,
                "input": True,
                "frames_per_buffer": self.chunk_size,
            }
            if self.input_device_index is not None:
                kwargs["input_device_index"] = int(self.input_device_index)

            stream = pa.open(**kwargs)
            while not self._stop_event.is_set():
                try:
                    data = stream.read(self.chunk_size, exception_on_overflow=False)
                except OSError as io_err:
                    logger.warning(f"[PiWakeWord] Audio read warning: {io_err}")
                    time.sleep(0.05)
                    continue
                self.process_pcm_chunk(data)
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
            logger.info("[PiWakeWord] Stopped cleanly.")
        return 0


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="Project Libra Raspberry Pi 4 Wake-Word Service")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--input-device", type=int, default=None)
    parser.add_argument("--threshold", type=float, default=None)
    parser.add_argument("--cooldown", type=float, default=2.5)
    parser.add_argument("--self-test", action="store_true", help="Verify model + voice-lock load and exit")
    parser.add_argument("--test-wol", action="store_true", help="Send a Wake-on-LAN packet to configured pc_mac and confirm aloud")
    parser.add_argument("--check-pc", action="store_true", help="Check Main PC /api/health over Tailscale and exit")
    parser.add_argument("--test-offline", default="", help="Test Pi 4 offline fallback Q&A with a sample question and exit")
    args = parser.parse_args(argv)

    from pi_node.intent_handler import PiLocalIntentHandler

    intent_handler = PiLocalIntentHandler(
        project_root=PROJECT_ROOT,
        config_path=args.config,
    )

    if args.test_offline:
        fb_res = intent_handler.offline_fallback.answer_text(args.test_offline)
        logger.info(f"[TestOffline ok={fb_res.ok} quota={fb_res.quota_exhausted}] {fb_res.reply_text}")
        return 0 if fb_res.ok else 1

    if args.check_pc:
        h = intent_handler.pc_handoff.check_pc_health()
        if h.online:
            logger.info(f"[CheckPC OK] Desktop online (version={h.version}, latency={h.latency_ms}ms)")
            return 0
        logger.warning(f"[CheckPC OFFLINE] {h.error}")
        return 1

    if args.test_wol:
        wol_intent_res = intent_handler.trigger_wake_desktop()
        if wol_intent_res.ok:
            logger.info(f"[TestWoL OK] {wol_intent_res.spoken_text} ({wol_intent_res.wol_result})")
            return 0
        logger.error(f"[TestWoL FAILED] {wol_intent_res.error}")
        return 1

    def _on_wake(evt: WakeEvent):
        logger.info(
            f"[WAKE] model={evt.model_name} score={evt.score:.3f} "
            f"voice_lock={evt.voice_lock_active} preroll_samples={evt.preroll_samples}"
        )
        intent_handler.handle_wake_event(evt)

    svc = PiWakeWordService(
        project_root=PROJECT_ROOT,
        config_path=args.config,
        input_device_index=args.input_device,
        detection_threshold=args.threshold,
        cooldown_sec=args.cooldown,
        on_wake=_on_wake,
    )

    if args.self_test:
        res = svc.load_model()
        if res.model is None:
            logger.error(f"[SelfTest FAILED] {res.error}")
            return 1
        logger.info(f"[SelfTest OK] {res.status_label} (voice_lock={res.voice_lock_active})")
        return 0

    def _handle_sig(_signum, _frame):
        svc.stop()

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    return svc.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
