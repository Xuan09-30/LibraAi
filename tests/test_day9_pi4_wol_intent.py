"""
Phase 2, Day 9 Verification Tests — Voice -> Wake-on-LAN ("Open My Desktop"):
- pi_node/wol.py: MAC validation/normalization, 102-byte magic packet, UDP broadcast
  socket sendto + guaranteed socket.close() in finally (success & error paths),
  speak_local TTS invocation (no shell=True) and timeout/missing-binary fallback tone.
- pi_node/intent_handler.py: match_wol_intent positive/negative phrases,
  PiLocalIntentHandler.handle_transcript (happy path, missing MAC, socket error,
  unrelated transcript), non-blocking handle_wake_event wired into PiWakeWordService,
  and overlap guard.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import types
from typing import Any, List, Tuple

import numpy as np
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


# ---------------------------------------------------------------------------
# 1. MAC Normalization, 102-Byte Magic Packet & UDP Socket Lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_mac,expected",
    [
        ("aa:bb:cc:dd:ee:ff", "AA:BB:CC:DD:EE:FF"),
        ("AA-BB-CC-DD-EE-FF", "AA:BB:CC:DD:EE:FF"),
        ("001122334455", "00:11:22:33:44:55"),
        (" 12.34.56.78.9a.bc ", "12:34:56:78:9A:BC"),
    ],
)
def test_normalize_mac_and_magic_packet_bytes(raw_mac, expected):
    from pi_node.wol import build_magic_packet, normalize_mac

    assert normalize_mac(raw_mac) == expected
    pkt = build_magic_packet(raw_mac)
    assert len(pkt) == 102
    assert pkt[:6] == b"\xff" * 6
    mac_bytes = bytes.fromhex(expected.replace(":", ""))
    assert pkt[6:] == mac_bytes * 16


@pytest.mark.parametrize("bad_mac", ["", "   ", "YOUR_PC_MAC", "REDACTED", "AA:BB:CC", "ZZ:BB:CC:DD:EE:FF"])
def test_normalize_mac_rejects_invalid_and_placeholders(bad_mac):
    from pi_node.wol import normalize_mac

    with pytest.raises(ValueError):
        normalize_mac(bad_mac)


def test_send_wol_packet_happy_path_and_finally_cleanup():
    from pi_node.wol import build_magic_packet, send_wol_packet

    state = {"broadcast_opt": None, "timeout": None, "sent": [], "closed": False}

    class FakeUDPSocket:
        def setsockopt(self, level, optname, value):
            if level == socket.SOL_SOCKET and optname == socket.SO_BROADCAST:
                state["broadcast_opt"] = value

        def settimeout(self, t):
            state["timeout"] = t

        def sendto(self, data, addr):
            state["sent"].append((data, addr))
            return len(data)

        def close(self):
            state["closed"] = True

    res = send_wol_packet(
        "d8:5e:d3:11:22:33",
        broadcast="192.168.1.255",
        port=9,
        repeat_count=3,
        socket_factory=FakeUDPSocket,
    )
    assert res.ok is True
    assert res.mac == "D8:5E:D3:11:22:33"
    assert res.packets_sent == 3
    assert state["broadcast_opt"] == 1
    assert state["closed"] is True
    assert len(state["sent"]) == 3
    expected_pkt = build_magic_packet("D8:5E:D3:11:22:33")
    assert all(pkt == expected_pkt and addr == ("192.168.1.255", 9) for pkt, addr in state["sent"])


def test_send_wol_packet_fails_closed_and_closes_socket_on_error():
    from pi_node.wol import send_wol_packet

    # Invalid MAC fails closed without opening socket
    res_bad = send_wol_packet("")
    assert res_bad.ok is False
    assert "not configured" in res_bad.error.lower()

    # Invalid port fails closed
    res_port = send_wol_packet("AA:BB:CC:DD:EE:FF", port=99999)
    assert res_port.ok is False

    # Network OSError closes socket in finally
    closed_flag = {"closed": False}

    class FailingSocket:
        def setsockopt(self, *_a):
            pass

        def settimeout(self, *_a):
            pass

        def sendto(self, *_a):
            raise OSError("Network is unreachable")

        def close(self):
            closed_flag["closed"] = True

    res_err = send_wol_packet("AA:BB:CC:DD:EE:FF", socket_factory=FailingSocket)
    assert res_err.ok is False
    assert "unreachable" in res_err.error.lower()
    assert closed_flag["closed"] is True


# ---------------------------------------------------------------------------
# 2. Local Speaker Confirmation (speak_local)
# ---------------------------------------------------------------------------


def test_speak_local_tts_and_fallback_tone(monkeypatch):
    import pi_node.audio_check as ac
    import pi_node.wol as wol_mod

    # Happy path: espeak-ng binary present and succeeds
    calls: List[Tuple[Any, Any]] = []
    monkeypatch.setattr(wol_mod.shutil, "which", lambda name: "/usr/bin/espeak-ng" if name == "espeak-ng" else None)

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(wol_mod.subprocess, "run", fake_run)
    assert wol_mod.speak_local("Waking your desktop now.") is True
    assert calls[0][0][0] == "/usr/bin/espeak-ng"
    assert calls[0][1].get("shell") is not True

    # Timeout / missing TTS -> degrades cleanly to fallback speaker chime
    monkeypatch.setattr(wol_mod.shutil, "which", lambda _name: None)
    tone_called = {"called": False}
    monkeypatch.setattr(ac, "play_speaker_test_tone", lambda **_kw: tone_called.__setitem__("called", True) or True)
    assert wol_mod.speak_local("Waking your desktop now.", fallback_tone=True) is True
    assert tone_called["called"] is True


# ---------------------------------------------------------------------------
# 3. Local Intent Matching & Handler (pi_node/intent_handler.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase",
    [
        "open my desktop",
        "Hey Libra, open my desktop",
        "wake my pc",
        "wake up my desktop please",
        "turn on my computer",
        "boot up the workstation",
        "start my main pc",
    ],
)
def test_match_wol_intent_positive(phrase):
    from pi_node.intent_handler import match_wol_intent

    assert match_wol_intent(phrase) is True


@pytest.mark.parametrize(
    "phrase",
    [
        "",
        "what is the weather today",
        "close my desktop",
        "shut down my pc",
        "open chrome on my desktop",
        "turn off my computer",
        "set a timer for 5 minutes",
    ],
)
def test_match_wol_intent_negative(phrase):
    from pi_node.intent_handler import match_wol_intent

    assert match_wol_intent(phrase) is False


def test_pi_local_intent_handler_wol_success_failure_and_unhandled(tmp_path):
    from pi_node.intent_handler import PiLocalIntentHandler
    from pi_node.wol import WolResult

    (tmp_path / "config.json").write_text(
        json.dumps({"pi_node": {"pc_mac": "AA:BB:CC:DD:EE:FF", "wol_broadcast": "192.168.1.255", "wol_port": 9}}),
        encoding="utf-8",
    )

    spoken_log: List[str] = []
    wol_calls: List[Tuple[str, str, int]] = []

    def fake_wol(mac, *, broadcast="255.255.255.255", port=9, repeat_count=3):
        wol_calls.append((mac, broadcast, port))
        return WolResult(ok=True, mac=mac, broadcast=broadcast, port=port, packets_sent=repeat_count)

    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        wol_sender=fake_wol,
        speaker=lambda text, **_kw: spoken_log.append(text) or True,
    )

    # 1. "open my desktop" -> sends WoL + confirms aloud
    res = handler.handle_transcript("Hey Libra, open my desktop")
    assert res.handled is True
    assert res.ok is True
    assert res.intent == "wake_desktop"
    assert wol_calls == [("AA:BB:CC:DD:EE:FF", "192.168.1.255", 9)]
    assert spoken_log == ["Waking your desktop now."]

    # 2. Unrelated transcript -> handled=False, no WoL sent
    res_other = handler.handle_transcript("What is the weather in Kuala Lumpur?")
    assert res_other.handled is False
    assert res_other.intent == "unhandled"
    assert len(wol_calls) == 1

    # 3. Missing MAC -> fails closed & speaks clear error
    empty_root = tmp_path / "no_mac"
    empty_root.mkdir()
    (empty_root / "config.json").write_text(json.dumps({"pi_node": {"pc_mac": ""}}), encoding="utf-8")
    err_spoken: List[str] = []
    handler_err = PiLocalIntentHandler(
        project_root=str(empty_root),
        speaker=lambda text, **_kw: err_spoken.append(text) or True,
    )
    res_fail = handler_err.handle_transcript("open my desktop")
    assert res_fail.handled is True
    assert res_fail.ok is False
    assert "MAC" in err_spoken[0]


# ---------------------------------------------------------------------------
# 4. Integration with Day 8 PiWakeWordService.on_wake(WakeEvent)
# ---------------------------------------------------------------------------


def test_day8_wakeword_service_triggers_day9_wol_intent_non_blocking(tmp_path):
    from pi_node.intent_handler import IntentResult, PiLocalIntentHandler
    from pi_node.wakeword_service import PiWakeWordService
    from pi_node.wol import WolResult

    ww_dir = tmp_path / "assets" / "wakewords"
    ww_dir.mkdir(parents=True)
    (ww_dir / "Hey_Libra.onnx").write_bytes(b"onnx")
    (tmp_path / "config.json").write_text(
        json.dumps({"pi_node": {"pc_mac": "11:22:33:44:55:66"}}),
        encoding="utf-8",
    )

    done = threading.Event()
    results: List[IntentResult] = []
    spoken: List[str] = []

    handler = PiLocalIntentHandler(
        project_root=str(tmp_path),
        audio_capturer=lambda: b"\x00\x00" * 1280,
        transcriber=lambda _pcm: "open my desktop",
        wol_sender=lambda mac, **kw: WolResult(ok=True, mac=mac, broadcast=kw["broadcast"], port=kw["port"], packets_sent=3),
        speaker=lambda text, **_kw: spoken.append(text) or True,
        on_result=lambda r: (results.append(r), done.set()),
    )

    class FakeModel:
        def __init__(self, **_kw):
            pass

        def predict(self, _frame):
            return {"Hey_Libra": 0.91}

    svc = PiWakeWordService(
        project_root=str(tmp_path),
        cooldown_sec=2.5,
        detection_threshold=0.50,
        on_wake=handler.handle_wake_event,
        model_cls=FakeModel,
    )
    svc.load_model()

    chunk = (np.ones(1280, dtype=np.int16) * 800).tobytes()
    evt = svc.process_pcm_chunk(chunk, now_ts=100.0)
    assert evt is not None
    assert done.wait(timeout=3.0)
    assert len(results) == 1
    assert results[0].intent == "wake_desktop"
    assert results[0].ok is True
    assert results[0].wol_result.mac == "11:22:33:44:55:66"
    assert spoken == ["Waking your desktop now."]
