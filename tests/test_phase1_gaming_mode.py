import json
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.audio_capture import AudioDucker
from core.kokoro_tts import KokoroTTS
from core.llm import LocalLLM
from core.model_manager import ModelManager
from core.spatial import SpatialGroundingEngine
from core.stt import SpeechToText
from core.tts import AdaptiveTTS, TextToSpeech
from core.vram_governor import VRAMAutoGovernor, get_vram_governor
from tools.gui_control import GUIControlAgent


class FakeProc:
    """Minimal psutil.Process double supporting AccessDenied and priority tracking."""

    def __init__(self, pid: int, name: str, ppid: int = 1, rss_mb: int = 500, deny_mem: bool = False, deny_nice: bool = False, initial_nice: int = 0):
        self.pid = pid
        self.info = {"pid": pid, "name": name, "ppid": ppid}
        self._rss_bytes = rss_mb * 1024 * 1024
        self._deny_mem = deny_mem
        self._deny_nice = deny_nice
        self._nice = initial_nice
        self.nice_history = []

    def memory_info(self):
        if self._deny_mem:
            raise psutil.AccessDenied(self.pid)
        return SimpleNamespace(rss=self._rss_bytes)

    def nice(self, value=None):
        if self._deny_nice:
            raise psutil.AccessDenied(self.pid)
        if value is None:
            return self._nice
        self._nice = value
        self.nice_history.append(value)
        return self._nice


@pytest.fixture(autouse=True)
def reset_governor_singleton():
    """Ensures every test starts and ends with a clean VRAMAutoGovernor state."""
    gov = get_vram_governor()
    gov.stop()
    gov.reload_config({
        "mode": "auto",
        "watched_processes": ["VALORANT-Win64-Shipping.exe", "VALORANT.exe"],
        "pre_game_processes": ["RiotClientServices.exe"],
        "cpu_model": "qwen3:1.7b",
        "cpu_model_keep_alive": "0s",
        "heavy_request_policy": "defer",
        "whisper_light_model": "small",
        "max_cpu_threads": 2,
        "allow_large_vram_bypass": False,
        "status_log_interval_sec": 30.0,
    })
    gov.gaming_lite_mode = False
    gov.pre_game_active = False
    gov.active_games = []
    gov.active_pre_games = []
    gov._limits_applied = False
    gov.current_priority_label = "NORMAL"
    gov._saved_ollama_priorities.clear()
    gov._saved_self_priority = None
    yield gov
    gov.set_override_mode("auto", dry_run=True)
    gov.gaming_lite_mode = False
    gov.pre_game_active = False
    gov.active_games = []
    gov.active_pre_games = []
    gov._limits_applied = False
    gov.current_priority_label = "NORMAL"


def test_valorant_and_custom_watchlist_detection_with_access_denied(reset_governor_singleton):
    gov = reset_governor_singleton
    gov.reload_config({
        "watched_processes": ["VALORANT-Win64-Shipping.exe", "VALORANT.exe", "MyCustomFPS.exe"],
    })

    # Vanguard denies memory_info() on VALORANT-Win64-Shipping.exe -> must still detect cleanly!
    valo_proc = FakeProc(pid=4242, name="VALORANT-Win64-Shipping.exe", deny_mem=True)
    with patch("core.vram_governor.psutil.process_iter", return_value=[valo_proc]):
        gov.step_cycle(dry_run=True)
        assert gov.is_gaming_lite_mode() is True
        assert gov.get_mode_name() == "GAMING_LIGHT"
        assert "valorant-win64-shipping.exe" in gov.active_games

    # Game exits -> normal mode restored automatically
    with patch("core.vram_governor.psutil.process_iter", return_value=[]):
        gov.step_cycle(dry_run=True)
        assert gov.is_gaming_lite_mode() is False
        assert gov.get_mode_name() == "NORMAL"
        assert gov.active_games == []

    # Custom configured watch-list game triggers gaming mode
    custom_proc = FakeProc(pid=5555, name="MyCustomFPS.exe", rss_mb=80)
    with patch("core.vram_governor.psutil.process_iter", return_value=[custom_proc]):
        gov.step_cycle(dry_run=True)
        assert gov.is_gaming_lite_mode() is True
        assert "mycustomfps.exe" in gov.active_games


def test_riot_client_pre_game_only_unloads_gpu_without_staying_in_light_mode(reset_governor_singleton):
    gov = reset_governor_singleton
    riot_proc = FakeProc(pid=1001, name="RiotClientServices.exe", rss_mb=120)
    valo_proc = FakeProc(pid=1002, name="VALORANT-Win64-Shipping.exe", deny_mem=True)

    flushed_calls = []
    with patch.object(gov, "flush_vram_for_gaming", side_effect=lambda dry_run=False: flushed_calls.append(dry_run) or {}):
        # 1. Riot Client open, no game running -> PRE_GAME only: unloads GPU, NOT in light mode
        with patch("core.vram_governor.psutil.process_iter", return_value=[riot_proc]):
            gov.step_cycle(dry_run=True)
            assert gov.is_pre_game_mode() is True
            assert gov.is_gaming_lite_mode() is False
            assert gov.get_mode_name() == "PRE_GAME"
            assert len(flushed_calls) == 1

        # 2. Valorant launches -> enters full GAMING_LIGHT mode
        with patch("core.vram_governor.psutil.process_iter", return_value=[riot_proc, valo_proc]):
            gov.step_cycle(dry_run=True)
            assert gov.is_gaming_lite_mode() is True
            assert gov.get_mode_name() == "GAMING_LIGHT"
            assert len(flushed_calls) == 2

        # 3. Valorant exits while Riot Client stays open -> exits light mode back to PRE_GAME (no warmup yet)
        with patch("core.vram_governor.psutil.process_iter", return_value=[riot_proc]):
            gov.step_cycle(dry_run=True)
            assert gov.is_gaming_lite_mode() is False
            assert gov.is_pre_game_mode() is True
            assert gov.get_mode_name() == "PRE_GAME"

        # 4. Riot Client closes -> NORMAL mode
        with patch("core.vram_governor.psutil.process_iter", return_value=[]):
            gov.step_cycle(dry_run=True)
            assert gov.is_gaming_lite_mode() is False
            assert gov.is_pre_game_mode() is False
            assert gov.get_mode_name() == "NORMAL"


def test_flush_vram_unloads_all_models_by_default_and_respects_opt_in_bypass(reset_governor_singleton):
    gov = reset_governor_singleton

    mock_ps_resp = MagicMock(status_code=200)
    mock_ps_resp.json.return_value = {
        "models": [
            {"name": "qwen3:8b", "size_vram": 5_400_000_000},
            {"name": "nomic-embed-text:latest", "size_vram": 320_000_000},
            {"name": "qwen2.5vl:7b", "size_vram": 4_900_000_000},
        ]
    }
    mock_gen_resp = MagicMock(status_code=200)

    # Default: allow_large_vram_bypass=False -> ALL models including qwen3:8b get keep_alive=0
    posted_payloads = []
    def fake_post(url, json=None, timeout=None):
        posted_payloads.append((url, json))
        return mock_gen_resp

    with patch("core.vram_governor.requests.get", return_value=mock_ps_resp), \
         patch("core.vram_governor.requests.post", side_effect=fake_post):
        res = gov.flush_vram_for_gaming(dry_run=False)
        assert res["qwen3:8b"] == "flushed"
        assert res["nomic-embed-text:latest"] == "flushed"
        qwen_evicts = [p for _, p in posted_payloads if p and p.get("model") == "qwen3:8b"]
        assert len(qwen_evicts) == 1 and qwen_evicts[0]["keep_alive"] == 0

    # Opt-in allow_large_vram_bypass=True with >=11.5 GB VRAM -> keeps qwen3:8b, evicts secondary models
    posted_payloads.clear()
    gov.reload_config({"allow_large_vram_bypass": True})
    fake_torch = SimpleNamespace(
        cuda=SimpleNamespace(
            is_available=lambda: True,
            get_device_properties=lambda idx: SimpleNamespace(total_memory=16 * (1024 ** 3)),
            empty_cache=lambda: None,
        )
    )
    with patch.dict(sys.modules, {"torch": fake_torch}), \
         patch("core.vram_governor.requests.get", return_value=mock_ps_resp), \
         patch("core.vram_governor.requests.post", side_effect=fake_post):
        res_opt = gov.flush_vram_for_gaming(dry_run=False)
        assert "qwen3:8b" not in res_opt
        assert res_opt["qwen2.5vl:7b"] == "flushed"


def test_priority_lowering_for_libra_and_ollama_runners_and_thread_cap(reset_governor_singleton):
    gov = reset_governor_singleton
    assert gov.max_cpu_threads == 2

    self_fake = FakeProc(pid=os.getpid(), name="python.exe", initial_nice=0)
    ollama_main = FakeProc(pid=7001, name="ollama.exe", ppid=1, initial_nice=0)
    ollama_runner = FakeProc(pid=7002, name="ollama_llama_server.exe", ppid=7001, initial_nice=0)
    ollama_child = FakeProc(pid=7003, name="runner.exe", ppid=7001, initial_nice=0)
    protected_proc = FakeProc(pid=7004, name="VALORANT-Win64-Shipping.exe", deny_nice=True, deny_mem=True)

    pid_map = {
        self_fake.pid: self_fake,
        7001: ollama_main,
        7002: ollama_runner,
        7003: ollama_child,
        7004: protected_proc,
    }
    gov._self_proc = self_fake

    prev_omp = os.environ.get("OMP_NUM_THREADS")
    with patch("core.vram_governor.psutil.process_iter", return_value=list(pid_map.values())), \
         patch("core.vram_governor.psutil.Process", side_effect=lambda pid=None: pid_map[pid or os.getpid()]):
        enter_res = gov._apply_gaming_process_limits(dry_run=False)
        below_val = gov._below_normal_priority()
        assert self_fake._nice == below_val
        assert ollama_main._nice == below_val
        assert ollama_runner._nice == below_val
        assert ollama_child._nice == below_val
        assert set(enter_res["ollama_pids_lowered"]) == {7001, 7002, 7003}
        assert os.environ.get("OMP_NUM_THREADS") == "2"
        assert os.environ.get("MKL_NUM_THREADS") == "2"

        restore_res = gov._restore_normal_process_limits(dry_run=False)
        assert self_fake._nice == 0
        assert ollama_main._nice == 0
        assert ollama_runner._nice == 0
        assert ollama_child._nice == 0
        assert set(restore_res["ollama_pids_restored"]) == {7001, 7002, 7003}
        assert os.environ.get("OMP_NUM_THREADS") == prev_omp


def test_on_demand_cpu_model_and_heavy_route_deferral(reset_governor_singleton):
    gov = reset_governor_singleton
    llm = LocalLLM()

    # Activate gaming mode manually (dry_run)
    gov.set_override_mode("on", dry_run=True)
    assert gov.is_gaming_lite_mode() is True

    # 1. Heavy routes defer cleanly with zero GPU calls
    deep_res = llm.plan("Do a deep research on solid state batteries", dry_run=True)
    assert deep_res["status"] == "deferred_for_gaming"
    assert deep_res["voice_response"] == "I'll handle that after your game."

    screen_res = llm.plan("What is on my screen right now?", dry_run=True)
    assert screen_res["status"] == "deferred_for_gaming"
    assert screen_res["voice_response"] == "I'll handle that after your game."

    # 2. Light chat routes to on-demand CPU model (qwen3:1.7b, num_gpu=0, num_thread=2, keep_alive=0s)
    llm.model_mgr.available_models = ["qwen3:8b", "qwen3:1.7b"]
    captured = {}

    def fake_session_post(self_sess, url, json=None, timeout=None, stream=False):
        captured["url"] = url
        captured["payload"] = json
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"message": {"content": "Quick CPU reply."}}
        return resp

    with patch("requests.Session.post", new=fake_session_post):
        out = llm.call_ollama("qwen3:8b", "What is 2+2?")
        assert out == "Quick CPU reply."
        assert captured["payload"]["model"] == "qwen3:1.7b"
        assert captured["payload"]["keep_alive"] == "0s"
        assert captured["payload"]["options"]["num_gpu"] == 0
        assert captured["payload"]["options"]["num_thread"] == 2

    # 3. If cpu_model is NOT installed locally, defers cleanly without calling Ollama
    llm.model_mgr.available_models = ["qwen3:8b"]
    with patch("requests.Session.post", side_effect=AssertionError("Should not call Ollama when CPU model missing")):
        out_missing = llm.call_ollama("qwen3:8b", "Tell me a joke")
        assert out_missing == "I'll handle that after your game."

    # 4. SemanticMemory.embed_text skips GPU embedding calls in gaming mode
    with patch("core.memory.requests.post", side_effect=AssertionError("Should not call /api/embeddings in gaming mode")):
        emb = llm.memory.embed_text("remember my favorite color")
        assert len(emb) == llm.memory.dim
        assert all(v == 0.0 for v in emb)


def test_game_starts_mid_inference_clean_unload_and_deferral(reset_governor_singleton):
    """
    Refinement #6: Simulate a game starting while GPU inference is actively in-flight
    (both blocking call_ollama and streaming stream_response_sentences).
    Verifies clean abort, GPU unload (keep_alive=0), deferral reply, and zero crashes.
    """
    gov = reset_governor_singleton
    llm = LocalLLM()
    gov.stop()  # Drive step_cycle() deterministically without 2s poller racing with mocks

    # --- Part A: Blocking call_ollama interrupted mid-flight ---
    started_evt = threading.Event()
    aborted_evt = threading.Event()
    result_holder = {}
    unload_calls = []

    def slow_post(self_sess, url, json=None, timeout=None, stream=False):
        started_evt.set()
        # Wait until governor listener closes the session / triggers abort
        aborted_evt.wait(timeout=3.0)
        raise ConnectionError("Session closed due to gaming mode abort")

    orig_close = MagicMock()
    def fake_close(self_sess):
        orig_close()
        aborted_evt.set()

    def run_blocking_inference():
        result_holder["reply"] = llm.call_ollama("qwen3:8b", "Explain quantum chromodynamics in detail")

    valo_proc = FakeProc(pid=8888, name="VALORANT-Win64-Shipping.exe", deny_mem=True)

    def fake_ollama_unload(url, json=None, timeout=None):
        if json and json.get("keep_alive") == 0:
            unload_calls.append(json.get("model"))
        return MagicMock(status_code=200)

    mock_ps = MagicMock(status_code=200)
    mock_ps.json.return_value = {"models": [{"name": "qwen3:8b"}]}

    with patch("requests.Session.post", new=slow_post), \
         patch("requests.Session.close", new=fake_close), \
         patch("core.vram_governor.psutil.process_iter", return_value=[valo_proc]), \
         patch("core.vram_governor.requests.get", return_value=mock_ps), \
         patch("core.vram_governor.requests.post", side_effect=fake_ollama_unload), \
         patch.object(gov, "_apply_gaming_process_limits", return_value={}):
        t = threading.Thread(target=run_blocking_inference)
        t.start()
        assert started_evt.wait(timeout=2.0), "Inference should have started"

        # Valorant starts mid-inference!
        gov.step_cycle(dry_run=False)
        t.join(timeout=3.0)
        assert not t.is_alive(), "Inference thread should exit cleanly"

    assert result_holder["reply"] == "I'll handle that after your game."
    assert "qwen3:8b" in unload_calls
    assert gov.is_gaming_lite_mode() is True

    # Reset back to normal for Part B
    with patch("core.vram_governor.psutil.process_iter", return_value=[]), \
         patch.object(gov, "_restore_normal_process_limits", return_value={}):
        gov.step_cycle(dry_run=True)
    assert gov.is_gaming_lite_mode() is False

    # --- Part B: Streaming inference interrupted mid-stream ---
    stream_started = threading.Event()
    stream_continue = threading.Event()
    yielded_chunks = []

    class FakeStreamResp:
        status_code = 200
        def iter_lines(self, decode_unicode=True):
            yield json.dumps({"message": {"content": "Starting answer..."}, "done": False})
            stream_started.set()
            stream_continue.wait(timeout=3.0)
            yield json.dumps({"message": {"content": " more GPU tokens that should be cut."}, "done": True})

    def run_streaming_inference():
        for chunk in llm.stream_response_sentences("Write a long essay about fusion"):
            yielded_chunks.append(chunk)

    with patch("requests.Session.post", return_value=FakeStreamResp()), \
         patch("core.vram_governor.psutil.process_iter", return_value=[valo_proc]), \
         patch("core.vram_governor.requests.get", return_value=mock_ps), \
         patch("core.vram_governor.requests.post", side_effect=fake_ollama_unload), \
         patch.object(gov, "_apply_gaming_process_limits", return_value={}):
        t2 = threading.Thread(target=run_streaming_inference)
        t2.start()
        assert stream_started.wait(timeout=2.0)
        gov.step_cycle(dry_run=False)
        stream_continue.set()
        t2.join(timeout=3.0)
        assert not t2.is_alive()

    assert "I'll handle that after your game." in yielded_chunks


def test_stt_and_tts_light_mode_switching():
    # 1. STT GPU -> CPU small/int8 (2 threads) -> GPU restore
    stt = SpeechToText(model_size="large-v3-turbo", device="cuda", compute_type="float16", lazy_load=True)
    stt.model = MagicMock()

    res_enter = stt.set_light_mode(True, light_model="small", cpu_threads=2, dry_run=True)
    assert res_enter["changed"] is True
    assert stt.light_mode is True
    assert stt.device == "cpu"
    assert stt.compute_type == "int8"
    assert stt.model_size == "small"
    assert stt.cpu_threads == 2
    assert stt.model is None

    res_exit = stt.set_light_mode(False, dry_run=True)
    assert res_exit["changed"] is True
    assert stt.light_mode is False
    assert stt.device == "cuda"
    assert stt.compute_type == "float16"
    assert stt.model_size == "large-v3-turbo"

    # 2. AdaptiveTTS offloads Kokoro GPU -> CPU Piper -> restores Kokoro
    kokoro = KokoroTTS(device="cuda", lazy_load=True)
    kokoro.pipeline = MagicMock()
    fake_piper = TextToSpeech(lazy_load=True, init_audio_output=False)
    adaptive = AdaptiveTTS(kokoro_tts=kokoro, piper_tts=fake_piper)

    tts_enter = adaptive.set_light_mode(True, dry_run=True)
    assert tts_enter["light_mode"] is True
    assert tts_enter["backend"] == "piper_cpu"
    assert kokoro.is_offloaded is True
    assert kokoro.pipeline is None
    assert adaptive.device == "cpu"

    tts_exit = adaptive.set_light_mode(False, dry_run=True)
    assert tts_exit["light_mode"] is False
    assert kokoro.is_offloaded is False


def test_anticheat_hard_blocks_and_audio_ducker_never_touches_game_session(reset_governor_singleton):
    gov = reset_governor_singleton
    gov.set_override_mode("on", dry_run=True)

    # 1. GUIControlAgent blocks pyautogui & uiautomation completely
    gui_agent = GUIControlAgent()
    assert gui_agent.click(100, 100)["status"] == "paused_for_anticheat"
    assert gui_agent.press_key("enter")["status"] == "paused_for_anticheat"
    assert gui_agent.hotkey("ctrl", "c")["status"] == "paused_for_anticheat"
    assert gui_agent.type_text("hello")["status"] == "paused_for_anticheat"
    assert gui_agent.silent_ui_click("Play")["status"] == "paused_for_anticheat"
    assert gui_agent.select_chrome_profile_ui(0)["status"] == "paused_for_anticheat"
    assert gui_agent.focus_window_by_title("Chrome") is False

    # 2. SpatialGroundingEngine & ModelManager disable UIA and ALL screen capture
    spatial = SpatialGroundingEngine()
    assert spatial.detect_ui_elements() == []
    assert spatial.grab_fast_frame() is None
    assert spatial.extract_screen_text_ocr(screenshot_img=None) == []
    assert ModelManager.capture_screenshot() is None

    # 3. AudioDucker NEVER queries or mutates a game audio session (even outside gaming override)
    gov.set_override_mode("off", dry_run=True)
    game_ctl = MagicMock()
    game_ctl.QueryInterface.side_effect = AssertionError("AudioDucker must NEVER touch game audio session!")
    game_proc = MagicMock()
    game_proc.name.return_value = "VALORANT-Win64-Shipping.exe"
    game_proc.pid = 9999
    game_session = SimpleNamespace(Process=game_proc, ProcessId=9999, _ctl=game_ctl)

    ducker = AudioDucker()
    with patch("core.audio_capture.PYCAW_AVAILABLE", True), \
         patch("core.audio_capture.AudioUtilities", create=True) as mock_au, \
         patch("core.audio_capture.ISimpleAudioVolume", create=True):
        mock_au.GetAllSessions.return_value = [game_session]
        assert ducker.duck_background_audio(0.20) == 0
        assert ducker.restore_background_audio() == 0
        assert game_ctl.QueryInterface.call_count == 0


def test_manual_voice_commands_web_api_and_status_line(reset_governor_singleton):
    gov = reset_governor_singleton
    llm = LocalLLM()

    # Voice commands sync both VRAMAutoGovernor and ModelManager
    r_on = llm.plan("gaming mode on", dry_run=True)
    assert r_on["action"] == "toggle_game_mode"
    assert r_on["args"]["enabled"] is True
    assert r_on["args"]["mode"] == "on"
    assert gov.is_gaming_lite_mode() is True
    assert llm.model_mgr.game_mode_active is True

    # Status snapshot & line include mode, priority, threads, CPU, Libra & Ollama VRAM
    snap = gov.get_status_snapshot(query_gpu=False)
    assert snap["mode"] == "GAMING_LIGHT"
    assert "[Libra Status] Mode: GAMING_LIGHT" in snap["status_line"]
    assert "Libra VRAM:" in snap["status_line"]
    assert "Ollama VRAM:" in snap["status_line"]

    r_off = llm.plan("gaming mode off", dry_run=True)
    assert r_off["action"] == "toggle_game_mode"
    assert r_off["args"]["enabled"] is False
    assert r_off["args"]["mode"] == "off"
    assert gov.is_gaming_lite_mode() is False
    assert llm.model_mgr.game_mode_active is False

    r_auto = llm.plan("gaming mode auto", dry_run=True)
    assert r_auto["action"] == "toggle_game_mode"
    assert r_auto["args"]["mode"] == "auto"
    assert gov.override_mode == "auto"

    # Web API endpoints (/api/gaming/status + POST /api/gaming/mode)
    from fastapi.testclient import TestClient
    from web.server import create_app, load_web_config

    cfg = load_web_config()
    token = cfg.get("access_token", "libra_access_token_phase10_secure")
    app = create_app()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    r_mode_on = client.post("/api/gaming/mode", json={"mode": "on", "dry_run": True}, headers=headers)
    assert r_mode_on.status_code == 200
    assert r_mode_on.json()["mode"] == "GAMING_LIGHT"

    r_stat = client.get("/api/gaming/status", headers=headers)
    assert r_stat.status_code == 200
    data = r_stat.json()
    assert data["mode"] == "GAMING_LIGHT"
    assert "libra_vram_mb" in data
    assert "ollama_vram_mb" in data
    assert "status_line" in data

    r_mode_auto = client.post("/api/gaming/mode", json={"mode": "auto", "dry_run": True}, headers=headers)
    assert r_mode_auto.status_code == 200
    assert r_mode_auto.json()["override_mode"] == "auto"
