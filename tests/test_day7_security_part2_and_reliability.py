"""
Day 7 Verification Tests — Tier 0 Security Part 2 + Logs, Watchdog, Dictation & Briefing TTS:
- S9-S10: No localStorage token writes in web/static/app.js + /api/auth/exchange-token HttpOnly cookie
- S11: Strict extension allowlist + streaming upload size check & partial-file cleanup (/api/upload & /api/bridge/drop)
- S12: Stop logging plaintext OTPs to logs/verification_codes.log
- S15: Fix SafeOSDispatcher.close_app substring kill (exact process/stem matching only)
- RotatingFileHandler on libra_runtime.log (RotatingRuntimeLogStream)
- Coalesced/debounced FolderWatchdog (single timer, cancel_all on stop, ignored dirs, doc cooldown)
- Win64 core/dictation.py INPUT struct size (40 bytes on x64) + UTF-16 surrogate pairs
- core/kokoro_tts.py .speak() + core/briefing.py _speak_tactical_briefing fallback
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import os
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def _make_minimal_web_client(tmp_path, monkeypatch, host_token="day7-host-secret-token-2026"):
    """Creates an isolated FastAPI TestClient with mocked keyring and temp upload dir."""
    import json
    import web.server as srv
    from core.memory import SemanticMemory

    fake_keyring = {}
    monkeypatch.setattr(srv, "_cm_get_secret", lambda s, k: fake_keyring.get((s, k)))
    monkeypatch.setattr(srv, "_cm_set_secret", lambda s, k, v: (fake_keyring.__setitem__((s, k), v) or True))
    monkeypatch.setenv("LIBRA_UPLOADS_DIR", str(tmp_path / "uploads"))

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({
            "web_server": {
                "host": "127.0.0.1",
                "port": 8765,
                "admin_email": "host@libra.local",
                "access_token": host_token,
            },
            "google_oauth": {"enabled": False},
        }),
        encoding="utf-8",
    )

    mem = SemanticMemory(db_path=str(tmp_path / "web_day7.db"))
    fake_llm = SimpleNamespace(
        memory=mem,
        dispatcher=None,
        model_manager=None,
        document_rag=None,
        vram_governor=None,
    )
    fake_hub = SimpleNamespace(
        llm=fake_llm,
        process_command=lambda *a, **kw: {"status": "success", "voice_response": "ok"},
    )
    app = srv.create_app(
        hub=fake_hub,
        config_path=str(cfg_file),
    )
    return TestClient(app), mem, host_token


# ---------------------------------------------------------------------------
# S9-S10: Remove localStorage token writes + HttpOnly cookie exchange
# ---------------------------------------------------------------------------


def test_s9_s10_no_localstorage_token_writes_in_app_js():
    app_js = Path(PROJECT_ROOT) / "web" / "static" / "app.js"
    src = app_js.read_text(encoding="utf-8")
    assert "localStorage.setItem('libra_token'" not in src
    assert 'localStorage.setItem("libra_token"' not in src
    assert "localStorage.getItem('libra_token'" not in src
    assert 'localStorage.getItem("libra_token"' not in src
    assert "/api/auth/exchange-token" in src


def test_s9_s10_exchange_token_sets_httponly_cookie(tmp_path, monkeypatch):
    client, _mem, host_token = _make_minimal_web_client(tmp_path, monkeypatch)

    # Rejects invalid token
    bad = client.post("/api/auth/exchange-token", json={"token": "invalid-bogus-token"})
    assert bad.status_code == 401

    # Accepts valid host token and sets HttpOnly cookie
    ok = client.post("/api/auth/exchange-token", json={"token": host_token})
    assert ok.status_code == 200
    assert ok.json()["authenticated"] is True
    assert ok.json()["role"] == "host"
    set_cookie = ok.headers.get("set-cookie", "")
    assert "libra_auth=" in set_cookie
    assert "httponly" in set_cookie.lower()

    # Subsequent /api/auth/me works using the HttpOnly cookie alone (no Bearer header)
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["role"] == "host"


# ---------------------------------------------------------------------------
# S11: Strict extension allowlist + streaming upload size check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_filename",
    [
        "payload.exe",
        "evil.dll",
        "shortcut.lnk",
        "dropper.hta",
        "xss.html",
        "xss.svg",
        "macro.jar",
        "script.ps1",
        "no_extension",
    ],
)
def test_s11_upload_and_bridge_reject_disallowed_extensions(tmp_path, monkeypatch, bad_filename):
    client, _mem, host_token = _make_minimal_web_client(tmp_path, monkeypatch)
    headers = {"Authorization": f"Bearer {host_token}"}

    r_up = client.post(
        "/api/upload",
        headers=headers,
        files={"file": (bad_filename, b"hello", "application/octet-stream")},
    )
    assert r_up.status_code == 400

    r_br = client.post(
        "/api/bridge/drop",
        headers=headers,
        files={"file": (bad_filename, b"hello", "application/octet-stream")},
    )
    assert r_br.status_code == 400


def test_s11_bridge_drop_also_rejects_py_and_sh(tmp_path, monkeypatch):
    client, _mem, host_token = _make_minimal_web_client(tmp_path, monkeypatch)
    headers = {"Authorization": f"Bearer {host_token}"}
    for name in ("run.py", "run.sh", "script.js"):
        r = client.post(
            "/api/bridge/drop",
            headers=headers,
            files={"file": (name, b"print(1)", "text/plain")},
        )
        assert r.status_code == 400


def test_s11_streaming_upload_enforces_size_limit_and_cleans_partial_file(tmp_path, monkeypatch):
    """Proves uploads exceeding max_bytes abort with 413 during streaming and leave no partial file."""
    client, _mem, host_token = _make_minimal_web_client(tmp_path, monkeypatch)
    headers = {"Authorization": f"Bearer {host_token}"}

    # Valid small text upload succeeds
    ok = client.post(
        "/api/upload",
        headers=headers,
        files={"file": ("notes.txt", b"hello libra", "text/plain")},
    )
    assert ok.status_code == 200
    assert ok.json()["file_size"] == len(b"hello libra")

    # Test streaming limit directly by sending >50MB via UploadFile stub or chunked stream
    # Build a 51MB payload in chunks using a lightweight in-memory BytesIO stream
    oversized = b"A" * (50 * 1024 * 1024 + 1024)
    r_big = client.post(
        "/api/upload",
        headers=headers,
        files={"file": ("huge.txt", oversized, "text/plain")},
    )
    assert r_big.status_code == 413

    # Verify no partial huge.txt file remains on disk
    uploads_root = tmp_path / "uploads"
    leftovers = list(uploads_root.rglob("*huge.txt"))
    assert leftovers == []


# ---------------------------------------------------------------------------
# S12: Stop logging plaintext OTPs
# ---------------------------------------------------------------------------


def test_s12_otp_never_logged_in_plaintext_by_default(tmp_path, monkeypatch):
    import core.email_auth as ea

    monkeypatch.delenv("LIBRA_DEV_LOG_PLAINTEXT_OTP", raising=False)
    fake_log = tmp_path / "logs" / "verification_codes.log"

    # Point PROJECT_ROOT resolution inside log_verification_code_fallback to tmp_path
    orig_abspath = ea.os.path.abspath
    monkeypatch.setattr(ea.os.path, "abspath", lambda p: str(tmp_path) if p.endswith("..") else orig_abspath(p))

    secret_otp = "849271"
    log_path = ea.log_verification_code_fallback("alice@example.com", secret_otp)
    assert os.path.isfile(log_path)
    content = Path(log_path).read_text(encoding="utf-8")
    assert "alice@example.com" in content
    assert secret_otp not in content
    assert "REDACTED" in content

    # send_verification_email without SMTP also must not write plaintext OTP or claim passcode file
    sent, msg = ea.send_verification_email("bob@example.com", "319485", config_path=str(tmp_path / "no_cfg.json"))
    assert sent is False
    assert "319485" not in msg
    assert "verification_codes.log" not in msg
    content2 = Path(log_path).read_text(encoding="utf-8")
    assert "319485" not in content2


# ---------------------------------------------------------------------------
# S15: Fix close_app substring kill
# ---------------------------------------------------------------------------


def test_s15_close_app_exact_match_only_no_substring_kill(tmp_path, monkeypatch):
    import core.dispatcher as disp_mod
    from core.dispatcher import SafeOSDispatcher

    class FakeProc:
        def __init__(self, pid, name):
            self.info = {"pid": pid, "name": name}
            self.killed = False

        def kill(self):
            self.killed = True

        def terminate(self):
            self.killed = True

    procs = [
        FakeProc(101, "code.exe"),
        FakeProc(102, "encode.exe"),
        FakeProc(103, "codec.exe"),
        FakeProc(104, "vscodium.exe"),
        FakeProc(105, "app.exe"),
        FakeProc(106, "explorer.exe"),
    ]
    monkeypatch.setattr(disp_mod.psutil, "process_iter", lambda _attrs: list(procs))

    disp = SafeOSDispatcher(audit_log_path=str(tmp_path / "audit.jsonl"))
    disp.discovery = None

    ok, _msg = disp.close_app("code", dry_run=False)
    assert ok is True
    assert procs[0].killed is True   # code.exe (exact match)
    assert procs[1].killed is False  # encode.exe (must NOT be killed by substring)
    assert procs[2].killed is False  # codec.exe (must NOT be killed by substring)
    assert procs[3].killed is False  # vscodium.exe (must NOT be killed by substring)
    assert procs[4].killed is False  # app.exe
    assert procs[5].killed is False  # explorer.exe (protected)

    # Reverse substring test: closing "my_custom_app" must NOT kill "app.exe"
    ok2, _msg2 = disp.close_app("my_custom_app", dry_run=False)
    assert ok2 is False
    assert procs[4].killed is False


# ---------------------------------------------------------------------------
# RotatingFileHandler on libra_runtime.log
# ---------------------------------------------------------------------------


def test_rotating_runtime_log_stream_rotates_on_max_bytes(tmp_path):
    from ui.gui import RotatingRuntimeLogStream

    log_file = tmp_path / "libra_runtime.log"
    stream = RotatingRuntimeLogStream(str(log_file), max_bytes=200, backup_count=2)
    try:
        for i in range(40):
            stream.write(f"Log line {i:03d}: " + ("x" * 30) + "\n")
        stream.flush()
    finally:
        stream.close()

    assert log_file.exists()
    assert (tmp_path / "libra_runtime.log.1").exists()
    assert not (tmp_path / "libra_runtime.log.3").exists()


# ---------------------------------------------------------------------------
# Debounced FolderWatchdog
# ---------------------------------------------------------------------------


def test_folder_watchdog_coalesced_debounce_cancel_and_cooldown(tmp_path):
    from core.folder_watchdog import AutomatedFolderWatchdog, DebouncedEventHandler

    calls = []
    handler = DebouncedEventHandler(callback=lambda p, ev: calls.append((p, ev)), delay=0.12)

    # Burst of 20 rapid events across 3 distinct files -> must use only ONE active timer
    for idx in range(20):
        ev = SimpleNamespace(is_directory=False, src_path=str(tmp_path / f"doc_{idx % 3}.txt"))
        handler.on_modified(ev)

    assert handler._timer is not None
    assert len(handler._timers) == 1

    time.sleep(0.25)
    assert len(calls) == 3

    # Cancel before timer fires -> 0 callbacks
    calls.clear()
    ev_cancel = SimpleNamespace(is_directory=False, src_path=str(tmp_path / "cancelled.txt"))
    handler.on_created(ev_cancel)
    handler.cancel_all()
    time.sleep(0.2)
    assert calls == []

    # Document event ignores .git / venv and enforces per-file cooldown
    mock_rag = MagicMock()
    wd = AutomatedFolderWatchdog(document_rag=mock_rag, custom_program_dirs=[], custom_document_dirs=[])
    wd._doc_cooldown_sec = 5.0

    git_file = tmp_path / ".git" / "config.txt"
    git_file.parent.mkdir(parents=True, exist_ok=True)
    git_file.write_text("x", encoding="utf-8")
    wd._handle_document_event(str(git_file), "modified")
    mock_rag.ingest_file.assert_not_called()

    real_doc = tmp_path / "notes.md"
    real_doc.write_text("# hi", encoding="utf-8")
    wd._handle_document_event(str(real_doc), "modified")
    wd._handle_document_event(str(real_doc), "modified")
    assert mock_rag.ingest_file.call_count == 1


# ---------------------------------------------------------------------------
# Win64 core/dictation.py + core/briefing.py .speak()
# ---------------------------------------------------------------------------


def test_win64_dictation_input_struct_size_and_utf16(monkeypatch):
    import core.dictation as dict_mod

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(dict_mod.INPUT) == 40
    else:
        assert ctypes.sizeof(dict_mod.INPUT) == 28

    sent_calls = []

    class FakeSendInput:
        argtypes = None
        restype = None

        def __call__(self, n_inputs, arr, cb_size):
            sent_calls.append((n_inputs, cb_size))
            return n_inputs

    fake_user32 = SimpleNamespace(SendInput=FakeSendInput())
    monkeypatch.setattr(dict_mod.ctypes, "windll", SimpleNamespace(user32=fake_user32), raising=False)
    monkeypatch.setattr(dict_mod.sys, "platform", "win32")

    # Includes BMP chars, newline, and a non-BMP emoji (2 UTF-16 surrogate code units)
    dict_mod.type_unicode_text("Hi 👍\n")
    assert len(sent_calls) == 1
    n_inputs, cb_size = sent_calls[0]
    # 'H'(2) + 'i'(2) + ' '(2) + '👍'(2 surrogates * 2 = 4) + '\n'(2) = 12 INPUT structs
    assert n_inputs == 12
    assert cb_size == ctypes.sizeof(dict_mod.INPUT)


def test_kokoro_tts_speak_and_briefing_speak_hook():
    from core.briefing import BriefingAndWorkspaces
    from core.kokoro_tts import KokoroTTS

    # 1. KokoroTTS defines .speak() and degrades gracefully when pipeline is not loaded
    tts = KokoroTTS(lazy_load=True)
    assert callable(getattr(tts, "speak", None))
    assert tts.speak("Good morning") is False

    # 2. BriefingAndWorkspaces._speak_tactical_briefing calls .speak() when available
    spoken = []
    done = threading.Event()

    class MockSpeakTTS:
        def speak(self, text):
            spoken.append(text)
            done.set()

    bw = BriefingAndWorkspaces(tts=MockSpeakTTS())
    bw._speak_tactical_briefing("All systems nominal.")
    assert done.wait(timeout=2.0)
    assert spoken == ["All systems nominal."]

    # 3. Also falls back cleanly to synthesize_stream() if a custom TTS lacks .speak()
    streamed = []
    done2 = threading.Event()

    class MockStreamOnlyTTS:
        def synthesize_stream(self, text):
            streamed.append(text)
            done2.set()
            yield b"\x00\x00"

    bw2 = BriefingAndWorkspaces(tts=MockStreamOnlyTTS())
    bw2._speak_tactical_briefing("Streaming fallback works.")
    assert done2.wait(timeout=2.0)
    assert streamed == ["Streaming fallback works."]
