"""
Project Libra — Raspberry Pi 4 Offline Fallback (PC Asleep, Phase 2, Day 11).

When the Main PC is asleep (`pc_offline`), lets the Pi 4 handle quick voice
questions (weather, reminders, quick Q&A) via Gemini Flash (`google-genai`,
supporting both Vertex AI service-account credentials and AI Studio API keys),
with a clean spoken offline message whenever credits are exhausted, credentials
are missing, or the network is unavailable.

Local-First Guardrail:
  - Never invoked while the Main PC is awake (`GET /api/health` == 200).
  - Opt-in (`pi_node.offline_fallback_enabled`: false default in `config.json`).
  - Never hardcodes or logs API keys or service-account contents.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from core.cloud_coach import (
    DEFAULT_COACH_MODEL,
    DEFAULT_VERTEX_LOCATION,
    VERTEX_CLOUD_SCOPES,
    resolve_gemini_api_key,
)
from core.config_manager import load_merged_config, load_section
from pi_node.pc_handoff import pcm_to_wav_bytes

logger = logging.getLogger("libra.pi_offline_fallback")

OFFLINE_DISABLED_MSG = (
    "Your desktop is asleep and offline fallback is disabled. "
    "Say 'open my desktop' to wake your PC."
)
OFFLINE_UNCONFIGURED_MSG = (
    "Your desktop is asleep and offline voice fallback is not configured. "
    "Say 'open my desktop' to wake your PC."
)
OFFLINE_QUOTA_MSG = (
    "Your desktop is asleep and my cloud fallback credits are exhausted. "
    "Say 'open my desktop' to wake your PC."
)
OFFLINE_NETWORK_MSG = (
    "Your desktop is asleep and I couldn't reach the offline fallback service right now. "
    "Say 'open my desktop' to wake your PC."
)


def _is_quota_error(exc: Exception) -> bool:
    msg = str(exc or "").lower()
    return any(
        tok in msg
        for tok in (
            "429",
            "resource_exhausted",
            "quota",
            "billing",
            "credit",
            "rate limit",
            "insufficient",
        )
    )


@dataclass(frozen=True)
class OfflineFallbackResult:
    ok: bool
    reply_text: str
    used_cloud: bool = False
    quota_exhausted: bool = False
    error: str = ""


class PiOfflineFallback:
    """
    Lightweight Gemini Flash fallback used ONLY on the Pi 4 when the Main PC is off.
    Supports both text transcripts and raw 16kHz mono PCM audio (converted in-memory
    to WAV and sent natively to Gemini Flash).
    """

    def __init__(
        self,
        *,
        project_root: str = "",
        config_path: str = "config.json",
        client_factory: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ):
        self.project_root = project_root
        self.config_path = config_path
        self._client_factory = client_factory

    def load_config(self) -> Dict[str, Any]:
        pi_cfg = load_section(
            "pi_node",
            defaults={
                "offline_fallback_enabled": False,
                "offline_fallback_model": DEFAULT_COACH_MODEL,
                "offline_fallback_timeout_sec": 12.0,
                "default_city": "Kuala Lumpur",
            },
            project_root=self.project_root or None,
            config_path=self.config_path,
        )
        merged = load_merged_config(
            config_path=self.config_path,
            project_root=self.project_root or None,
        )
        coach_cfg = merged.get("cloud_coach", {}) if isinstance(merged.get("cloud_coach"), dict) else {}
        return {
            "enabled": bool(pi_cfg.get("offline_fallback_enabled", False)),
            "model": str(pi_cfg.get("offline_fallback_model") or coach_cfg.get("model") or DEFAULT_COACH_MODEL).strip(),
            "timeout_sec": float(pi_cfg.get("offline_fallback_timeout_sec") or 12.0),
            "default_city": str(pi_cfg.get("default_city") or "Kuala Lumpur").strip(),
            "backend": str(coach_cfg.get("backend") or "ai_studio").strip().lower(),
            "project": str(coach_cfg.get("project") or "").strip(),
            "location": str(coach_cfg.get("location") or DEFAULT_VERTEX_LOCATION).strip(),
            "credentials_path": str(coach_cfg.get("credentials_path") or "").strip(),
        }

    def is_enabled(self) -> bool:
        return bool(self.load_config().get("enabled", False))

    def _build_client(self, cfg: Dict[str, Any]) -> Optional[Any]:
        if callable(self._client_factory):
            return self._client_factory(cfg)

        from google import genai

        backend = cfg.get("backend", "ai_studio")
        if backend == "vertexai":
            cred_rel = cfg.get("credentials_path", "")
            project = cfg.get("project", "")
            location = cfg.get("location", DEFAULT_VERTEX_LOCATION)
            cred_path = (
                cred_rel
                if os.path.isabs(cred_rel)
                else os.path.abspath(os.path.join(self.project_root or os.getcwd(), cred_rel))
            ) if cred_rel else ""
            if not (project and cred_path and os.path.isfile(cred_path)):
                return None
            from google.oauth2 import service_account

            creds = service_account.Credentials.from_service_account_file(
                cred_path,
                scopes=list(VERTEX_CLOUD_SCOPES),
            )
            return genai.Client(
                vertexai=True,
                project=project,
                location=location,
                credentials=creds,
            )

        api_key = resolve_gemini_api_key(config_path=self.config_path)
        if not api_key:
            return None
        return genai.Client(api_key=api_key)

    def _system_instruction(self, city: str) -> str:
        return (
            "You are Libra running in lightweight offline mode on a Raspberry Pi speaker "
            f"while the user's main desktop PC is asleep (user location: {city}). "
            "Answer quick questions (weather, quick facts, reminders, short Q&A) in 1 to 2 "
            "concise, natural spoken sentences with no markdown formatting. "
            "If the user says 'good morning' or 'morning libra', start your reply with '[ACTION:GOOD_MORNING] '. "
            "If the user asks to wake, open, or turn on their PC/desktop, start your reply with '[ACTION:WAKE_PC] '. "
            "If the user asks to control PC apps or files, remind them to say 'open my desktop'."
        )

    def _run_gemini(self, contents: Any) -> OfflineFallbackResult:
        cfg = self.load_config()
        if not cfg["enabled"]:
            return OfflineFallbackResult(
                ok=False,
                reply_text=OFFLINE_DISABLED_MSG,
                used_cloud=False,
                error="offline_fallback_disabled",
            )

        client = None
        try:
            client = self._build_client(cfg)
        except Exception as init_err:
            logger.warning(f"[PiOfflineFallback] Client init error: {init_err}")
            return OfflineFallbackResult(
                ok=False,
                reply_text=OFFLINE_UNCONFIGURED_MSG,
                used_cloud=False,
                error=str(init_err),
            )

        if client is None:
            return OfflineFallbackResult(
                ok=False,
                reply_text=OFFLINE_UNCONFIGURED_MSG,
                used_cloud=False,
                error="missing_credentials",
            )

        try:
            resp = client.models.generate_content(
                model=cfg["model"],
                contents=contents,
            )
            text = str(getattr(resp, "text", "") or "").strip()
            if not text:
                return OfflineFallbackResult(
                    ok=False,
                    reply_text=OFFLINE_NETWORK_MSG,
                    used_cloud=True,
                    error="empty_response",
                )
            return OfflineFallbackResult(
                ok=True,
                reply_text=text,
                used_cloud=True,
            )
        except Exception as exc:
            if _is_quota_error(exc):
                logger.warning(f"[PiOfflineFallback] Cloud quota exhausted: {exc}")
                return OfflineFallbackResult(
                    ok=False,
                    reply_text=OFFLINE_QUOTA_MSG,
                    used_cloud=True,
                    quota_exhausted=True,
                    error=str(exc),
                )
            logger.warning(f"[PiOfflineFallback] Fallback request failed: {exc}")
            return OfflineFallbackResult(
                ok=False,
                reply_text=OFFLINE_NETWORK_MSG,
                used_cloud=True,
                error=str(exc),
            )
        finally:
            if client is not None and hasattr(client, "close"):
                try:
                    client.close()
                except Exception:
                    pass

    def answer_text(self, question: str) -> OfflineFallbackResult:
        clean = str(question or "").strip()
        if not clean:
            return OfflineFallbackResult(
                ok=False,
                reply_text="I didn't catch that. Please try again.",
                used_cloud=False,
                error="empty_question",
            )
        cfg = self.load_config()
        prompt = f"{self._system_instruction(cfg['default_city'])}\n\nUser: {clean}"
        return self._run_gemini(prompt)

    def answer_pcm(self, pcm_bytes: bytes, *, sample_rate: int = 16000) -> OfflineFallbackResult:
        if not pcm_bytes:
            return OfflineFallbackResult(
                ok=False,
                reply_text="I didn't hear anything. Please try again.",
                used_cloud=False,
                error="empty_audio",
            )
        cfg = self.load_config()
        wav_bytes = pcm_to_wav_bytes(pcm_bytes, sample_rate=sample_rate, channels=1)
        prompt = self._system_instruction(cfg["default_city"])
        try:
            from google.genai import types as genai_types

            audio_part = genai_types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav")
            contents: Any = [prompt, audio_part]
        except Exception:
            # Fallback payload shape for mocked tests when google-genai is not installed
            contents = [prompt, {"mime_type": "audio/wav", "data": wav_bytes}]
        return self._run_gemini(contents)
