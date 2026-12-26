"""
Project Libra — Raspberry Pi 4 -> Main PC Handoff & Readiness Poller (Phase 2, Day 10).

Connects the Raspberry Pi 4 Voice Edge Node to the Main PC's Libra Web Server
over Tailscale:
  1. Polls `GET /api/health` after Wake-on-LAN until the PC is online and announces
     "Desktop is ready." via the Pi 4 speaker.
  2. Forwards post-wake voice utterances (16kHz mono WAV) to `POST /api/voice`
     while the PC is awake so the Main PC's RTX 5060 Ti handles Whisper STT + Ollama.
  3. Fails closed cleanly on offline/timeout/auth errors (never logs bearer tokens),
     exposing `pc_offline=True` for Day 11 Offline Fallback.
"""

from __future__ import annotations

import io
import logging
import os
import threading
import time
import wave
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

import requests

from core.config_manager import load_section

logger = logging.getLogger("libra.pi_handoff")


def pcm_to_wav_bytes(pcm_bytes: bytes, *, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wraps raw 16-bit signed PCM bytes into an in-memory WAV container (zero disk writes)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(int(channels))
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


@dataclass(frozen=True)
class HealthStatus:
    online: bool
    status_code: int = 0
    version: str = ""
    latency_ms: float = 0.0
    gaming_shield_active: bool = False
    local_wake_recent: bool = False
    error: str = ""


@dataclass(frozen=True)
class ReadinessResult:
    ready: bool
    attempts: int
    elapsed_sec: float
    timed_out: bool = False
    cancelled: bool = False
    version: str = ""
    error: str = ""


@dataclass(frozen=True)
class VoiceForwardResult:
    ok: bool
    status_code: int = 0
    status: str = ""
    transcribed_text: str = ""
    reply_text: str = ""
    action: str = ""
    session_id: str = ""
    audio_base64: str = ""
    tts_unavailable: bool = False
    pc_offline: bool = False
    error: str = ""
    pi_action: Dict[str, Any] = field(default_factory=dict)


class PiPCHandoffClient:
    """HTTP handoff client from Raspberry Pi 4 to Main PC Libra server over Tailscale."""

    def __init__(
        self,
        *,
        project_root: str = "",
        config_path: str = "config.json",
        pc_base_url: Optional[str] = None,
        pc_access_token: Optional[str] = None,
        health_timeout_sec: float = 0.5,
        wake_poll_timeout_sec: float = 60.0,
        wake_poll_interval_sec: float = 2.0,
        voice_timeout_sec: float = 45.0,
        http_client: Optional[Any] = None,
    ):
        self.project_root = project_root
        self.config_path = config_path
        self._url_override = pc_base_url
        self._token_override = pc_access_token
        self.health_timeout_sec = float(health_timeout_sec)
        self.wake_poll_timeout_sec = float(wake_poll_timeout_sec)
        self.wake_poll_interval_sec = float(wake_poll_interval_sec)
        self.voice_timeout_sec = float(voice_timeout_sec)
        self._http = http_client

    def _resolve_config(self) -> Dict[str, Any]:
        cfg: Dict[str, Any] = {}
        if self.project_root:
            try:
                cfg = load_section(
                    "pi_node",
                    defaults={},
                    project_root=self.project_root,
                    config_path=self.config_path,
                )
            except Exception:
                cfg = {}
        base_url = (
            self._url_override
            if self._url_override is not None
            else (os.environ.get("LIBRA_PC_BASE_URL", "").strip() or str(cfg.get("pc_base_url") or "").strip())
        ).rstrip("/")
        token = (
            self._token_override
            if self._token_override is not None
            else (os.environ.get("LIBRA_PC_TOKEN", "").strip() or str(cfg.get("pc_access_token") or "").strip())
        )
        return {
            "pc_base_url": base_url,
            "pc_access_token": token,
            "pc_health_timeout_sec": float(cfg.get("pc_health_timeout_sec") or self.health_timeout_sec),
            "pc_wake_poll_timeout_sec": float(cfg.get("pc_wake_poll_timeout_sec") or self.wake_poll_timeout_sec),
            "pc_wake_poll_interval_sec": float(cfg.get("pc_wake_poll_interval_sec") or self.wake_poll_interval_sec),
            "pc_voice_timeout_sec": float(cfg.get("pc_voice_timeout_sec") or self.voice_timeout_sec),
        }

    def is_configured(self) -> bool:
        return bool(self._resolve_config()["pc_base_url"])

    def _get_session(self):
        if self._http is not None:
            return self._http, False
        return requests.Session(), True

    def check_pc_health(self, *, timeout_sec: Optional[float] = None) -> HealthStatus:
        """Probes `GET {pc_base_url}/api/health` with a short timeout; fails closed on any error."""
        cfg = self._resolve_config()
        base_url = cfg["pc_base_url"]
        if not base_url:
            return HealthStatus(online=False, error="pc_base_url is not configured.")

        t_out = float(timeout_sec if timeout_sec is not None else cfg["pc_health_timeout_sec"])
        url = f"{base_url}/api/health"
        sess, owned = self._get_session()
        t0 = time.perf_counter()
        try:
            resp = sess.get(url, timeout=t_out)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if resp.status_code != 200:
                return HealthStatus(
                    online=False,
                    status_code=int(resp.status_code),
                    latency_ms=latency_ms,
                    error=f"HTTP {resp.status_code}",
                )
            data = resp.json() if hasattr(resp, "json") else {}
            if isinstance(data, dict) and str(data.get("status", "")).lower() == "ok":
                return HealthStatus(
                    online=True,
                    status_code=200,
                    version=str(data.get("version") or ""),
                    latency_ms=latency_ms,
                    gaming_shield_active=bool(data.get("gaming_shield_active", False)),
                    local_wake_recent=bool(data.get("local_wake_recent", False)),
                )
            return HealthStatus(
                online=False,
                status_code=200,
                latency_ms=latency_ms,
                error="Unexpected health payload",
            )
        except Exception as exc:
            return HealthStatus(online=False, error=str(exc))
        finally:
            if owned and hasattr(sess, "close"):
                try:
                    sess.close()
                except Exception:
                    pass

    def wait_for_pc_ready(
        self,
        *,
        max_wait_sec: Optional[float] = None,
        poll_interval_sec: Optional[float] = None,
        stop_event: Optional[threading.Event] = None,
        on_ready: Optional[Callable[[ReadinessResult], None]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> ReadinessResult:
        """
        Polls `GET /api/health` over Tailscale after WoL until the Main PC is ready
        or `max_wait_sec` elapses. Supports immediate cancellation via `stop_event`.
        """
        cfg = self._resolve_config()
        if not cfg["pc_base_url"]:
            return ReadinessResult(
                ready=False,
                attempts=0,
                elapsed_sec=0.0,
                error="pc_base_url is not configured.",
            )

        max_wait = max(0.5, float(max_wait_sec if max_wait_sec is not None else cfg["pc_wake_poll_timeout_sec"]))
        interval = max(0.05, float(poll_interval_sec if poll_interval_sec is not None else cfg["pc_wake_poll_interval_sec"]))

        t0 = time.monotonic()
        attempts = 0
        last_err = ""

        while True:
            if stop_event is not None and stop_event.is_set():
                return ReadinessResult(
                    ready=False,
                    attempts=attempts,
                    elapsed_sec=round(time.monotonic() - t0, 2),
                    cancelled=True,
                    error="Polling cancelled.",
                )

            attempts += 1
            health = self.check_pc_health()
            if health.online:
                res = ReadinessResult(
                    ready=True,
                    attempts=attempts,
                    elapsed_sec=round(time.monotonic() - t0, 2),
                    version=health.version,
                )
                if callable(on_ready):
                    try:
                        on_ready(res)
                    except Exception as cb_err:
                        logger.warning(f"[PiHandoff] on_ready callback error: {cb_err}")
                return res

            last_err = health.error
            elapsed = time.monotonic() - t0
            if elapsed >= max_wait:
                return ReadinessResult(
                    ready=False,
                    attempts=attempts,
                    elapsed_sec=round(elapsed, 2),
                    timed_out=True,
                    error=last_err or "Timed out waiting for desktop.",
                )

            remaining = max_wait - elapsed
            sleep_for = min(interval, max(0.01, remaining))
            if stop_event is not None:
                if stop_event.wait(timeout=sleep_for):
                    return ReadinessResult(
                        ready=False,
                        attempts=attempts,
                        elapsed_sec=round(time.monotonic() - t0, 2),
                        cancelled=True,
                        error="Polling cancelled.",
                    )
            else:
                sleep_fn(sleep_for)

    def forward_voice_pcm(
        self,
        pcm_bytes: bytes,
        *,
        session_id: Optional[str] = None,
        sample_rate: int = 16000,
        timeout_sec: Optional[float] = None,
    ) -> VoiceForwardResult:
        """
        Wraps raw 16kHz mono PCM bytes as WAV and forwards them to `{pc_base_url}/api/voice`.
        Never logs the bearer token. Marks `pc_offline=True` on connection/timeout failures.
        """
        if not pcm_bytes:
            return VoiceForwardResult(ok=False, error="Empty audio buffer.")

        cfg = self._resolve_config()
        base_url = cfg["pc_base_url"]
        token = cfg["pc_access_token"]
        if not base_url:
            return VoiceForwardResult(ok=False, pc_offline=True, error="pc_base_url is not configured.")

        wav_bytes = pcm_to_wav_bytes(pcm_bytes, sample_rate=sample_rate, channels=1)
        url = f"{base_url}/api/voice"
        headers: Dict[str, str] = {"X-Libra-Client": "pi_node"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        form_data: Dict[str, str] = {"client_scope": "remote_host"}
        if session_id:
            form_data["session_id"] = str(session_id)

        t_out = float(timeout_sec if timeout_sec is not None else cfg["pc_voice_timeout_sec"])
        sess, owned = self._get_session()
        try:
            resp = sess.post(
                url,
                headers=headers,
                files={"audio": ("utterance.wav", wav_bytes, "audio/wav")},
                data=form_data,
                timeout=t_out,
            )
            code = int(resp.status_code)
            if code in (401, 403):
                return VoiceForwardResult(
                    ok=False,
                    status_code=code,
                    pc_offline=False,
                    error="Authentication failed with Main PC (check pi_node.pc_access_token).",
                )
            if code != 200:
                return VoiceForwardResult(
                    ok=False,
                    status_code=code,
                    pc_offline=(code >= 502),
                    error=f"Main PC /api/voice returned HTTP {code}.",
                )

            payload = resp.json() if hasattr(resp, "json") else {}
            if not isinstance(payload, dict):
                return VoiceForwardResult(ok=False, status_code=200, error="Invalid JSON from /api/voice.")

            raw_pi_action = payload.get("pi_action")
            pi_action = dict(raw_pi_action) if isinstance(raw_pi_action, dict) else {}

            return VoiceForwardResult(
                ok=True,
                status_code=200,
                status=str(payload.get("status") or "success").strip(),
                transcribed_text=str(payload.get("transcribed_text") or "").strip(),
                reply_text=str(payload.get("reply_text") or payload.get("voice_response") or "").strip(),
                action=str(payload.get("action") or ""),
                session_id=str(payload.get("session_id") or session_id or ""),
                audio_base64=str(payload.get("audio_base64") or "").strip(),
                tts_unavailable=bool(payload.get("tts_unavailable", False)),
                pi_action=pi_action,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as net_err:
            return VoiceForwardResult(
                ok=False,
                pc_offline=True,
                error=f"Main PC unreachable: {net_err}",
            )
        except Exception as exc:
            return VoiceForwardResult(ok=False, error=str(exc))
        finally:
            if owned and hasattr(sess, "close"):
                try:
                    sess.close()
                except Exception:
                    pass

    def sleep_pc(self, *, timeout_sec: float = 5.0) -> Dict[str, Any]:
        """Calls trusted Pi 4-only `POST /api/system/sleep` on the Windows Main PC."""
        cfg = self._resolve_config()
        base_url = cfg["pc_base_url"]
        token = cfg["pc_access_token"]
        if not base_url:
            return {"ok": False, "error": "pc_base_url is not configured."}

        headers: Dict[str, str] = {"X-Libra-Client": "pi_node"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        sess, owned = self._get_session()
        try:
            resp = sess.post(f"{base_url}/api/system/sleep", headers=headers, timeout=float(timeout_sec))
            if int(resp.status_code) == 200:
                data = resp.json() if hasattr(resp, "json") else {}
                return {"ok": True, "status": data.get("status", "sleeping"), "message": data.get("message", "")}
            return {"ok": False, "status_code": int(resp.status_code), "error": f"HTTP {resp.status_code}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            if owned and hasattr(sess, "close"):
                try:
                    sess.close()
                except Exception:
                    pass

    def launch_app(self, app_name: str, *, dry_run: bool = False, timeout_sec: float = 5.0) -> Dict[str, Any]:
        """Calls trusted Pi 4-only `POST /api/apps/launch` on the Windows Main PC."""
        clean_app = str(app_name or "").strip()
        if not clean_app:
            return {"ok": False, "error": "app_name is empty."}

        cfg = self._resolve_config()
        base_url = cfg["pc_base_url"]
        token = cfg["pc_access_token"]
        if not base_url:
            return {"ok": False, "error": "pc_base_url is not configured."}

        headers: Dict[str, str] = {"X-Libra-Client": "pi_node"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        sess, owned = self._get_session()
        try:
            resp = sess.post(
                f"{base_url}/api/apps/launch",
                headers=headers,
                json={"app": clean_app, "dry_run": bool(dry_run)},
                timeout=float(timeout_sec),
            )
            code = int(resp.status_code)
            data = resp.json() if hasattr(resp, "json") else {}
            if not isinstance(data, dict):
                data = {}
            if code == 200 and data.get("ok") is True:
                return {
                    "ok": True,
                    "status": data.get("status", "launched"),
                    "app": data.get("app", clean_app),
                    "message": data.get("message", ""),
                }
            return {
                "ok": False,
                "status_code": code,
                "status": data.get("status", "error"),
                "app": clean_app,
                "message": data.get("message", ""),
                "error": data.get("detail") or data.get("message") or f"HTTP {code}",
            }
        except Exception as exc:
            return {"ok": False, "app": clean_app, "error": str(exc)}
        finally:
            if owned and hasattr(sess, "close"):
                try:
                    sess.close()
                except Exception:
                    pass


def fetch_fast_weather(
    city: str = "Kuala Lumpur",
    *,
    latitude: float = 3.1390,
    longitude: float = 101.6869,
    timeout_sec: float = 3.0,
    http_client: Optional[Any] = None,
) -> str:
    """
    Fast-path Open-Meteo weather summary (<2s, no web search) for Kuala Lumpur or configured city.
    Returns a crisp 1-2 sentence spoken summary including temperature and next-6h rain probability.
    """
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={latitude}&longitude={longitude}"
        "&current=temperature_2m,weather_code"
        "&hourly=precipitation_probability"
        "&forecast_days=1&timezone=auto"
    )
    sess = http_client if http_client is not None else requests.Session()
    owned = http_client is None
    try:
        resp = sess.get(url, timeout=float(timeout_sec))
        if int(resp.status_code) != 200:
            return f"I couldn't fetch the latest weather for {city} right now."
        data = resp.json() if hasattr(resp, "json") else {}
        cur = data.get("current", {}) if isinstance(data, dict) else {}
        temp = cur.get("temperature_2m")
        wcode = int(cur.get("weather_code", 0) or 0)
        hourly_probs = (data.get("hourly") or {}).get("precipitation_probability") or []
        rain_max = max((int(p or 0) for p in hourly_probs[:6]), default=0)

        cond = "clear"
        if wcode in (1, 2, 3):
            cond = "partly cloudy"
        elif wcode in (45, 48):
            cond = "foggy"
        elif 51 <= wcode <= 67 or 80 <= wcode <= 82:
            cond = "rainy"
        elif wcode >= 95:
            cond = "stormy"

        temp_str = f"{round(float(temp))} degrees Celsius" if temp is not None else "mild"
        if rain_max >= 50:
            rain_str = f"There is a {rain_max} percent chance of rain in the next few hours."
        elif rain_max >= 20:
            rain_str = f"Rain chance is around {rain_max} percent."
        else:
            rain_str = "Rain looks unlikely in the next few hours."
        return f"In {city}, it is currently {temp_str} and {cond}. {rain_str}"
    except Exception:
        return f"I couldn't reach the weather service for {city} right now."
    finally:
        if owned and hasattr(sess, "close"):
            try:
                sess.close()
            except Exception:
                pass
