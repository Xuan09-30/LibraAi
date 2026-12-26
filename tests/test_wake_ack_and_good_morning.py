"""
TDD tests for:
1. Instant Wake-Word Acknowledgment (Windows + Pi 4) without double-echo or Whisper feedback:
   - `GET /api/health` exposes `gaming_shield_active` and `local_wake_recent`
   - Pi wake-ack plays when Windows is asleep/unreachable or online without recent local wake/gaming shield
   - Pi wake-ack is suppressed when `local_wake_recent` or `gaming_shield_active` is True
   - `ensure_wake_ack_wav` generates a valid playable WAV clip with chime fallback
2. Reliable asleep-PC "Good Morning" routing:
   - `remote_node/sub_brain.py` classifies GOOD_MORNING and always includes `transcript`
   - `pi_node/intent_handler.py` executes the full Good Morning macro (ALSA 75%, WoL, KL weather, morning_app queue)
   - Offline fallback (Gemini Flash) also triggers local Good Morning / WoL when sub-brain is unreachable
"""

from __future__ import annotations

import json
import os
import sys
import threading
import wave
from types import SimpleNamespace
from typing import Any, Dict, List

import numpy as np
import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


class _FakeResp:
    def __init__(self, status_code: int, payload: Any = None, content: bytes = b""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.content = content

    def json(self):
        return self._payload


def _make_health_app(tmp_path, monkeypatch, *, gaming_active: bool = False):
    import web.server as srv
    from core.memory import SemanticMemory

    fake_keyring: Dict[Any, Any] = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))

    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": "host@libra.local",
                "access_token": "tok-health-test",
            },
            "google_oauth": {"enabled": False},
        }),
        encoding="utf-8",
    )

    class FakeGov:
        def is_gaming_lite_mode(self):
            return gaming_active

    mem = SemanticMemory(db_path=str(tmp_path / "health.db"))
    fake_llm = SimpleNamespace(
        memory=mem,
        stt=None,
        tts=None,
        dispatcher=None,
        model_manager=None,
        document_rag=None,
        vram_governor=FakeGov(),
        window_engine=None,
    )
    fake_hub = SimpleNamespace(llm=fake_llm, process_command=lambda *a, **k: {"status": "success"})
    app = srv.create_app(hub=fake_hub, config_path=str(cfg_file))
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. /api/health exposes gaming_shield_active & local_wake_recent
# ---------------------------------------------------------------------------


def test_api_health_exposes_gaming_shield_and_local_wake_recent(tmp_path, monkeypatch):
    from core.wake_arbitrator import mark_local_wake, reset_arbitration_state

    reset_arbitration_state()
    client = _make_health_app(tmp_path / "h1", monkeypatch, gaming_active=False)

    r1 = client.get("/api/health")
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["status"] == "ok"
    assert d1["gaming_shield_active"] is False
    assert d1["local_wake_recent"] is False

    # After mark_local_wake(), local_wake_recent must flip True
    mark_local_wake(active=True)
    r2 = client.get("/api/health")
    assert r2.status_code == 200
    assert r2.json()["local_wake_recent"] is True

    # Gaming Shield active -> gaming_shield_active True
    reset_arbitration_state()
    client_game = _make_health_app(tmp_path / "h2", monkeypatch, gaming_active=True)
    r3 = client_game.get("/api/health")
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["gaming_shield_active"] is True
    assert d3["local_wake_recent"] is False


# ---------------------------------------------------------------------------
# 2. Wake-ack WAV generator & Pi 4 wake-ack gating
# ---------------------------------------------------------------------------


def test_ensure_wake_ack_wav_creates_valid_clip(tmp_path):
    from core.wake_ack import ensure_wake_ack_wav

    out_wav = tmp_path / "wake_ack.wav"
    created = ensure_wake_ack_wav(str(out_wav), allow_piper=False)
    assert os.path.isfile(created)
    with wave.open(created, "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() >= 16000
        assert wf.getnframes() > 0


def test_pi_wake_ack_plays_when_windows_asleep_or_did_not_wake(tmp_path):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "wakeword": {"ack_enabled": True, "ack_sound_path": str(tmp_path / "wake_ack.wav")},
            "pi_node": {"pc_base_url": "http://100.64.0.10:8765", "ack_enabled": True},
        }),
        encoding="utf-8",
    )

    # Case A: Windows is asleep/unreachable -> Pi MUST play wake ack
    class OfflineHTTP:
        def get(self, url, timeout=None):
            raise ConnectionError("PC asleep")

    ack_calls_a: List[bytes] = []
    sleeps_a: List[float] = []
    handoff_a = PiPCHandoffClient(
        project_root=str(tmp_path),
        config_path="config.json",
        http_client=OfflineHTTP(),
    )
    handler_a = PiLocalIntentHandler(
        project_root=str(tmp_path),
        config_path="config.json",
        pc_handoff=handoff_a,
        ack_player=lambda b: (ack_calls_a.append(b) or True),
        sleep_fn=lambda s: sleeps_a.append(s),
    )
    assert handler_a.maybe_play_wake_ack() is True
    assert len(ack_calls_a) == 1 and len(ack_calls_a[0]) > 44
    assert any(0.05 <= s <= 0.25 for s in sleeps_a)

    # Case B: Windows is online, gaming_shield_active=False, local_wake_recent=False -> Pi plays wake ack
    class OnlineIdleHTTP:
        def get(self, url, timeout=None):
            return _FakeResp(
                200,
                {"status": "ok", "version": "1.0", "gaming_shield_active": False, "local_wake_recent": False},
            )

    ack_calls_b: List[bytes] = []
    handoff_b = PiPCHandoffClient(
        project_root=str(tmp_path),
        config_path="config.json",
        http_client=OnlineIdleHTTP(),
    )
    handler_b = PiLocalIntentHandler(
        project_root=str(tmp_path),
        config_path="config.json",
        pc_handoff=handoff_b,
        ack_player=lambda b: (ack_calls_b.append(b) or True),
        sleep_fn=lambda _s: None,
    )
    assert handler_b.maybe_play_wake_ack() is True
    assert len(ack_calls_b) == 1


@pytest.mark.parametrize(
    "health_payload",
    [
        {"status": "ok", "gaming_shield_active": True, "local_wake_recent": False},
        {"status": "ok", "gaming_shield_active": False, "local_wake_recent": True},
    ],
)
def test_pi_wake_ack_suppressed_when_gaming_shield_or_local_wake_recent(tmp_path, health_payload):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "wakeword": {"ack_enabled": True, "ack_sound_path": str(tmp_path / "wake_ack.wav")},
            "pi_node": {"pc_base_url": "http://100.64.0.10:8765", "ack_enabled": True},
        }),
        encoding="utf-8",
    )

    class BusyWinHTTP:
        def get(self, url, timeout=None):
            return _FakeResp(200, health_payload)

    ack_calls: List[bytes] = []
    handoff = PiPCHandoffClient(
        project_root=str(tmp_path),
        config_path="config.json",
        http_client=BusyWinHTTP(),
    )
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        config_path="config.json",
        pc_handoff=handoff,
        ack_player=lambda b: (ack_calls.append(b) or True),
        sleep_fn=lambda _s: None,
    )
    assert handler.maybe_play_wake_ack() is False
    assert ack_calls == []


# ---------------------------------------------------------------------------
# 3. sub_brain.py GOOD_MORNING intent + always includes "transcript"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase",
    ["good morning", "Goodmorning!", "Morning Libra", "wake up my pc", "Hey, good morning Libra"],
)
def test_subbrain_classifies_good_morning_and_returns_transcript(phrase):
    from remote_node.sub_brain import classify_subbrain_intent, create_subbrain_app

    assert classify_subbrain_intent(phrase) == "GOOD_MORNING"
    app = create_subbrain_app(
        transcriber=lambda _arr: phrase,
        llm_fn=lambda _q: "should not call llm",
        tts_fn=lambda _t: "",
    )
    client = TestClient(app)
    resp = client.post("/subbrain/voice", data={"transcript": phrase})
    assert resp.status_code == 200
    body = resp.json()
    assert body["intent"] == "GOOD_MORNING"
    assert body["intent_class"] == "GOOD_MORNING"
    assert body["transcript"] == phrase
    assert body["transcribed_text"] == phrase


def test_subbrain_always_includes_transcript_for_simple_qa():
    from remote_node.sub_brain import create_subbrain_app

    app = create_subbrain_app(
        llm_fn=lambda _q: "42 is the answer.",
        tts_fn=lambda _t: "",
    )
    client = TestClient(app)
    resp = client.post("/subbrain/voice", data={"transcript": "what is six times seven"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["transcript"] == "what is six times seven"
    assert body["intent"] == "SIMPLE_QA"


# ---------------------------------------------------------------------------
# 4. Asleep-PC sub_brain -> intent_handler GOOD_MORNING full routine
# ---------------------------------------------------------------------------


def test_asleep_pc_subbrain_good_morning_triggers_full_macro(tmp_path):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient
    from pi_node.wol import WolResult

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "pi_node": {
                "pc_mac": "AA:BB:CC:DD:EE:FF",
                "pc_base_url": "http://100.64.0.10:8765",
                "pc_access_token": "tok-123",
                "ubuntu_subbrain_url": "http://100.87.162.69:8795",
                "morning_volume_pct": 75,
                "morning_app": "chrome",
                "default_city": "Kuala Lumpur",
                "ack_enabled": False,
            }
        }),
        encoding="utf-8",
    )

    events: Dict[str, Any] = {"volumes": [], "wol": [], "spoken": [], "launched": []}
    ready_done = threading.Event()

    class PcHTTP:
        def __init__(self):
            self.health_calls = 0

        def get(self, url, timeout=None):
            self.health_calls += 1
            # First health check: PC is asleep; second (readiness poll after WoL): PC is awake!
            if self.health_calls == 1:
                raise ConnectionError("PC asleep")
            return _FakeResp(200, {"status": "ok", "version": "1.0"})

        def post(self, url, headers=None, json=None, **kwargs):
            if url.endswith("/api/apps/launch"):
                events["launched"].append((json or {}).get("app"))
                ready_done.set()
                return _FakeResp(200, {"ok": True, "status": "launched", "app": (json or {}).get("app")})
            return _FakeResp(503, {})

    class SubBrainHTTP:
        def get(self, url, timeout=None):
            return _FakeResp(200, {"status": "ok"})

        def post(self, url, headers=None, files=None, data=None, timeout=None):
            return _FakeResp(
                200,
                {
                    "status": "good_morning",
                    "intent": "GOOD_MORNING",
                    "intent_class": "GOOD_MORNING",
                    "transcript": "good morning libra",
                    "transcribed_text": "good morning libra",
                    "reply_text": "",
                    "audio_base64": "",
                },
            )

    handoff = PiPCHandoffClient(
        project_root=str(tmp_path),
        config_path="config.json",
        wake_poll_interval_sec=0.05,
        http_client=PcHTTP(),
    )
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        config_path="config.json",
        pc_handoff=handoff,
        subbrain_http=SubBrainHTTP(),
        wol_sender=lambda mac, **kw: (events["wol"].append(mac) or WolResult(ok=True, mac=mac, broadcast="255.255.255.255", port=9, packets_sent=3)),
        volume_setter=lambda pct, **kw: (events["volumes"].append(pct) or True),
        weather_fetcher=lambda city="Kuala Lumpur": f"In {city}, it is 29 degrees Celsius and partly cloudy.",
        speaker=lambda txt, **kw: (events["spoken"].append(txt) or True),
        enable_wake_readiness_poll=True,
    )

    pcm = (np.ones(1600, dtype=np.int16) * 500).tobytes()
    res = handler.forward_pcm_to_pc(pcm)
    assert res.handled is True
    assert res.intent == "macro_good_morning"
    assert events["volumes"] == [75]
    assert events["wol"] == ["AA:BB:CC:DD:EE:FF"]
    assert any("Kuala Lumpur" in s and "Good morning" in s for s in events["spoken"])
    assert ready_done.wait(timeout=3.0), "Expected morning_app launch after PC came online"
    assert events["launched"] == ["chrome"]


def test_offline_fallback_good_morning_and_wol_when_subbrain_unreachable(tmp_path):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.offline_fallback import OfflineFallbackResult, PiOfflineFallback
    from pi_node.wol import WolResult

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "pi_node": {
                "pc_mac": "AA:BB:CC:DD:EE:FF",
                "offline_fallback_enabled": True,
                "morning_volume_pct": 75,
                "default_city": "Kuala Lumpur",
                "ack_enabled": False,
            }
        }),
        encoding="utf-8",
    )

    class FakeFallback(PiOfflineFallback):
        def is_enabled(self) -> bool:
            return True

        def answer_pcm(self, pcm_bytes: bytes, *, sample_rate: int = 16000) -> OfflineFallbackResult:
            return OfflineFallbackResult(ok=True, reply_text="[ACTION:GOOD_MORNING] Good morning!", used_cloud=True)

    wol_calls: List[str] = []
    vols: List[int] = []
    spoken: List[str] = []
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        config_path="config.json",
        offline_fallback=FakeFallback(project_root=str(tmp_path), config_path="config.json"),
        wol_sender=lambda mac, **kw: (wol_calls.append(mac) or WolResult(ok=True, mac=mac, broadcast="255.255.255.255", port=9, packets_sent=3)),
        volume_setter=lambda pct, **kw: (vols.append(pct) or True),
        weather_fetcher=lambda city="Kuala Lumpur": f"In {city}, it is 28 degrees Celsius and clear.",
        speaker=lambda txt, **kw: (spoken.append(txt) or True),
        enable_wake_readiness_poll=False,
    )

    pcm = (np.ones(1600, dtype=np.int16) * 500).tobytes()
    res = handler.forward_pcm_to_pc(pcm)
    assert res.intent == "macro_good_morning"
    assert wol_calls == ["AA:BB:CC:DD:EE:FF"]
    assert vols == [75]
    assert any("Kuala Lumpur" in s for s in spoken)


def test_ensure_wake_ack_wav_uses_kokoro_synthesize_stream(tmp_path):
    """KokoroTTS exposes `synthesize_stream` (not `synthesize_wav_bytes`); ensure_wake_ack_wav must use it."""
    from core.wake_ack import ensure_wake_ack_wav

    # Distinctive 0.5s 24kHz PCM payload (12000 samples != 8640 chime fallback samples)
    spoken_pcm = (np.ones(12000, dtype=np.int16) * 1234).tobytes()

    class FakeKokoroTTS:
        sample_rate = 24000

        def synthesize_stream(self, text: str):
            assert text == "Yes?"
            yield spoken_pcm[:12000]
            yield spoken_pcm[12000:]

    out_wav = tmp_path / "kokoro_ack.wav"
    created = ensure_wake_ack_wav(str(out_wav), tts_engine=FakeKokoroTTS(), allow_piper=False, overwrite=True)
    with wave.open(created, "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 24000
        assert wf.getnframes() == 12000
        assert wf.readframes(wf.getnframes()) == spoken_pcm


def test_pi_handle_wake_event_plays_ack_before_capturing_utterance(tmp_path):
    """On Pi 4, wake_ack must finish playing strictly BEFORE command audio capture starts."""
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.pc_handoff import PiPCHandoffClient

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "wakeword": {"ack_enabled": True, "ack_sound_path": str(tmp_path / "wake_ack.wav")},
            "pi_node": {"pc_base_url": "http://100.64.0.10:8765", "ack_enabled": True},
        }),
        encoding="utf-8",
    )

    class OfflineHTTP:
        def get(self, url, timeout=None):
            raise ConnectionError("PC asleep")

    order: List[str] = []
    done = threading.Event()
    handoff = PiPCHandoffClient(project_root=str(tmp_path), config_path="config.json", http_client=OfflineHTTP())
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        config_path="config.json",
        pc_handoff=handoff,
        ack_player=lambda _b: (order.append("ack_played") or True),
        audio_capturer=lambda: (order.append("audio_captured") or b""),
        sleep_fn=lambda _s: None,
        on_result=lambda _r: done.set(),
    )
    assert handler.handle_wake_event(SimpleNamespace(score=0.9)) is True
    assert done.wait(timeout=3.0)
    assert order == ["ack_played", "audio_captured"]


def test_offline_fallback_action_wake_pc_triggers_wol(tmp_path):
    """When sub_brain is unreachable and Gemini Flash returns [ACTION:WAKE_PC], Pi fires WoL."""
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.offline_fallback import OfflineFallbackResult, PiOfflineFallback
    from pi_node.wol import WolResult

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "pi_node": {
                "pc_mac": "AA:BB:CC:DD:EE:FF",
                "offline_fallback_enabled": True,
                "ack_enabled": False,
            }
        }),
        encoding="utf-8",
    )

    class FakeFallback(PiOfflineFallback):
        def is_enabled(self) -> bool:
            return True

        def answer_pcm(self, pcm_bytes: bytes, *, sample_rate: int = 16000) -> OfflineFallbackResult:
            return OfflineFallbackResult(ok=True, reply_text="[ACTION:WAKE_PC] Waking your desktop.", used_cloud=True)

    wol_calls: List[str] = []
    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        config_path="config.json",
        offline_fallback=FakeFallback(project_root=str(tmp_path), config_path="config.json"),
        wol_sender=lambda mac, **kw: (wol_calls.append(mac) or WolResult(ok=True, mac=mac, broadcast="255.255.255.255", port=9, packets_sent=3)),
        speaker=lambda _txt, **kw: True,
        enable_wake_readiness_poll=False,
    )
    pcm = (np.ones(1600, dtype=np.int16) * 500).tobytes()
    res = handler.forward_pcm_to_pc(pcm)
    assert res.intent == "wake_desktop"
    assert wol_calls == ["AA:BB:CC:DD:EE:FF"]


def test_gui_wake_ack_block_does_not_reference_undefined_logger():
    """Regression test: ui/gui.py must not call undefined `logger.debug` in the wake-ack except block."""
    gui_src = open(os.path.join(PROJECT_ROOT, "ui", "gui.py"), "r", encoding="utf-8").read()
    assert "logger.debug(" not in gui_src


def test_voice_worker_startup_load_section_not_shadowed_by_local_import(monkeypatch):
    """
    Regression test for startup crash:
      UnboundLocalError: cannot access local variable 'load_section' where it is not associated with a value
    Verifies both structurally (co_varnames + AST check across ui/gui.py) and at runtime by
    executing VoiceAssistantWorker._run_worker_main through its config-loading startup path.
    """
    import ast
    import ui.gui as gui_mod

    # 1. Structural check: `load_section` must not be bound as a local variable in `_run_worker_main`
    assert "load_section" not in gui_mod.VoiceAssistantWorker._run_worker_main.__code__.co_varnames

    # 2. Runtime execution of `_run_worker_main` up through the `load_section("wakeword", ...)` startup call
    class _StopAfterWakewordConfig(RuntimeError):
        pass

    seen_sections: List[str] = []
    real_load_section = gui_mod.load_section

    def _spy_load_section(section, *args, **kwargs):
        seen_sections.append(section)
        if section == "wakeword":
            raise _StopAfterWakewordConfig("reached wakeword config cleanly without UnboundLocalError")
        return real_load_section(section, *args, **kwargs)

    monkeypatch.setattr(gui_mod, "load_section", _spy_load_section)

    fake_worker = SimpleNamespace(
        running=False,
        status_changed=SimpleNamespace(emit=lambda *a, **k: None),
        telemetry_update=SimpleNamespace(emit=lambda *a, **k: None),
        log_received=SimpleNamespace(emit=lambda *a, **k: None),
    )

    with pytest.raises(_StopAfterWakewordConfig):
        gui_mod.VoiceAssistantWorker._run_worker_main(fake_worker)
    assert "wakeword" in seen_sections

    # 3. Module-wide AST guard: no function in ui/gui.py may load a module-level import before a nested local import of the same name
    gui_src = open(os.path.join(PROJECT_ROOT, "ui", "gui.py"), "r", encoding="utf-8").read()
    tree = ast.parse(gui_src)
    mod_imports = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                mod_imports.add(alias.asname or alias.name.split(".")[0])

    unbound_risks = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local_imp: Dict[str, List[int]] = {}
            loads: Dict[str, List[int]] = {}

            def _walk_fn(n):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not node:
                    return
                if isinstance(n, (ast.Import, ast.ImportFrom)):
                    for alias in n.names:
                        nm = alias.asname or alias.name.split(".")[0]
                        if nm in mod_imports:
                            local_imp.setdefault(nm, []).append(n.lineno)
                elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                    loads.setdefault(n.id, []).append(n.lineno)
                for child in ast.iter_child_nodes(n):
                    _walk_fn(child)

            _walk_fn(node)
            for nm, imp_lines in local_imp.items():
                early = [ln for ln in loads.get(nm, []) if ln < min(imp_lines)]
                if early:
                    unbound_risks.append((node.name, nm, early, imp_lines))

    assert unbound_risks == [], f"Shadowed local imports risk UnboundLocalError: {unbound_risks}"


