"""
Phase 2, Day 11 Verification Tests — Pi 4 Offline Fallback (PC Asleep):
- pi_node/offline_fallback.py:
  - Disabled by default (offline_fallback_enabled: false) -> never calls Gemini
  - Happy path: answer_text & answer_pcm (WAV audio) with guaranteed client.close() in finally
  - Quota / 429 / RESOURCE_EXHAUSTED error -> clean spoken credits-exhausted message
  - Missing credentials & network timeout -> fail-closed clean offline messages
- pi_node/intent_handler.py integration:
  - PC asleep + offline_fallback_enabled=True -> handles utterance via Gemini Flash & speaks reply
  - PC awake -> local-first /api/voice handoff runs and offline fallback is NEVER called
"""

from __future__ import annotations

import json
import os
import sys
import threading
import types
from typing import Any, List

import numpy as np
import pytest
import requests

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


class _FakeGenAIClient:
    def __init__(self, *, reply_text: str = "It is 30 degrees and sunny in Kuala Lumpur.", raise_exc: Exception | None = None):
        self._reply_text = reply_text
        self._raise_exc = raise_exc
        self.calls: List[dict] = []
        self.closed = False
        self.models = types.SimpleNamespace(generate_content=self._generate_content)

    def _generate_content(self, *, model: str, contents: Any):
        self.calls.append({"model": model, "contents": contents})
        if self._raise_exc is not None:
            raise self._raise_exc
        return types.SimpleNamespace(text=self._reply_text)

    def close(self):
        self.closed = True


# ---------------------------------------------------------------------------
# 1. PiOfflineFallback Unit Tests
# ---------------------------------------------------------------------------


def test_offline_fallback_disabled_by_default(tmp_path):
    from pi_node.offline_fallback import OFFLINE_DISABLED_MSG, PiOfflineFallback

    (tmp_path / "config.json").write_text(
        json.dumps({"pi_node": {"offline_fallback_enabled": False}}),
        encoding="utf-8",
    )
    called = {"n": 0}
    fb = PiOfflineFallback(
        project_root=str(tmp_path),
        client_factory=lambda _cfg: called.__setitem__("n", called["n"] + 1) or _FakeGenAIClient(),
    )
    res = fb.answer_text("What is the weather?")
    assert res.ok is False
    assert res.used_cloud is False
    assert res.reply_text == OFFLINE_DISABLED_MSG
    assert called["n"] == 0


def test_offline_fallback_text_and_pcm_happy_paths_and_close_in_finally(tmp_path):
    from pi_node.offline_fallback import PiOfflineFallback

    (tmp_path / "config.json").write_text(
        json.dumps({
            "pi_node": {
                "offline_fallback_enabled": True,
                "offline_fallback_model": "gemini-3.8-flash",
                "default_city": "Kuala Lumpur",
            }
        }),
        encoding="utf-8",
    )

    clients: List[_FakeGenAIClient] = []

    def factory(_cfg):
        c = _FakeGenAIClient(reply_text="It is 30 degrees in Kuala Lumpur.")
        clients.append(c)
        return c

    fb = PiOfflineFallback(project_root=str(tmp_path), client_factory=factory)

    # 1. Text Q&A
    res_txt = fb.answer_text("What is the weather?")
    assert res_txt.ok is True
    assert res_txt.used_cloud is True
    assert res_txt.quota_exhausted is False
    assert "Kuala Lumpur" in res_txt.reply_text
    assert clients[0].closed is True
    assert clients[0].calls[0]["model"] == "gemini-3.8-flash"

    # 2. Direct PCM WAV audio Q&A
    pcm = (np.ones(1600, dtype=np.int16) * 500).tobytes()
    res_pcm = fb.answer_pcm(pcm)
    assert res_pcm.ok is True
    assert clients[1].closed is True
    assert isinstance(clients[1].calls[0]["contents"], list)


def test_offline_fallback_quota_exhausted_missing_creds_and_network_error(tmp_path):
    from pi_node.offline_fallback import (
        OFFLINE_NETWORK_MSG,
        OFFLINE_QUOTA_MSG,
        OFFLINE_UNCONFIGURED_MSG,
        PiOfflineFallback,
    )

    (tmp_path / "config.json").write_text(
        json.dumps({"pi_node": {"offline_fallback_enabled": True}}),
        encoding="utf-8",
    )

    # 1. Quota / 429 RESOURCE_EXHAUSTED -> clean credits-exhausted message + client.close()
    q_client = _FakeGenAIClient(raise_exc=RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded"))
    fb_q = PiOfflineFallback(project_root=str(tmp_path), client_factory=lambda _cfg: q_client)
    res_q = fb_q.answer_text("Quick question")
    assert res_q.ok is False
    assert res_q.quota_exhausted is True
    assert res_q.reply_text == OFFLINE_QUOTA_MSG
    assert "open my desktop" in res_q.reply_text.lower()
    assert q_client.closed is True

    # 2. Missing credentials (client_factory returns None)
    fb_missing = PiOfflineFallback(project_root=str(tmp_path), client_factory=lambda _cfg: None)
    res_m = fb_missing.answer_text("Quick question")
    assert res_m.ok is False
    assert res_m.used_cloud is False
    assert res_m.reply_text == OFFLINE_UNCONFIGURED_MSG

    # 3. Network timeout
    net_client = _FakeGenAIClient(raise_exc=TimeoutError("request timed out"))
    fb_net = PiOfflineFallback(project_root=str(tmp_path), client_factory=lambda _cfg: net_client)
    res_n = fb_net.answer_text("Quick question")
    assert res_n.ok is False
    assert res_n.quota_exhausted is False
    assert res_n.reply_text == OFFLINE_NETWORK_MSG
    assert net_client.closed is True


# ---------------------------------------------------------------------------
# 2. PiLocalIntentHandler Integration: PC Asleep vs PC Awake (Local-First)
# ---------------------------------------------------------------------------


def test_intent_handler_uses_offline_fallback_only_when_pc_asleep(tmp_path):
    from pi_node.intent_handler import IntentResult, PiLocalIntentHandler
    from pi_node.offline_fallback import PiOfflineFallback
    from pi_node.pc_handoff import PiPCHandoffClient

    (tmp_path / "config.json").write_text(
        json.dumps({
            "pi_node": {
                "pc_base_url": "http://100.64.0.10:8765",
                "pc_access_token": "tok_test",
                "offline_fallback_enabled": True,
            }
        }),
        encoding="utf-8",
    )
    pcm = (np.ones(1600, dtype=np.int16) * 500).tobytes()

    # Case A: PC asleep -> triggers PiOfflineFallback and speaks Gemini reply aloud
    class FakeHTTPAsleep:
        def get(self, url, timeout=3.0):
            raise requests.exceptions.ConnectionError("PC asleep")

    fb_client = _FakeGenAIClient(reply_text="The capital of Malaysia is Kuala Lumpur.")
    spoken_asleep: List[str] = []
    done_a = threading.Event()
    got_a: List[IntentResult] = []

    handler_asleep = PiLocalIntentHandler(
        project_root=str(tmp_path),
        audio_capturer=lambda: pcm,
        transcriber=lambda _b: "What is the capital of Malaysia?",
        speaker=lambda text, **_kw: spoken_asleep.append(text) or True,
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), http_client=FakeHTTPAsleep()),
        offline_fallback=PiOfflineFallback(project_root=str(tmp_path), client_factory=lambda _cfg: fb_client),
        on_result=lambda r: (got_a.append(r), done_a.set()),
    )
    assert handler_asleep.handle_wake_event(object()) is True
    assert done_a.wait(timeout=3.0)
    assert got_a[0].intent == "pc_offline_fallback"
    assert got_a[0].handled is True
    assert got_a[0].ok is True
    assert spoken_asleep == ["The capital of Malaysia is Kuala Lumpur."]
    assert len(fb_client.calls) == 1

    # Case B: PC awake -> Local-first /api/voice runs and offline fallback is NEVER invoked!
    class FakeHTTPAwake:
        def get(self, url, timeout=3.0):
            return types.SimpleNamespace(status_code=200, json=lambda: {"status": "ok", "version": "12.0.0"})

        def post(self, url, **kw):
            return types.SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "status": "success",
                    "transcribed_text": "What is the capital of Malaysia?",
                    "reply_text": "Kuala Lumpur (from local Ollama).",
                    "session_id": "sess_local",
                },
            )

    fb_unused = _FakeGenAIClient(reply_text="SHOULD NOT BE CALLED")
    spoken_awake: List[str] = []
    done_b = threading.Event()
    got_b: List[IntentResult] = []

    handler_awake = PiLocalIntentHandler(
        project_root=str(tmp_path),
        audio_capturer=lambda: pcm,
        transcriber=lambda _b: "What is the capital of Malaysia?",
        speaker=lambda text, **_kw: spoken_awake.append(text) or True,
        pc_handoff=PiPCHandoffClient(project_root=str(tmp_path), http_client=FakeHTTPAwake()),
        offline_fallback=PiOfflineFallback(project_root=str(tmp_path), client_factory=lambda _cfg: fb_unused),
        on_result=lambda r: (got_b.append(r), done_b.set()),
    )
    assert handler_awake.handle_wake_event(object()) is True
    assert done_b.wait(timeout=3.0)
    assert got_b[0].intent == "pc_voice_handoff"
    assert got_b[0].ok is True
    assert spoken_awake == ["Kuala Lumpur (from local Ollama)."]
    assert len(fb_unused.calls) == 0
