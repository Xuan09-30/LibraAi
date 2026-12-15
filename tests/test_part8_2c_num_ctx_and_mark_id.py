import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.briefing import BriefingAndWorkspaces
from core.llm import LocalLLM
from core.model_manager import (
    DEFAULT_NUM_CTX,
    MODEL_NUM_CTX,
    OLLAMA_NUM_CTX_DEFAULT,
    OLLAMA_NUM_CTX_GAMING,
    ModelManager,
)
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from ui.spotlight_bar import SpotlightBar


def _make_mm():
    tags_resp = MagicMock(status_code=200)
    tags_resp.json.return_value = {"models": [{"name": "qwen3:8b"}, {"name": "qwen2.5vl:7b"}]}
    sess = MagicMock()
    sess.get.return_value = tags_resp
    with patch("core.model_manager.ModelManager.check_gpu_residency", return_value=[]):
        mm = ModelManager(ollama_host="http://127.0.0.1:11434", session=sess)
    return mm, sess


def test_shared_num_ctx_constants_and_config_override(tmp_path):
    assert OLLAMA_NUM_CTX_DEFAULT == 8192
    assert OLLAMA_NUM_CTX_GAMING == 2048
    assert DEFAULT_NUM_CTX == OLLAMA_NUM_CTX_DEFAULT
    assert MODEL_NUM_CTX["qwen3:8b"] == 8192
    assert MODEL_NUM_CTX["qwen2.5vl:7b"] == 8192
    assert MODEL_NUM_CTX["qwen3:1.7b"] == 2048

    assert ModelManager.get_model_num_ctx("qwen3:8b") == 8192
    assert ModelManager.get_model_num_ctx("qwen2.5vl:7b") == 8192
    assert ModelManager.get_model_num_ctx("qwen3:1.7b") == 2048

    # Config override dict & config.local.json preserved
    assert ModelManager.get_model_num_ctx("qwen3:8b", config_override={"num_ctx": 16384}) == 16384
    cfg_dir = tmp_path / "proj"
    cfg_dir.mkdir()
    (cfg_dir / "config.local.json").write_text(
        json.dumps({"ollama": {"num_ctx": 12288}}),
        encoding="utf-8",
    )
    assert ModelManager.get_model_num_ctx("qwen3:8b", project_root=str(cfg_dir)) == 12288
    assert ModelManager.get_model_num_ctx("qwen3:1.7b", project_root=str(cfg_dir)) == 2048


def test_all_ollama_callers_pass_consistent_num_ctx(tmp_path):
    # 1. ModelManager.plan_ubuntu_vision_step + strengthened integer mark_id prompt
    mm, sess = _make_mm()
    ok_resp = MagicMock(status_code=200)
    ok_resp.iter_lines.return_value = [
        json.dumps({"message": {"content": '{"thought": "Click tab", "action": "click", "args": {"mark_id": 2}}'}, "done": True})
    ]
    sess.post.return_value = ok_resp
    res = mm.plan_ubuntu_vision_step("open web browser", som_image_b64="ZmFrZQ==", catalog_text="[2] New Tab (button) @ (89, 38)")
    assert res["action"] == "click"
    sent_payload = sess.post.call_args.kwargs["json"]
    assert sent_payload["options"]["num_ctx"] == 8192
    sys_prompt = sent_payload["messages"][0]["content"]
    assert "plain integer" in sys_prompt
    assert "NEVER return a bracketed label string" in sys_prompt

    # 2. LocalLLM._warmup_model passes 8192 num_ctx
    fake_llm = LocalLLM.__new__(LocalLLM)
    fake_llm.host = "http://127.0.0.1:11434"
    fake_llm.models = {"chat": "qwen3:8b"}
    fake_llm.vram_governor = None
    with patch("core.llm.requests.post") as mock_post:
        fake_llm._warmup_model()
        assert mock_post.call_count == 1
        assert mock_post.call_args.kwargs["json"]["options"]["num_ctx"] == 8192

    # 3. BriefingAndWorkspaces passes 8192 num_ctx
    fake_brief = BriefingAndWorkspaces.__new__(BriefingAndWorkspaces)
    fake_brief.llm = SimpleNamespace(host="http://127.0.0.1:11434", models={"chat": "qwen3:8b"})
    fake_brief._is_pre_game_active = lambda: False
    with patch("core.briefing.requests.post") as mock_post:
        mock_post.return_value = MagicMock(
            status_code=200,
            json=lambda: {"message": {"content": "• Bullet 1\n• Bullet 2\n• Bullet 3"}},
        )
        out = fake_brief._synthesize_bullets_with_llm({"city": "KL", "weather": {}, "reminders": {}, "system": {}})
        assert len(out) == 3
        assert mock_post.call_args.kwargs["json"]["options"]["num_ctx"] == 8192

    # 4. SpotlightBar._resolve_ollama_model_and_options passes 8192 normal / 2048 gaming
    fake_sb = SpotlightBar.__new__(SpotlightBar)
    fake_gov = SimpleNamespace(is_gaming_lite_mode=lambda: False, cpu_model="qwen3:1.7b", max_cpu_threads=2)
    with patch("core.vram_governor.get_vram_governor", return_value=fake_gov):
        m_norm, opts_norm = fake_sb._resolve_ollama_model_and_options()
        assert m_norm == "qwen3:8b"
        assert opts_norm["num_ctx"] == 8192

    fake_gov_gaming = SimpleNamespace(is_gaming_lite_mode=lambda: True, cpu_model="qwen3:1.7b", max_cpu_threads=2)
    with patch("core.vram_governor.get_vram_governor", return_value=fake_gov_gaming):
        m_game, opts_game = fake_sb._resolve_ollama_model_and_options()
        assert m_game == "qwen3:1.7b"
        assert opts_game["num_ctx"] == 2048


def test_parse_mark_id_and_real_vlm_bracketed_string_resolution():
    # Exact real VLM string observed in Part 8.1
    assert UbuntuAutonomousAgent._parse_mark_id("[2] [2] New Tab (button) @ (89, 38)") == 2
    assert UbuntuAutonomousAgent._parse_mark_id("[12] Search") == 12
    assert UbuntuAutonomousAgent._parse_mark_id("5") == 5
    assert UbuntuAutonomousAgent._parse_mark_id("  7 ") == 7
    assert UbuntuAutonomousAgent._parse_mark_id(3) == 3
    assert UbuntuAutonomousAgent._parse_mark_id(3.0) == 3

    # Invalid, bool, zero, negative, non-leading brackets
    for bad in (True, False, None, 0, -1, -5, "0", "-2", "[-2] Bad", "[0] Zero", "Search", "click [2]", "", "   ", 2.5):
        assert UbuntuAutonomousAgent._parse_mark_id(bad) is None, f"Expected None for {bad!r}"

    obs = {
        "native_size": (1280, 720),
        "vision_size": (1280, 720),
        "vision_scale": 1.0,
        "marks": {
            2: {"name": "New Tab", "type": "button", "center_x": 89, "center_y": 38, "bbox": [75, 25, 28, 26]},
        },
        "ocr_items": [],
    }
    resolved = UbuntuAutonomousAgent._resolve_pointer_target(
        "click",
        {"mark_id": "[2] [2] New Tab (button) @ (89, 38)"},
        obs,
    )
    assert resolved["resolved"] is True
    assert resolved["x"] == 89
    assert resolved["y"] == 38
    assert resolved["mark_id"] == 2
    assert resolved["coord_source"] == "mark_id"
