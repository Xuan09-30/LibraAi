"""
Day 12 unit tests for `tools/camera_tool.py` and `tools/__init__.py`.

Covers:
  1. Zero camera access / cv2 import on module import or `CameraTool.__init__`.
  2. Boundary scope gate: `remote_web`, `guest`, `remote_host` blocked with zero camera access.
  3. Config toggle gate (`camera.enabled=False` vs default `True`).
  4. `dry_run=True` returns cleanly without opening `cv2.VideoCapture` or calling Ollama/Gemini.
  5. Graceful handling when `cv2` is missing (`ImportError`) or webcam index is unavailable (`not cap.isOpened()`).
  6. Warmup frames discarded (`warmup_frames=4` -> 5 `cap.read()` calls) and guaranteed `cap.release()`
     in `finally:` even when `cap.read()` raises.
  7. Temp snapshot creation under `<project_root>/<cache_dir>/cam_*.jpg` and cleanup in `finally:`
     unless `keep_snapshots=True`.
  8. Local-first `qwen2.5vl:7b` vision flow via `ModelManager` / `/api/chat` (never calls Gemini by default).
  9. Explicit Gemini escalation via `CloudCoach` (both real `CloudCoach` client API and mock `analyze_image`)
     and graceful fallback to local `qwen2.5vl:7b` when Gemini errors or is disabled.
 10. `tools/__init__.py` exports `CameraTool`, `handle_camera_query`, and `BUILTIN_TOOLS`.
"""

from __future__ import annotations

import builtins
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock

import numpy as np
from PIL import Image

from core.cloud_coach import CloudCoach


def _make_dummy_frame(width: int = 64, height: int = 48) -> np.ndarray:
    arr = np.zeros((height, width, 3), dtype=np.uint8)
    arr[:, :] = (30, 120, 200)
    return arr


def _make_jpeg_bytes(width: int = 64, height: int = 48) -> bytes:
    img = Image.new("RGB", (width, height), color=(30, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _FakeCapture:
    def __init__(self, *, opened: bool = True, frames_ok: bool = True, raise_on_read: int | None = None):
        self._opened = opened
        self._frames_ok = frames_ok
        self._raise_on_read = raise_on_read
        self.read_calls = 0
        self.released = False
        self._frame = _make_dummy_frame()

    def isOpened(self) -> bool:
        return self._opened

    def read(self):
        self.read_calls += 1
        if self._raise_on_read is not None and self.read_calls >= self._raise_on_read:
            raise RuntimeError("webcam USB disconnect")
        if not self._frames_ok:
            return False, None
        return True, self._frame

    def release(self) -> None:
        self.released = True


class _FakeCV2:
    def __init__(self, cap: _FakeCapture, *, use_imencode: bool = True):
        self.cap = cap
        self.use_imencode = use_imencode
        self.video_capture_calls: List[int] = []
        self.imwrite_calls: List[str] = []

    def VideoCapture(self, index: int):
        self.video_capture_calls.append(index)
        return self.cap

    def imencode(self, ext: str, frame: Any):
        if not self.use_imencode:
            raise AttributeError("imencode disabled in fake")
        return True, np.frombuffer(_make_jpeg_bytes(), dtype=np.uint8)

    def imwrite(self, path: str, frame: Any) -> bool:
        self.imwrite_calls.append(path)
        Path(path).write_bytes(_make_jpeg_bytes())
        return True


class _FakeModelManager:
    def __init__(self, answer: str = "I see a desk with a laptop.", status_code: int = 200, exc: Exception | None = None):
        self.ollama_host = "http://127.0.0.1:11434"
        self.acquired: List[str] = []
        self.post_calls: List[Dict[str, Any]] = []
        self._answer = answer
        self._status_code = status_code
        self._exc = exc

    def acquire_model(self, profile_key: str, dry_run: bool = False) -> Dict[str, Any]:
        self.acquired.append(profile_key)
        return {
            "model": "qwen2.5vl:7b",
            "active_model": "qwen2.5vl:7b",
            "requested_model": "qwen2.5vl:7b",
            "keep_alive": "2m",
            "num_ctx": 8192,
        }

    def get_model_num_ctx(self, model_name: str) -> int:
        return 8192

    def _http_post(self, url: str, **kwargs: Any):
        self.post_calls.append({"url": url, "kwargs": kwargs})
        if self._exc is not None:
            raise self._exc
        return SimpleNamespace(
            status_code=self._status_code,
            json=lambda: {"message": {"content": self._answer}},
        )


def test_import_and_init_never_open_camera_or_import_cv2(monkeypatch, tmp_path):
    called = []
    real_import = builtins.__import__

    def _guard_import(name, *args, **kwargs):
        if name == "cv2" or name.startswith("cv2."):
            called.append(name)
        return real_import(name, *args, **kwargs)

    sys.modules.pop("tools.camera_tool", None)
    sys.modules.pop("tools", None)
    monkeypatch.setattr(builtins, "__import__", _guard_import)

    import tools
    from tools.camera_tool import CameraTool, handle_camera_query

    tool = CameraTool(project_root=str(tmp_path))
    assert called == []
    assert tools.CameraTool is CameraTool
    assert tools.handle_camera_query is handle_camera_query
    assert "camera_snapshot" in tools.BUILTIN_TOOLS
    assert tools.BUILTIN_TOOLS["camera_snapshot"]["scopes"] == ("local_desktop",)


def test_remote_scopes_blocked_without_opening_camera(tmp_path):
    from tools.camera_tool import CameraTool

    cap = _FakeCapture()
    fake_cv2 = _FakeCV2(cap)
    fake_mm = _FakeModelManager()

    for scope in ("remote_web", "guest", "remote_host", ""):
        tool = CameraTool(
            project_root=str(tmp_path),
            model_manager=fake_mm,
            cv2_module=fake_cv2,
        )
        res = tool.capture_and_analyze("what is in front of the camera?", client_scope=scope)
        assert res["status"] == "blocked"
        assert res["error"] == "camera_scope_blocked"
        assert res["provider"] == "none"
        assert fake_cv2.video_capture_calls == []
        assert fake_mm.post_calls == []


def test_camera_disabled_via_config_blocks_camera_access(tmp_path):
    from tools.camera_tool import CameraTool

    (tmp_path / "config.json").write_text(
        json.dumps({"camera": {"enabled": False, "device_index": 0}}),
        encoding="utf-8",
    )
    cap = _FakeCapture()
    fake_cv2 = _FakeCV2(cap)
    fake_mm = _FakeModelManager()

    tool = CameraTool(project_root=str(tmp_path), model_manager=fake_mm, cv2_module=fake_cv2)
    res = tool.capture_and_analyze("look through my webcam", client_scope="local_desktop")
    assert res["status"] == "disabled"
    assert fake_cv2.video_capture_calls == []
    assert fake_mm.post_calls == []

    # Also verify injected config override works without file on disk
    tool2 = CameraTool(
        project_root=str(tmp_path / "empty_root"),
        config={"camera": {"enabled": False}},
        model_manager=fake_mm,
        cv2_module=fake_cv2,
    )
    res2 = tool2.capture_and_analyze("look through my webcam", client_scope="local_desktop")
    assert res2["status"] == "disabled"
    assert fake_cv2.video_capture_calls == []


def test_dry_run_skips_camera_and_models(tmp_path):
    from tools.camera_tool import handle_camera_query

    cap = _FakeCapture()
    fake_cv2 = _FakeCV2(cap)
    fake_mm = _FakeModelManager()
    coach = MagicMock()
    coach.is_enabled.return_value = True

    res = handle_camera_query(
        "what is on my desk using Gemini",
        client_scope="local_desktop",
        escalate_to_cloud=True,
        dry_run=True,
        project_root=str(tmp_path),
        model_manager=fake_mm,
        cloud_coach=coach,
        cv2_module=fake_cv2,
    )
    assert res["action"] == "camera_snapshot"
    assert res["status"] == "dry_run"
    assert res["provider"] == "none"
    assert res["escalated"] is False
    assert fake_cv2.video_capture_calls == []
    assert fake_mm.post_calls == []
    coach.analyze_image.assert_not_called()


def test_missing_cv2_returns_unavailable(monkeypatch, tmp_path):
    from tools.camera_tool import CameraTool

    real_import = builtins.__import__

    def _fail_cv2(name, *args, **kwargs):
        if name == "cv2" or name.startswith("cv2."):
            raise ImportError("No module named 'cv2'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fail_cv2)
    monkeypatch.delitem(sys.modules, "cv2", raising=False)

    tool = CameraTool(project_root=str(tmp_path), model_manager=_FakeModelManager())
    res = tool.capture_and_analyze("check camera", client_scope="local_desktop")
    assert res["status"] == "unavailable"
    assert res["provider"] == "none"


def test_unopened_webcam_returns_unavailable_and_releases(tmp_path):
    from tools.camera_tool import CameraTool

    cap = _FakeCapture(opened=False)
    fake_cv2 = _FakeCV2(cap)
    tool = CameraTool(project_root=str(tmp_path), model_manager=_FakeModelManager(), cv2_module=fake_cv2)

    res = tool.capture_and_analyze("check camera", client_scope="local_desktop")
    assert res["status"] == "unavailable"
    assert cap.released is True
    assert cap.read_calls == 0


def test_warmup_frames_and_guaranteed_release_on_read_exception(tmp_path):
    from tools.camera_tool import CameraTool

    # 1. Normal capture with warmup_frames=4 -> 5 reads total, released=True
    cap_ok = _FakeCapture(opened=True, frames_ok=True)
    fake_cv2_ok = _FakeCV2(cap_ok)
    tool_ok = CameraTool(
        project_root=str(tmp_path),
        config={"camera": {"enabled": True, "warmup_frames": 4}},
        model_manager=_FakeModelManager(),
        cv2_module=fake_cv2_ok,
    )
    res_ok = tool_ok.capture_and_analyze("what do you see?", client_scope="local_desktop")
    assert res_ok["status"] == "analyzed"
    assert cap_ok.read_calls == 5
    assert cap_ok.released is True

    # 2. Exception during read -> cap.release() MUST still run
    cap_err = _FakeCapture(opened=True, raise_on_read=3)
    fake_cv2_err = _FakeCV2(cap_err)
    tool_err = CameraTool(
        project_root=str(tmp_path),
        config={"camera": {"enabled": True, "warmup_frames": 4}},
        model_manager=_FakeModelManager(),
        cv2_module=fake_cv2_err,
    )
    res_err = tool_err.capture_and_analyze("what do you see?", client_scope="local_desktop")
    assert res_err["status"] == "error"
    assert cap_err.released is True


def test_temp_snapshot_cleanup_and_keep_snapshots_toggle(tmp_path):
    from tools.camera_tool import CameraTool

    cache_rel = "assets/camera_cache"
    cache_abs = tmp_path / cache_rel

    # Default keep_snapshots=False -> file deleted in finally
    cap1 = _FakeCapture()
    tool1 = CameraTool(
        project_root=str(tmp_path),
        config={"camera": {"enabled": True, "cache_dir": cache_rel, "keep_snapshots": False}},
        model_manager=_FakeModelManager(),
        cv2_module=_FakeCV2(cap1),
    )
    res1 = tool1.capture_and_analyze("describe my desk", client_scope="local_desktop")
    assert res1["status"] == "analyzed"
    assert res1["snapshot_path"] == ""
    assert list(cache_abs.glob("cam_*.jpg")) == []

    # keep_snapshots=True -> file retained cleanly
    cap2 = _FakeCapture()
    tool2 = CameraTool(
        project_root=str(tmp_path),
        config={"camera": {"enabled": True, "cache_dir": cache_rel, "keep_snapshots": True}},
        model_manager=_FakeModelManager(),
        cv2_module=_FakeCV2(cap2, use_imencode=False),
    )
    res2 = tool2.capture_and_analyze("describe my desk", client_scope="local_desktop")
    assert res2["status"] == "analyzed"
    assert res2["snapshot_path"]
    assert Path(res2["snapshot_path"]).is_file()
    assert Path(res2["snapshot_path"]).parent == cache_abs


def test_local_first_qwen25vl_flow_does_not_call_gemini(tmp_path):
    from tools.camera_tool import handle_camera_query

    cap = _FakeCapture()
    fake_cv2 = _FakeCV2(cap)
    fake_mm = _FakeModelManager(answer="There is a black mug on the desk.")
    coach = MagicMock()
    coach.is_enabled.return_value = True

    res = handle_camera_query(
        "what is on my desk?",
        client_scope="local_desktop",
        project_root=str(tmp_path),
        model_manager=fake_mm,
        cloud_coach=coach,
        cv2_module=fake_cv2,
    )
    assert res["action"] == "camera_snapshot"
    assert res["status"] == "analyzed"
    assert res["provider"] == "qwen2.5vl:7b"
    assert res["escalated"] is False
    assert "black mug" in res["vision_response"]
    assert "black mug" in res["voice_response"]
    assert fake_mm.acquired == ["vision"]
    assert len(fake_mm.post_calls) == 1
    sent_json = fake_mm.post_calls[0]["kwargs"]["json"]
    assert sent_json["model"] == "qwen2.5vl:7b"
    assert len(sent_json["messages"][0]["images"]) == 1
    coach.analyze_image.assert_not_called()


def test_explicit_gemini_escalation_via_real_cloud_coach_api(tmp_path, monkeypatch):
    from tools.camera_tool import handle_camera_query

    fake_client_calls: List[Dict[str, Any]] = []

    class _FakeGeminiClient:
        def __init__(self, api_key: str):
            self.api_key = api_key
            self.models = SimpleNamespace(generate_content=self._generate_content)

        def _generate_content(self, *, model: str, contents: Any, **kwargs: Any):
            fake_client_calls.append({"model": model, "contents": contents})
            return SimpleNamespace(text="Gemini sees a ceramic mug beside a mechanical keyboard.")

    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-123")
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={
            "cloud_coach": {
                "enabled": True,
                "backend": "ai_studio",
                "model": "gemini-3.8-flash",
            }
        },
        client_factory=lambda key: _FakeGeminiClient(key),
    )

    cap = _FakeCapture()
    fake_mm = _FakeModelManager(answer="Local sees a mug.")

    res = handle_camera_query(
        "look through my webcam and use Gemini for deeper visual analysis",
        client_scope="local_desktop",
        project_root=str(tmp_path),
        model_manager=fake_mm,
        cloud_coach=coach,
        cv2_module=_FakeCV2(cap),
    )
    assert res["status"] == "analyzed"
    assert res["provider"] == "gemini"
    assert res["escalated"] is True
    assert "mechanical keyboard" in res["voice_response"]
    assert len(fake_client_calls) == 1
    assert fake_client_calls[0]["model"] == "gemini-3.8-flash"
    assert len(fake_client_calls[0]["contents"]) == 2


def test_gemini_escalation_error_falls_back_gracefully_to_local(tmp_path, monkeypatch):
    from tools.camera_tool import handle_camera_query

    class _FailingGeminiClient:
        def __init__(self, api_key: str):
            self.models = SimpleNamespace(generate_content=self._generate_content)

        def _generate_content(self, **kwargs: Any):
            raise RuntimeError("429 RESOURCE_EXHAUSTED")

    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key-123")
    coach = CloudCoach(
        project_root=str(tmp_path),
        config={
            "cloud_coach": {
                "enabled": True,
                "backend": "ai_studio",
                "model": "gemini-3.8-flash",
            }
        },
        client_factory=lambda key: _FailingGeminiClient(key),
    )

    cap = _FakeCapture()
    fake_mm = _FakeModelManager(answer="Local sees a notebook on the desk.")

    res = handle_camera_query(
        "analyze this with deeper visual analysis",
        client_scope="local_desktop",
        escalate_to_cloud=True,
        project_root=str(tmp_path),
        model_manager=fake_mm,
        cloud_coach=coach,
        cv2_module=_FakeCV2(cap),
    )
    assert res["status"] == "analyzed"
    assert res["provider"] == "qwen2.5vl:7b"
    assert res["escalated"] is False
    assert "notebook" in res["voice_response"]


def test_gemini_escalation_skipped_when_cloud_coach_disabled(tmp_path):
    from tools.camera_tool import handle_camera_query

    coach = CloudCoach(
        project_root=str(tmp_path),
        config={"cloud_coach": {"enabled": False, "backend": "ai_studio"}},
    )
    cap = _FakeCapture()
    fake_mm = _FakeModelManager(answer="Local qwen2.5vl saw a lamp.")

    res = handle_camera_query(
        "use Gemini to inspect this",
        client_scope="local_desktop",
        escalate_to_cloud=True,
        project_root=str(tmp_path),
        model_manager=fake_mm,
        cloud_coach=coach,
        cv2_module=_FakeCV2(cap),
    )
    assert res["status"] == "analyzed"
    assert res["provider"] == "qwen2.5vl:7b"
    assert res["escalated"] is False
    assert "lamp" in res["voice_response"]


def test_camera_enabled_defaults_true_when_omitted_and_supports_mock_analyze_image(tmp_path):
    from tools.camera_tool import handle_camera_query

    (tmp_path / "config.json").write_text(json.dumps({}), encoding="utf-8")
    cap = _FakeCapture()
    fake_mm = MagicMock()
    fake_mm.acquire_model.return_value = {"active_model": "qwen2.5vl:7b"}
    fake_mm.analyze_image.return_value = {"vision_response": "Local mock saw a keyboard."}

    coach = MagicMock()
    coach.is_enabled.return_value = True
    coach.analyze_image.return_value = {"vision_response": "Gemini mock saw a Keychron Q1."}

    res = handle_camera_query(
        "use Gemini to identify my keyboard",
        client_scope="local_desktop",
        project_root=str(tmp_path),
        model_manager=fake_mm,
        cloud_coach=coach,
        cv2_module=_FakeCV2(cap),
    )
    assert res["status"] == "analyzed"
    assert res["provider"] == "gemini"
    assert res["escalated"] is True
    assert "Keychron Q1" in res["voice_response"]
    fake_mm.analyze_image.assert_called_once()
    coach.analyze_image.assert_called_once()


class _ResizeTrackingCV2:
    INTER_AREA = 3
    IMWRITE_JPEG_QUALITY = 1

    def __init__(self, cap: _FakeCapture):
        self.cap = cap
        self.resize_calls: List[Dict[str, Any]] = []
        self.imencode_calls: List[Dict[str, Any]] = []

    def VideoCapture(self, index: int):
        return self.cap

    def resize(self, frame: np.ndarray, dsize: tuple[int, int], interpolation: int | None = None) -> np.ndarray:
        new_w, new_h = dsize
        self.resize_calls.append({"in_shape": frame.shape, "dsize": dsize, "interpolation": interpolation})
        pil_img = Image.fromarray(frame).resize((new_w, new_h), Image.Resampling.BILINEAR)
        return np.asarray(pil_img)

    def imencode(self, ext: str, frame: np.ndarray, params: List[int] | None = None):
        self.imencode_calls.append({"ext": ext, "shape": frame.shape, "params": params})
        quality = 95
        if params and len(params) >= 2 and params[0] == self.IMWRITE_JPEG_QUALITY:
            quality = int(params[1])
        buf = io.BytesIO()
        Image.fromarray(frame).convert("RGB").save(buf, format="JPEG", quality=quality)
        return True, np.frombuffer(buf.getvalue(), dtype=np.uint8)


def test_camera_downscales_1920x1080_to_640_jpeg_quality80_and_logs_metrics(tmp_path, caplog):
    import base64
    import logging
    from tools.camera_tool import handle_camera_query

    cap = _FakeCapture()
    cap._frame = _make_dummy_frame(width=1920, height=1080)
    cv2_stub = _ResizeTrackingCV2(cap)
    fake_mm = _FakeModelManager(answer="I see a clean desk setup.")

    with caplog.at_level(logging.INFO, logger="tools.camera_tool"):
        res = handle_camera_query(
            "what do you see?",
            client_scope="local_desktop",
            project_root=str(tmp_path),
            model_manager=fake_mm,
            cv2_module=cv2_stub,
        )

    assert res["status"] == "analyzed"
    assert len(cv2_stub.resize_calls) == 1
    assert cv2_stub.resize_calls[0]["dsize"] == (640, 360)
    assert len(cv2_stub.imencode_calls) == 1
    assert cv2_stub.imencode_calls[0]["shape"] == (360, 640, 3)
    assert cv2_stub.imencode_calls[0]["params"] == [cv2_stub.IMWRITE_JPEG_QUALITY, 80]

    sent_b64 = fake_mm.post_calls[0]["kwargs"]["json"]["messages"][0]["images"][0]
    raw_jpg = base64.b64decode(sent_b64)
    decoded_img = Image.open(io.BytesIO(raw_jpg))
    assert decoded_img.format == "JPEG"
    assert decoded_img.width <= 640
    assert decoded_img.size == (640, 360)

    info_messages = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.INFO)
    assert "640x360" in info_messages
    assert str(len(raw_jpg)) in info_messages
    assert "s" in info_messages and ("ollama" in info_messages.lower() or "local vision" in info_messages.lower())


def test_camera_does_not_upscale_small_frame(tmp_path):
    import base64
    from tools.camera_tool import handle_camera_query

    cap = _FakeCapture()
    cap._frame = _make_dummy_frame(width=320, height=240)
    cv2_stub = _ResizeTrackingCV2(cap)
    fake_mm = _FakeModelManager(answer="Small frame ok.")

    res = handle_camera_query(
        "what do you see?",
        client_scope="local_desktop",
        project_root=str(tmp_path),
        model_manager=fake_mm,
        cv2_module=cv2_stub,
    )

    assert res["status"] == "analyzed"
    assert cv2_stub.resize_calls == []
    sent_b64 = fake_mm.post_calls[0]["kwargs"]["json"]["messages"][0]["images"][0]
    decoded_img = Image.open(io.BytesIO(base64.b64decode(sent_b64)))
    assert decoded_img.format == "JPEG"
    assert decoded_img.size == (320, 240)


def test_camera_local_vision_uses_at_least_90s_timeout(tmp_path):
    from tools.camera_tool import handle_camera_query

    cap = _FakeCapture()
    fake_mm = _FakeModelManager(answer="Cold load succeeded.")

    res = handle_camera_query(
        "describe my room",
        client_scope="local_desktop",
        project_root=str(tmp_path),
        model_manager=fake_mm,
        cv2_module=_FakeCV2(cap),
    )

    assert res["status"] == "analyzed"
    assert len(fake_mm.post_calls) == 1
    assert fake_mm.post_calls[0]["kwargs"]["timeout"] >= 90


