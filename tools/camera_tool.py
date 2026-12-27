"""
Project Libra — Main PC Opt-In Camera Snapshot Tool (`tools/camera_tool.py`)

Guardrails:
  1. Never import `cv2` or open `cv2.VideoCapture` on module import or `__init__`.
  2. Enforce `client_scope == "local_desktop"` at the boundary FIRST (`remote_web`,
     `guest`, `remote_host`, etc. are rejected with `status="blocked"` and zero camera access).
  3. Enforce `camera.enabled` config toggle (`core.config_manager.load_section("camera", ...)`).
  4. Always discard `warmup_frames` (default 4) so camera exposure settles, ALWAYS call
     `cap.release()` in a `finally:` block, and delete temporary snapshot files in `finally:`
     unless `keep_snapshots=True`.
  5. Local-First Mandate: Analyze snapshots with local `qwen2.5vl:7b` via `core/model_manager.py`
     first. Escalate to `core/cloud_coach.py` (`CloudCoach`) ONLY when explicitly requested AND
     `cloud_coach.is_enabled()` is True, falling back gracefully to local on any cloud error.
"""

from __future__ import annotations

import base64
import io
import logging
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional

from core.config_manager import deep_merge, load_section

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

DEFAULT_CAMERA_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "device_index": 0,
    "warmup_frames": 4,
    "cache_dir": "assets/camera_cache",
    "keep_snapshots": False,
    "max_width": 640,
    "jpeg_quality": 80,
    "vision_timeout_sec": 90,
}

CAMERA_ESCALATION_RE = re.compile(
    r"\b(?:"
    r"use\s+gemini|ask\s+gemini|with\s+gemini|via\s+gemini|gemini\s+vision|"
    r"cloud\s+(?:vision|analysis)|deeper\s+(?:visual\s+)?analysis|"
    r"escalate\s+to\s+(?:cloud|gemini)"
    r")\b",
    re.IGNORECASE,
)


@dataclass
class CameraSnapshotResult:
    status: str
    voice_response: str = ""
    vision_response: str = ""
    provider: str = "none"
    snapshot_path: str = ""
    escalated: bool = False
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _has_explicit_method(obj: Any, name: str) -> bool:
    """Checks for a real class method or explicitly configured mock child without triggering MagicMock auto-attrs."""
    if obj is None:
        return False
    if callable(getattr(type(obj), name, None)):
        return True
    children = getattr(obj, "_mock_children", None)
    if isinstance(children, dict) and name in children:
        return True
    inst_dict = getattr(obj, "__dict__", None)
    if isinstance(inst_dict, dict) and name in inst_dict:
        return True
    return False


def _clean_vlm_text(raw: Any) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.DOTALL)
    txt = txt.replace("<think>", "").replace("</think>", "").strip()
    return txt


class CameraTool:
    """Opt-in Main PC webcam snapshot + local-first visual analysis tool."""

    def __init__(
        self,
        project_root: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        model_manager: Optional[Any] = None,
        cloud_coach: Optional[Any] = None,
        cv2_module: Optional[Any] = None,
    ):
        self.project_root = os.path.abspath(project_root) if project_root else PROJECT_ROOT
        self._explicit_config = config
        self._model_manager = model_manager
        self._cloud_coach = cloud_coach
        self._cv2_module = cv2_module

    def _load_camera_config(self) -> Dict[str, Any]:
        cfg = load_section("camera", defaults=DEFAULT_CAMERA_CONFIG, project_root=self.project_root)
        if isinstance(self._explicit_config, dict):
            override = (
                self._explicit_config.get("camera")
                if isinstance(self._explicit_config.get("camera"), dict)
                else self._explicit_config
            )
            cfg = deep_merge(cfg, override)
        return cfg

    def _check_gate(self, client_scope: str) -> Optional[CameraSnapshotResult]:
        clean_scope = str(client_scope or "").strip()
        if clean_scope != "local_desktop":
            return CameraSnapshotResult(
                status="blocked",
                voice_response="Webcam access is blocked outside the local desktop session.",
                vision_response="",
                provider="none",
                snapshot_path="",
                escalated=False,
                error="camera_scope_blocked",
            )

        cam_cfg = self._load_camera_config()
        if not bool(cam_cfg.get("enabled", True)):
            return CameraSnapshotResult(
                status="disabled",
                voice_response="The Main PC camera tool is currently disabled in settings.",
                vision_response="",
                provider="none",
                snapshot_path="",
                escalated=False,
                error="camera_disabled",
            )
        return None

    def _get_cv2(self) -> Optional[Any]:
        if self._cv2_module is not None:
            return self._cv2_module
        try:
            import cv2  # type: ignore
            return cv2
        except ImportError:
            return None

    def _resolve_cache_dir(self, cam_cfg: Dict[str, Any]) -> str:
        raw_dir = str(cam_cfg.get("cache_dir") or DEFAULT_CAMERA_CONFIG["cache_dir"]).strip()
        if not raw_dir:
            raw_dir = DEFAULT_CAMERA_CONFIG["cache_dir"]
        if os.path.isabs(raw_dir):
            return os.path.abspath(raw_dir)
        return os.path.abspath(os.path.join(self.project_root, raw_dir))

    @staticmethod
    def _resize_frame(cv2_mod: Any, frame: Any, max_width: int = 640) -> tuple[Any, int, int]:
        """Downscales `frame` to at most `max_width` pixels wide, preserving aspect ratio."""
        shape = getattr(frame, "shape", None)
        if shape is None or len(shape) < 2:
            return frame, 0, 0
        orig_h, orig_w = int(shape[0]), int(shape[1])
        if max_width > 0 and orig_w > max_width:
            new_w = int(max_width)
            new_h = max(1, int(round(orig_h * (new_w / float(orig_w)))))
            if hasattr(cv2_mod, "resize"):
                interp = getattr(cv2_mod, "INTER_AREA", 3)
                try:
                    resized = cv2_mod.resize(frame, (new_w, new_h), interpolation=interp)
                    return resized, new_w, new_h
                except TypeError:
                    resized = cv2_mod.resize(frame, (new_w, new_h))
                    return resized, new_w, new_h
            try:
                import numpy as np
                from PIL import Image

                pil_img = Image.fromarray(frame).resize((new_w, new_h), Image.Resampling.LANCZOS)
                return np.asarray(pil_img), new_w, new_h
            except Exception:
                return frame, orig_w, orig_h
        return frame, orig_w, orig_h

    @staticmethod
    def _encode_and_save_frame(
        cv2_mod: Any,
        frame: Any,
        target_path: str,
        *,
        max_width: int = 640,
        jpeg_quality: int = 80,
    ) -> bytes:
        """Resizes `frame` to <= `max_width`, encodes as JPEG (`jpeg_quality`), writes `target_path`, and logs metrics."""
        resized_frame, out_w, out_h = CameraTool._resize_frame(cv2_mod, frame, max_width=max_width)
        quality = max(1, min(100, int(jpeg_quality)))
        encode_params = [int(getattr(cv2_mod, "IMWRITE_JPEG_QUALITY", 1)), quality]

        raw_bytes = b""
        if hasattr(cv2_mod, "imencode"):
            try:
                try:
                    enc_res = cv2_mod.imencode(".jpg", resized_frame, encode_params)
                except TypeError:
                    enc_res = cv2_mod.imencode(".jpg", resized_frame)
                if isinstance(enc_res, (tuple, list)) and len(enc_res) == 2 and enc_res[0]:
                    buf = enc_res[1]
                    if hasattr(buf, "tobytes"):
                        raw_bytes = buf.tobytes()
                    elif isinstance(buf, (bytes, bytearray, memoryview)):
                        raw_bytes = bytes(buf)
            except Exception:
                raw_bytes = b""

        if raw_bytes:
            with open(target_path, "wb") as fh:
                fh.write(raw_bytes)
            logger.info(
                "[CameraTool] Prepared snapshot: %dx%d | jpeg_bytes=%d | quality=%d",
                out_w,
                out_h,
                len(raw_bytes),
                quality,
            )
            return raw_bytes

        if hasattr(cv2_mod, "imwrite"):
            try:
                ok_write = cv2_mod.imwrite(target_path, resized_frame, encode_params)
            except TypeError:
                ok_write = cv2_mod.imwrite(target_path, resized_frame)
            if not ok_write:
                raise IOError("cv2.imwrite returned False")
            if os.path.isfile(target_path):
                with open(target_path, "rb") as fh:
                    raw_bytes = fh.read()
                logger.info(
                    "[CameraTool] Prepared snapshot: %dx%d | jpeg_bytes=%d | quality=%d",
                    out_w,
                    out_h,
                    len(raw_bytes),
                    quality,
                )
                return raw_bytes

        # Fallback if a mock frame needs JPEG serialization
        try:
            from PIL import Image

            if hasattr(resized_frame, "shape"):
                img = Image.fromarray(resized_frame)
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=quality)
                raw_bytes = buf.getvalue()
                with open(target_path, "wb") as fh:
                    fh.write(raw_bytes)
                logger.info(
                    "[CameraTool] Prepared snapshot: %dx%d | jpeg_bytes=%d | quality=%d",
                    out_w,
                    out_h,
                    len(raw_bytes),
                    quality,
                )
                return raw_bytes
        except Exception:
            pass
        return b""

    def capture_snapshot(
        self,
        *,
        client_scope: str = "local_desktop",
        device_index: Optional[int] = None,
        warmup_frames: Optional[int] = None,
        keep_snapshots: Optional[bool] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        gate_err = self._check_gate(client_scope)
        if gate_err is not None:
            out = gate_err.to_dict()
            out["image_b64"] = ""
            return out

        if dry_run:
            out = CameraSnapshotResult(
                status="dry_run",
                voice_response="Camera snapshot dry run skipped.",
                vision_response="",
                provider="none",
                snapshot_path="",
                escalated=False,
                error="",
            ).to_dict()
            out["image_b64"] = ""
            return out

        cv2_mod = self._get_cv2()
        if cv2_mod is None:
            out = CameraSnapshotResult(
                status="unavailable",
                voice_response="OpenCV is not installed, so I cannot access the webcam.",
                vision_response="",
                provider="none",
                snapshot_path="",
                escalated=False,
                error="cv2_unavailable",
            ).to_dict()
            out["image_b64"] = ""
            return out

        cam_cfg = self._load_camera_config()
        try:
            idx = int(device_index if device_index is not None else cam_cfg.get("device_index", 0))
        except (TypeError, ValueError):
            idx = 0
        try:
            warmup = max(0, int(warmup_frames if warmup_frames is not None else cam_cfg.get("warmup_frames", 4)))
        except (TypeError, ValueError):
            warmup = 4
        keep = bool(keep_snapshots if keep_snapshots is not None else cam_cfg.get("keep_snapshots", False))
        try:
            max_width = max(1, int(cam_cfg.get("max_width", DEFAULT_CAMERA_CONFIG["max_width"])))
        except (TypeError, ValueError):
            max_width = int(DEFAULT_CAMERA_CONFIG["max_width"])
        try:
            jpeg_quality = max(1, min(100, int(cam_cfg.get("jpeg_quality", DEFAULT_CAMERA_CONFIG["jpeg_quality"]))))
        except (TypeError, ValueError):
            jpeg_quality = int(DEFAULT_CAMERA_CONFIG["jpeg_quality"])
        cache_dir = self._resolve_cache_dir(cam_cfg)

        cap = None
        tmp_path = ""
        image_b64 = ""
        try:
            cap = cv2_mod.VideoCapture(idx)
            if cap is None or not cap.isOpened():
                out = CameraSnapshotResult(
                    status="unavailable",
                    voice_response="No webcam was detected or the camera is currently in use.",
                    vision_response="",
                    provider="none",
                    snapshot_path="",
                    escalated=False,
                    error="camera_unavailable",
                ).to_dict()
                out["image_b64"] = ""
                return out

            for _ in range(warmup):
                cap.read()

            ok, frame = cap.read()
            if not ok or frame is None:
                out = CameraSnapshotResult(
                    status="error",
                    voice_response="I opened the webcam, but could not capture a frame.",
                    vision_response="",
                    provider="none",
                    snapshot_path="",
                    escalated=False,
                    error="frame_read_failed",
                ).to_dict()
                out["image_b64"] = ""
                return out

            os.makedirs(cache_dir, exist_ok=True)
            fname = f"cam_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.jpg"
            tmp_path = os.path.join(cache_dir, fname)

            raw_bytes = self._encode_and_save_frame(
                cv2_mod,
                frame,
                tmp_path,
                max_width=max_width,
                jpeg_quality=jpeg_quality,
            )
            if not raw_bytes:
                out = CameraSnapshotResult(
                    status="error",
                    voice_response="I captured a frame, but failed to encode the camera snapshot.",
                    vision_response="",
                    provider="none",
                    snapshot_path="",
                    escalated=False,
                    error="snapshot_encode_failed",
                ).to_dict()
                out["image_b64"] = ""
                return out

            image_b64 = base64.b64encode(raw_bytes).decode("utf-8")
            kept_path = tmp_path if keep else ""
            out = CameraSnapshotResult(
                status="captured",
                voice_response="Captured camera snapshot.",
                vision_response="",
                provider="none",
                snapshot_path=kept_path,
                escalated=False,
                error="",
            ).to_dict()
            out["image_b64"] = image_b64
            return out
        except Exception as exc:
            logger.warning(f"[CameraTool] Snapshot capture failed: {exc}")
            out = CameraSnapshotResult(
                status="error",
                voice_response="I encountered an error while capturing a snapshot from your webcam.",
                vision_response="",
                provider="none",
                snapshot_path="",
                escalated=False,
                error=f"{type(exc).__name__}: {exc}",
            ).to_dict()
            out["image_b64"] = ""
            return out
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            if tmp_path and not keep:
                try:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass

    def _get_model_manager(self) -> Any:
        if self._model_manager is not None:
            return self._model_manager
        from core.model_manager import ModelManager

        self._model_manager = ModelManager()
        return self._model_manager

    def _get_cloud_coach(self) -> Any:
        if self._cloud_coach is not None:
            return self._cloud_coach
        from core.cloud_coach import CloudCoach

        cfg = self._explicit_config if isinstance(self._explicit_config, dict) and "cloud_coach" in self._explicit_config else None
        self._cloud_coach = CloudCoach(project_root=self.project_root, config=cfg)
        return self._cloud_coach

    def _analyze_local_vision(self, prompt: str, image_b64: str) -> tuple[str, str, str]:
        """Runs local `qwen2.5vl:7b` analysis via `ModelManager`. Returns `(answer, model_name, error)`."""
        mm = self._get_model_manager()
        active_model = "qwen2.5vl:7b"
        if hasattr(mm, "acquire_model"):
            try:
                spec = mm.acquire_model("vision", dry_run=False)
                if isinstance(spec, dict) and spec.get("active_model"):
                    active_model = str(spec["active_model"])
            except Exception as exc:
                logger.warning(f"[CameraTool] acquire_model('vision') warning: {exc}")

        if _has_explicit_method(mm, "analyze_image"):
            res = mm.analyze_image(prompt=prompt, image_b64=image_b64, model=active_model)
            if isinstance(res, dict):
                ans = _clean_vlm_text(res.get("vision_response") or res.get("voice_response") or res.get("text") or "")
                return ans, active_model, str(res.get("error") or "")
            return _clean_vlm_text(res), active_model, ""

        if _has_explicit_method(mm, "_http_post"):
            ollama_host = str(getattr(mm, "ollama_host", "") or "http://127.0.0.1:11434").rstrip("/")
            num_ctx = 8192
            if hasattr(mm, "get_model_num_ctx"):
                try:
                    raw_ctx = mm.get_model_num_ctx(active_model)
                    if isinstance(raw_ctx, int) and raw_ctx > 0:
                        num_ctx = raw_ctx
                except Exception:
                    pass
            instruction = (
                f"User Query: {prompt}\n"
                "Guidelines: Answer concisely in 1-2 spoken sentences describing accurately what is visible "
                "in the webcam snapshot. Do not guess or invent details that are not clearly visible."
            )
            payload = {
                "model": active_model,
                "messages": [
                    {
                        "role": "user",
                        "content": instruction,
                        "images": [image_b64],
                    }
                ],
                "stream": False,
                "keep_alive": "2m",
                "options": {
                    "temperature": 0.1,
                    "num_predict": 160,
                    "num_ctx": num_ctx,
                },
            }
            cam_cfg = self._load_camera_config()
            try:
                vision_timeout = max(
                    1.0,
                    float(cam_cfg.get("vision_timeout_sec", DEFAULT_CAMERA_CONFIG["vision_timeout_sec"])),
                )
            except (TypeError, ValueError):
                vision_timeout = float(DEFAULT_CAMERA_CONFIG["vision_timeout_sec"])

            t0 = time.perf_counter()
            try:
                resp = mm._http_post(f"{ollama_host}/api/chat", json=payload, timeout=vision_timeout)
                elapsed = time.perf_counter() - t0
                status_code = getattr(resp, "status_code", None)
                logger.info(
                    "[CameraTool] Local vision (%s) completed in %.2fs (status=%s, timeout=%.0fs)",
                    active_model,
                    elapsed,
                    status_code,
                    vision_timeout,
                )
                if status_code == 200:
                    data = resp.json() if callable(getattr(resp, "json", None)) else {}
                    msg = data.get("message") if isinstance(data, dict) else {}
                    raw_content = msg.get("content", "") if isinstance(msg, dict) else ""
                    ans = _clean_vlm_text(raw_content)
                    if ans:
                        return ans, active_model, ""
                    return "", active_model, "empty_vision_response"
                return "", active_model, f"ollama_http_{status_code if status_code is not None else 'error'}"
            except Exception as exc:
                elapsed = time.perf_counter() - t0
                logger.warning(
                    "[CameraTool] Local vision (%s) HTTP error after %.2fs (timeout=%.0fs): %s",
                    active_model,
                    elapsed,
                    vision_timeout,
                    exc,
                )
                return "", active_model, f"{type(exc).__name__}: {exc}"

        if _has_explicit_method(mm, "analyze_screen"):
            try:
                from PIL import Image

                pil_img = Image.open(io.BytesIO(base64.b64decode(image_b64)))
                res = mm.analyze_screen(prompt=prompt, screenshot_img=pil_img)
                if isinstance(res, dict):
                    ans = _clean_vlm_text(res.get("vision_response") or res.get("voice_response") or "")
                    return ans, active_model, str(res.get("error") or "")
            except Exception as exc:
                return "", active_model, f"{type(exc).__name__}: {exc}"

        return "", active_model, "model_manager_unavailable"

    def _analyze_cloud_gemini(self, prompt: str, image_b64: str, local_summary: str = "") -> str:
        """Escalates a snapshot to `CloudCoach` (Gemini) using its real API or mock `analyze_image`."""
        coach = self._get_cloud_coach()
        if coach is None or not callable(getattr(coach, "is_enabled", None)) or not coach.is_enabled():
            return ""

        if _has_explicit_method(coach, "analyze_image"):
            res = coach.analyze_image(prompt=prompt, image_b64=image_b64, local_summary=local_summary)
            if isinstance(res, dict):
                return _clean_vlm_text(res.get("vision_response") or res.get("voice_response") or res.get("text") or "")
            return _clean_vlm_text(res)

        from core.cloud_coach import resolve_gemini_api_key

        backend = str(getattr(coach, "backend", "ai_studio") or "ai_studio").strip().lower()
        client = None
        if backend == "vertexai":
            client, _ = coach._get_vertex_client()
        else:
            cfg = coach._load_config() if hasattr(coach, "_load_config") else {}
            api_key = resolve_gemini_api_key(config=cfg, project_root=getattr(coach, "project_root", self.project_root))
            if api_key:
                client = coach._get_client(api_key)

        if client is None:
            return ""

        img_part = coach._decode_screenshot_part(screenshot_b64=image_b64)
        gemini_prompt = (
            "Inspect this webcam snapshot from the user's Main PC and answer their visual question accurately "
            "and concisely in 1-3 sentences.\n"
            f"User Question: {prompt}"
        )
        if local_summary:
            gemini_prompt += f"\nInitial local observation: {local_summary}"
        contents = [gemini_prompt, img_part] if img_part is not None else [gemini_prompt]

        response = client.models.generate_content(model=coach.model, contents=contents)
        return _clean_vlm_text(getattr(response, "text", ""))

    def capture_and_analyze(
        self,
        prompt: str = "",
        *,
        client_scope: str = "local_desktop",
        escalate_to_cloud: bool = False,
        device_index: Optional[int] = None,
        warmup_frames: Optional[int] = None,
        keep_snapshots: Optional[bool] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        gate_err = self._check_gate(client_scope)
        if gate_err is not None:
            return gate_err.to_dict()

        clean_prompt = str(prompt or "").strip() or "Describe what you see in front of the camera concisely."

        if dry_run:
            return CameraSnapshotResult(
                status="dry_run",
                voice_response="Camera snapshot dry run ready.",
                vision_response=f"[Dry Run] Ready to analyze camera snapshot for: {clean_prompt}",
                provider="none",
                snapshot_path="",
                escalated=False,
                error="",
            ).to_dict()

        cap_res = self.capture_snapshot(
            client_scope=client_scope,
            device_index=device_index,
            warmup_frames=warmup_frames,
            keep_snapshots=keep_snapshots,
            dry_run=False,
        )
        if cap_res.get("status") != "captured":
            return {
                "status": cap_res.get("status", "error"),
                "voice_response": cap_res.get("voice_response", ""),
                "vision_response": cap_res.get("vision_response", ""),
                "provider": "none",
                "snapshot_path": cap_res.get("snapshot_path", ""),
                "escalated": False,
                "error": cap_res.get("error", ""),
            }

        image_b64 = str(cap_res.get("image_b64") or "")
        snapshot_path = str(cap_res.get("snapshot_path") or "")

        local_answer, local_model, local_error = self._analyze_local_vision(clean_prompt, image_b64)
        final_answer = local_answer
        provider = local_model if local_answer else "none"
        escalated = False

        wants_escalation = bool(escalate_to_cloud) or bool(CAMERA_ESCALATION_RE.search(clean_prompt))
        if wants_escalation:
            try:
                coach = self._get_cloud_coach()
                if coach is not None and callable(getattr(coach, "is_enabled", None)) and coach.is_enabled():
                    cloud_answer = self._analyze_cloud_gemini(clean_prompt, image_b64, local_summary=local_answer)
                    if cloud_answer:
                        final_answer = cloud_answer
                        provider = "gemini"
                        escalated = True
            except Exception as exc:
                logger.warning(f"[CameraTool] Gemini escalation failed ({type(exc).__name__}); falling back to local vision.")

        if not final_answer:
            return CameraSnapshotResult(
                status="error",
                voice_response="I captured a camera snapshot, but visual analysis is currently unavailable.",
                vision_response="",
                provider="none",
                snapshot_path=snapshot_path,
                escalated=False,
                error=local_error or "vision_unavailable",
            ).to_dict()

        return CameraSnapshotResult(
            status="analyzed",
            voice_response=final_answer,
            vision_response=final_answer,
            provider=provider,
            snapshot_path=snapshot_path,
            escalated=escalated,
            error="",
        ).to_dict()


def handle_camera_query(
    prompt: str = "",
    *,
    client_scope: str = "local_desktop",
    escalate_to_cloud: bool = False,
    dry_run: bool = False,
    project_root: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    model_manager: Optional[Any] = None,
    cloud_coach: Optional[Any] = None,
    cv2_module: Optional[Any] = None,
    keep_snapshots: Optional[bool] = None,
) -> Dict[str, Any]:
    """Convenience entry point for `core/llm.py` and `BUILTIN_TOOLS['camera_snapshot']`."""
    tool = CameraTool(
        project_root=project_root,
        config=config,
        model_manager=model_manager,
        cloud_coach=cloud_coach,
        cv2_module=cv2_module,
    )
    res = tool.capture_and_analyze(
        prompt=prompt,
        client_scope=client_scope,
        escalate_to_cloud=escalate_to_cloud,
        keep_snapshots=keep_snapshots,
        dry_run=dry_run,
    )
    return {"action": "camera_snapshot", **res}
