"""
Part 1 Acceptance & Regression Tests for `core/model_manager.py` and `docs/OLLAMA_VRAM_TUNING.md`.

All HTTP calls (`requests.get`, `requests.post`) are mocked; no live Ollama calls,
no screen capture hardware access, and no real logs/DB mutations.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.model_manager import MODEL_PROFILES, ModelManager
from core.vram_governor import get_vram_governor


def _make_tags_response(models: List[str]) -> MagicMock:
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"models": [{"name": m} for m in models]}
    return resp


def _make_manager(models: List[str] | None = None) -> ModelManager:
    tags_resp = _make_tags_response(models or ["qwen3:8b", "qwen3:14b", "qwen2.5vl:7b", "qwen3:1.7b"])
    with patch("core.model_manager.requests.get", return_value=tags_resp):
        return ModelManager(ollama_host="http://mock-ollama:11434")


def test_acquire_model_keeps_fast_chat_and_vision_coresident():
    mm = _make_manager()
    mm.current_loaded_model = "qwen3:8b"

    with patch.object(mm, "evict_model", wraps=mm.evict_model) as evict_spy, \
         patch("core.model_manager.requests.post") as mock_post:
        spec1 = mm.acquire_model("fast_chat", dry_run=False)
        spec2 = mm.acquire_model("vision", dry_run=False)
        spec3 = mm.acquire_model("fast_chat", dry_run=False)

    assert spec1["active_model"] == "qwen3:8b"
    assert spec2["active_model"] == "qwen2.5vl:7b"
    assert spec3["active_model"] == "qwen3:8b"
    assert evict_spy.call_count == 0
    assert mm.eviction_history == []
    assert mock_post.call_count == 0


@pytest.mark.parametrize(
    "profile_key,initial_model,expected_target,expect_evict",
    [
        ("heavy_research", "qwen3:8b", "qwen3:14b", True),
        ("heavy_research", "qwen2.5vl:7b", "qwen3:14b", True),
        ("heavy_research", "qwen3:14b", "qwen3:14b", False),
        ("heavy_research", "", "qwen3:14b", False),
        ("game_mode", "qwen3:8b", "qwen3:1.7b", True),
        ("game_mode", "qwen2.5vl:7b", "qwen3:1.7b", True),
        ("game_mode", "qwen3:1.7b", "qwen3:1.7b", False),
        ("fast_chat", "qwen3:14b", "qwen3:8b", False),
        ("vision", "qwen3:14b", "qwen2.5vl:7b", False),
    ],
)
def test_acquire_model_eviction_policy(profile_key, initial_model, expected_target, expect_evict):
    mm = _make_manager()
    mm.current_loaded_model = initial_model

    evict_resp = MagicMock(status_code=200)
    with patch("core.model_manager.requests.post", return_value=evict_resp) as mock_post, \
         patch.object(mm, "evict_model", wraps=mm.evict_model) as evict_spy:
        spec = mm.acquire_model(profile_key, dry_run=False)

    assert spec["active_model"] == expected_target
    assert mm.current_loaded_model == expected_target
    if expect_evict:
        evict_spy.assert_called_once_with(initial_model, dry_run=False)
        assert len(mm.eviction_history) == 1
        assert mm.eviction_history[0]["evicted"] == initial_model
        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["json"] == {"model": initial_model, "keep_alive": 0}
    else:
        assert evict_spy.call_count == 0
        assert mm.eviction_history == []
        assert mock_post.call_count == 0


@pytest.mark.parametrize("loaded_model", ["qwen3:8b", "qwen2.5vl:7b", "qwen3:14b"])
def test_set_game_mode_frees_vram_for_loaded_models(loaded_model):
    mm = _make_manager()
    mm.current_loaded_model = loaded_model

    evicted_payloads: List[Dict[str, Any]] = []

    def fake_post(url, json=None, timeout=None):
        evicted_payloads.append({"url": url, "json": json})
        return MagicMock(status_code=200)

    with patch("core.model_manager.requests.post", side_effect=fake_post), \
         patch.object(mm, "evict_model", wraps=mm.evict_model) as evict_spy:
        res = mm.set_game_mode(True, dry_run=False)

    assert res["status"] == "game_mode_enabled"
    assert res["active_model"] == "qwen3:1.7b"
    assert mm.game_mode_active is True
    evict_spy.assert_called_once_with(loaded_model, dry_run=False)
    assert any(
        p["url"].endswith("/api/generate")
        and p["json"] == {"model": loaded_model, "keep_alive": 0}
        for p in evicted_payloads
    )


def test_vram_auto_governor_flushes_vram_when_game_starts():
    gov = get_vram_governor()
    gov.stop()
    prev_state = {
        "gaming_lite_mode": gov.gaming_lite_mode,
        "pre_game_active": gov.pre_game_active,
        "active_games": list(gov.active_games),
        "active_pre_games": list(gov.active_pre_games),
        "override_mode": gov.override_mode,
    }

    ps_resp = MagicMock(status_code=200)
    ps_resp.json.return_value = {
        "models": [
            {"name": "qwen3:8b", "size_vram": 5_200_000_000},
            {"name": "qwen2.5vl:7b", "size_vram": 5_000_000_000},
        ]
    }
    posted: List[Dict[str, Any]] = []

    def fake_post(url, json=None, timeout=None):
        posted.append({"url": url, "json": json})
        return MagicMock(status_code=200)

    fake_game = SimpleNamespace(
        pid=43210,
        info={"pid": 43210, "name": "VALORANT-Win64-Shipping.exe", "ppid": 1},
    )

    try:
        gov.reload_config(
            {
                "mode": "auto",
                "watched_processes": ["VALORANT-Win64-Shipping.exe"],
                "allow_large_vram_bypass": False,
            }
        )
        gov.gaming_lite_mode = False
        gov.pre_game_active = False
        gov.active_games = []
        gov.active_pre_games = []

        with patch("core.vram_governor.psutil.process_iter", return_value=[fake_game]), \
             patch("core.vram_governor.requests.get", return_value=ps_resp), \
             patch("core.vram_governor.requests.post", side_effect=fake_post), \
             patch.object(gov, "_apply_gaming_process_limits", return_value={}):
            gov.step_cycle(dry_run=False)

        assert gov.is_gaming_lite_mode() is True
        flushed_models = {p["json"]["model"] for p in posted if p["json"] and p["json"].get("keep_alive") == 0}
        assert {"qwen3:8b", "qwen2.5vl:7b", "qwen3:14b", "nomic-embed-text"}.issubset(flushed_models)
    finally:
        gov.stop()
        with patch("core.vram_governor.requests.get", return_value=ps_resp), \
             patch("core.vram_governor.requests.post", side_effect=fake_post):
            gov.set_override_mode(prev_state["override_mode"], dry_run=True)
        gov.gaming_lite_mode = prev_state["gaming_lite_mode"]
        gov.pre_game_active = prev_state["pre_game_active"]
        gov.active_games = prev_state["active_games"]
        gov.active_pre_games = prev_state["active_pre_games"]


def test_consistent_num_ctx_across_acquire_analyze_locate_and_plan(tmp_path):
    mm = _make_manager(["qwen3:8b", "qwen3:14b", "qwen2.5vl:7b", "qwen3:1.7b"])

    expected_vision_ctx = mm.get_model_num_ctx("qwen2.5vl:7b")
    expected_chat_ctx = mm.get_model_num_ctx("qwen3:8b")
    assert expected_vision_ctx == 8192
    assert expected_chat_ctx == 8192
    assert mm.get_model_num_ctx("qwen3:14b") == 8192
    assert mm.get_model_num_ctx("qwen3:1.7b") == 2048

    # 1. acquire_model sets spec["num_ctx"] consistently
    assert mm.acquire_model("vision", dry_run=True)["num_ctx"] == expected_vision_ctx
    assert mm.acquire_model("fast_chat", dry_run=True)["num_ctx"] == expected_chat_ctx
    assert mm.acquire_model("heavy_research", dry_run=True)["num_ctx"] == 8192
    assert mm.acquire_model("game_mode", dry_run=True)["num_ctx"] == 2048

    captured_payloads: List[Dict[str, Any]] = []

    def fake_post(url, json=None, timeout=None, **_kwargs):
        captured_payloads.append(json)
        model = (json or {}).get("model", "")
        if "messages" in (json or {}):
            content = (json["messages"][-1].get("content") or "")
            if '"mark_id"' in content:
                reply = '{"mark_id": 2, "reason": "matched"}'
            elif "allowed_action" in content or "allowed_action" in str(json["messages"][0].get("content", "")):
                reply = '{"thought": "ok", "action": "wait", "args": {"seconds": 1}}'
            else:
                reply = "I see a test window."
            resp = MagicMock(status_code=200)
            resp.json.return_value = {"message": {"content": reply}}
            return resp
        return MagicMock(status_code=200)

    som_img_path = tmp_path / "som_test.png"
    Image.new("RGB", (120, 80), color=(30, 40, 50)).save(som_img_path)
    sample_img = Image.new("RGB", (120, 80), color=(15, 25, 35))
    marks = {
        1: {"id": 1, "name": "Cancel", "center_x": 20, "center_y": 20},
        2: {"id": 2, "name": "Gear", "center_x": 90, "center_y": 20},
    }

    with patch("core.model_manager.requests.post", side_effect=fake_post):
        # 2. analyze_screen (qwen2.5vl:7b)
        res_analyze = mm.analyze_screen("Describe screen", screenshot_img=sample_img)
        assert res_analyze["status"] == "analyzed"

        # 3. locate_ui_mark (qwen2.5vl:7b)
        res_locate = mm.locate_ui_mark(
            "Open settings cog",
            marks,
            som_image_path=str(som_img_path),
            dry_run=False,
        )
        assert res_locate["status"] == "located"
        assert res_locate["mark_id"] == 2

        # 4. plan_ubuntu_vision_step (qwen2.5vl:7b)
        res_plan_vlm = mm.plan_ubuntu_vision_step(
            "Wait briefly",
            som_image_b64="AAAA_FAKE_B64",
            catalog_text="[2] Gear (button) @ (90, 20)",
        )
        assert res_plan_vlm is not None
        assert res_plan_vlm["model_used"] == "qwen2.5vl:7b"

        # 5. plan_ubuntu_vision_step fallback (qwen3:8b)
        mm.available_models = ["qwen3:8b"]
        res_plan_txt = mm.plan_ubuntu_vision_step(
            "Wait briefly",
            som_image_b64="AAAA_FAKE_B64",
            catalog_text="[2] Gear (button) @ (90, 20)",
        )
        assert res_plan_txt is not None
        assert res_plan_txt["model_used"] == "qwen3:8b"

    chat_calls = [p for p in captured_payloads if isinstance(p, dict) and "messages" in p]
    assert len(chat_calls) == 4
    vlm_ctxs = [p["options"]["num_ctx"] for p in chat_calls if p["model"] == "qwen2.5vl:7b"]
    chat_ctxs = [p["options"]["num_ctx"] for p in chat_calls if p["model"] == "qwen3:8b"]
    assert len(vlm_ctxs) == 3
    assert all(ctx == expected_vision_ctx for ctx in vlm_ctxs)
    assert chat_ctxs == [expected_chat_ctx]


def test_is_model_available_caches_tags_for_30_seconds():
    clock = {"now": 1000.0}
    tags_calls = {"count": 0}

    def fake_monotonic() -> float:
        return clock["now"]

    def fake_get(url, timeout=None):
        if str(url).endswith("/api/tags"):
            tags_calls["count"] += 1
        return _make_tags_response(["qwen3:8b", "qwen2.5vl:7b"])

    with patch("core.model_manager.time.monotonic", side_effect=fake_monotonic), \
         patch("core.model_manager.requests.get", side_effect=fake_get):
        mm = ModelManager(ollama_host="http://mock-ollama:11434")
        assert tags_calls["count"] == 1

        # Multiple calls within 30s must NOT re-query /api/tags
        clock["now"] = 1005.0
        assert mm.is_model_available("qwen2.5vl:7b") is True
        clock["now"] = 1015.0
        assert mm.is_model_available("qwen3:8b") is True
        clock["now"] = 1029.9
        assert mm.is_model_available("qwen3:14b") is False
        assert tags_calls["count"] == 1

        # Advancing past 30s triggers a single refresh
        clock["now"] = 1030.1
        assert mm.is_model_available("qwen2.5vl:7b") is True
        assert tags_calls["count"] == 2

        # Subsequent call within the new 30s window stays cached
        clock["now"] = 1045.0
        assert mm.is_model_available("qwen3:8b") is True
        assert tags_calls["count"] == 2


def test_check_gpu_residency_warns_only_when_not_100_percent_gpu(caplog):
    mm = _make_manager()

    partial_ps = MagicMock(status_code=200)
    partial_ps.json.return_value = {
        "models": [
            {"name": "qwen2.5vl:7b", "size": 6_000_000_000, "size_vram": 4_500_000_000},
        ]
    }
    with caplog.at_level(logging.WARNING, logger="core.model_manager"), \
         patch("core.model_manager.requests.get", return_value=partial_ps):
        res_partial = mm.check_gpu_residency(force=True)

    assert len(res_partial) == 1
    assert res_partial[0]["fully_on_gpu"] is False
    assert res_partial[0]["gpu_percent"] == 75.0
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "75.0%" in warnings[0]
    assert "OLLAMA_MAX_LOADED_MODELS=3" in warnings[0]
    assert "OLLAMA_FLASH_ATTENTION=1" in warnings[0]
    assert "OLLAMA_KV_CACHE_TYPE=q8_0" in warnings[0]

    caplog.clear()
    full_ps = MagicMock(status_code=200)
    full_ps.json.return_value = {
        "models": [
            {"name": "qwen2.5vl:7b", "size": 6_000_000_000, "size_vram": 6_000_000_000},
            {"name": "qwen3:8b", "size": 5_200_000_000, "size_vram": 5_200_000_000},
        ]
    }
    with caplog.at_level(logging.WARNING, logger="core.model_manager"), \
         patch("core.model_manager.requests.get", return_value=full_ps):
        res_full = mm.check_gpu_residency(force=True)

    assert len(res_full) == 2
    assert all(item["fully_on_gpu"] is True for item in res_full)
    assert all(item["gpu_percent"] == 100.0 for item in res_full)
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_ollama_vram_tuning_doc_exists_and_documents_env_vars():
    doc_path = os.path.join(PROJECT_ROOT, "docs", "OLLAMA_VRAM_TUNING.md")
    assert os.path.isfile(doc_path)
    with open(doc_path, "r", encoding="utf-8") as f:
        content = f.read()

    assert "OLLAMA_MAX_LOADED_MODELS=3" in content or (
        "OLLAMA_MAX_LOADED_MODELS" in content and "3" in content
    )
    assert "OLLAMA_FLASH_ATTENTION=1" in content or (
        "OLLAMA_FLASH_ATTENTION" in content and "1" in content
    )
    assert "OLLAMA_KV_CACHE_TYPE=q8_0" in content or (
        "OLLAMA_KV_CACHE_TYPE" in content and "q8_0" in content
    )
    # Verify literal env var assignment examples are present as well
    assert "OLLAMA_MAX_LOADED_MODELS=3" in content
    assert "OLLAMA_FLASH_ATTENTION=1" in content
    assert "OLLAMA_KV_CACHE_TYPE=q8_0" in content
