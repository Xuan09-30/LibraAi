"""
Project Libra — Shared OpenWakeWord & Speaker Voice-Lock Loader (Phase 2, Day 8).

Used by both the Main PC Desktop app (`ui/gui.py`) and the Raspberry Pi 4
Voice Edge Node (`pi_node/wakeword_service.py`) so both nodes share the exact
same `Hey_Libra.onnx` + `custom_verifier_model` (`Hey_Libra_verifier.pkl`)
voice-lock resolution and graceful fallback behavior.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from core.config_manager import load_section

DEFAULT_WAKEWORD_CONFIG: Dict[str, Any] = {
    "model_path": "assets/wakewords/Hey_Libra.onnx",
    "stop_model_path": "assets/wakewords/stop.onnx",
    "verifier_model_path": "assets/wakewords/Hey_Libra_verifier.pkl",
    "voice_lock_enabled": True,
    "custom_verifier_threshold": 0.30,
    "detection_threshold": 0.50,
    "desktop_detection_threshold": 0.68,
}


@dataclass(frozen=True)
class WakeWordAssets:
    wakeword_models: List[str]
    primary_model_name: str
    verifier_path: str
    voice_lock_enabled: bool
    custom_verifier_threshold: float
    detection_threshold: float
    desktop_detection_threshold: float = 0.68


@dataclass
class WakeWordLoadResult:
    model: Optional[Any]
    active_models: List[str]
    voice_lock_active: bool
    verifier_path: str
    custom_verifier_threshold: float
    detection_threshold: float
    status_label: str
    desktop_detection_threshold: float = 0.68
    error: str = ""


def _resolve_path(raw: str, project_root: str) -> str:
    clean = str(raw or "").strip()
    if not clean:
        return ""
    if os.path.isabs(clean):
        return clean
    return os.path.abspath(os.path.join(project_root, clean))


def resolve_wakeword_assets(
    project_root: str,
    *,
    config_path: str = "config.json",
    include_stop: bool = True,
) -> WakeWordAssets:
    """Resolves wake-word ONNX models and optional custom speaker verifier path."""
    cfg = load_section(
        "wakeword",
        defaults=DEFAULT_WAKEWORD_CONFIG,
        project_root=project_root,
        config_path=config_path,
    )
    libra_path = _resolve_path(cfg.get("model_path", DEFAULT_WAKEWORD_CONFIG["model_path"]), project_root)
    stop_path = _resolve_path(cfg.get("stop_model_path", DEFAULT_WAKEWORD_CONFIG["stop_model_path"]), project_root)
    verifier_path = _resolve_path(
        cfg.get("verifier_model_path", DEFAULT_WAKEWORD_CONFIG["verifier_model_path"]),
        project_root,
    )

    active: List[str] = []
    primary_name = "Hey_Libra"
    if libra_path and os.path.isfile(libra_path):
        active.append(libra_path)
        primary_name = os.path.splitext(os.path.basename(libra_path))[0]
    if include_stop and stop_path and os.path.isfile(stop_path):
        active.append(stop_path)

    voice_lock_enabled = bool(cfg.get("voice_lock_enabled", True))
    try:
        verifier_thresh = max(0.05, min(0.95, float(cfg.get("custom_verifier_threshold", 0.30))))
    except (TypeError, ValueError):
        verifier_thresh = 0.30
    try:
        detect_thresh = max(0.05, min(0.99, float(cfg.get("detection_threshold", 0.50))))
    except (TypeError, ValueError):
        detect_thresh = 0.50
    try:
        desktop_thresh = max(0.05, min(0.99, float(cfg.get("desktop_detection_threshold", 0.68))))
    except (TypeError, ValueError):
        desktop_thresh = 0.68

    return WakeWordAssets(
        wakeword_models=active,
        primary_model_name=primary_name,
        verifier_path=verifier_path if (verifier_path and os.path.isfile(verifier_path)) else "",
        voice_lock_enabled=voice_lock_enabled,
        custom_verifier_threshold=verifier_thresh,
        detection_threshold=detect_thresh,
        desktop_detection_threshold=desktop_thresh,
    )


def load_openwakeword_model(
    project_root: str,
    *,
    config_path: str = "config.json",
    include_stop: bool = True,
    model_cls: Optional[Callable[..., Any]] = None,
) -> WakeWordLoadResult:
    """
    Loads `openwakeword.model.Model` with `Hey_Libra.onnx` and optional speaker
    voice-lock (`custom_verifier_models`). If the verifier fails to load or is
    absent, degrades gracefully to the base wake-word model without crashing.
    """
    assets = resolve_wakeword_assets(
        project_root,
        config_path=config_path,
        include_stop=include_stop,
    )
    if not assets.wakeword_models:
        return WakeWordLoadResult(
            model=None,
            active_models=[],
            voice_lock_active=False,
            verifier_path="",
            custom_verifier_threshold=assets.custom_verifier_threshold,
            detection_threshold=assets.detection_threshold,
            status_label="OFFLINE [NO MODELS]",
            error="No wake-word .onnx models found.",
        )

    if model_cls is None:
        from openwakeword.model import Model as _OWWModel
        model_cls = _OWWModel

    has_stop = any(os.path.basename(p).lower() == "stop.onnx" for p in assets.wakeword_models)
    base_label = "HEY LIBRA + STOP" if has_stop else "HEY LIBRA"

    # Attempt to load with custom speaker verifier first when enabled & present
    if assets.voice_lock_enabled and assets.verifier_path:
        try:
            verifiers = {assets.primary_model_name: assets.verifier_path}
            mdl = model_cls(
                wakeword_models=assets.wakeword_models,
                custom_verifier_models=verifiers,
                custom_verifier_threshold=assets.custom_verifier_threshold,
            )
            return WakeWordLoadResult(
                model=mdl,
                active_models=list(assets.wakeword_models),
                voice_lock_active=True,
                verifier_path=assets.verifier_path,
                custom_verifier_threshold=assets.custom_verifier_threshold,
                detection_threshold=assets.detection_threshold,
                desktop_detection_threshold=assets.desktop_detection_threshold,
                status_label=f"{base_label} + VOICE LOCK [ONLINE]",
            )
        except Exception as ver_err:
            # Graceful fallback to base ONNX model if verifier pickle is corrupt/incompatible
            try:
                mdl = model_cls(wakeword_models=assets.wakeword_models)
                return WakeWordLoadResult(
                    model=mdl,
                    active_models=list(assets.wakeword_models),
                    voice_lock_active=False,
                    verifier_path="",
                    custom_verifier_threshold=assets.custom_verifier_threshold,
                    detection_threshold=assets.detection_threshold,
                    status_label=f"{base_label} [ONLINE]",
                    error=f"Voice lock verifier fallback: {ver_err}",
                )
            except Exception as base_err:
                return WakeWordLoadResult(
                    model=None,
                    active_models=[],
                    voice_lock_active=False,
                    verifier_path="",
                    custom_verifier_threshold=assets.custom_verifier_threshold,
                    detection_threshold=assets.detection_threshold,
                    status_label="OFFLINE [TEXT MODE]",
                    error=str(base_err),
                )

    try:
        mdl = model_cls(wakeword_models=assets.wakeword_models)
        return WakeWordLoadResult(
            model=mdl,
            active_models=list(assets.wakeword_models),
            voice_lock_active=False,
            verifier_path="",
            custom_verifier_threshold=assets.custom_verifier_threshold,
            detection_threshold=assets.detection_threshold,
            desktop_detection_threshold=assets.desktop_detection_threshold,
            status_label=f"{base_label} [ONLINE]",
        )
    except Exception as exc:
        return WakeWordLoadResult(
            model=None,
            active_models=[],
            voice_lock_active=False,
            verifier_path="",
            custom_verifier_threshold=assets.custom_verifier_threshold,
            detection_threshold=assets.detection_threshold,
            status_label="OFFLINE [TEXT MODE]",
            error=str(exc),
        )
