"""
Day 4 unit tests for `ui/spotlight_bar.py`:
  1. `<think>...</think>` stripping (single-line, multiline, multiple, unclosed, orphan, case-insensitive).
  2. Win32 `HDESK` cleanup via `CloseDesktop` on both normal and exception paths (never closing `GetThreadDesktop`).
  3. Zero blocking `time.sleep` on the Qt UI thread (`trigger_spotlight`, `_capture_active_selection`, `inject_replacement`).
  4. Foreground focus reliability (`AttachThreadInput` attach/detach, `WM_CANCELMODE`, topmost raise, `input_field` focus, toggle hide, Esc dismiss).
  5. `<think>` sanitization before rendering in Spotlight UI and before pasting via `inject_replacement`.
"""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
from PyQt6.QtCore import QEventLoop, Qt, QTimer
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QApplication

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import ui.spotlight_bar as sb_mod
from ui.spotlight_bar import (
    DESKTOP_ACCESS,
    GlobalHotkeyThread,
    MAX_WINDOW_CAPTURE_WIDTH,
    SpotlightBar,
    VK_C,
    VK_CONTROL,
    VK_V,
    WM_CANCELMODE,
    _attach_thread_to_input_desktop,
    _clamp_window_bbox,
    _encode_pil_image_to_b64,
    _force_foreground_window,
    capture_window_context,
    strip_think_tags,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


# ---------------------------------------------------------------------------
# 1. <think> Tag Stripping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("<think>internal reasoning</think>Hello world", "Hello world"),
        ("<think>\nline 1\nline 2\n</think>\n\ndef foo():\n    return 42", "def foo():\n    return 42"),
        ("<THINK>a</THINK>keep<think>b</think> this", "keep this"),
        ("Answer prefix <think>truncated thought without closing tag", "Answer prefix"),
        ("<think>only unclosed thought", ""),
        ("orphan close</think> clean text", "orphan close clean text"),
        ("plain text without tags", "plain text without tags"),
        ("", ""),
        (None, ""),
    ],
)
def test_strip_think_tags_variants(raw, expected):
    assert strip_think_tags(raw) == expected


# ---------------------------------------------------------------------------
# 2. Win32 HDESK Handle Leak Prevention
# ---------------------------------------------------------------------------


def test_attach_thread_to_input_desktop_closes_handle_normal_path():
    fake_u32 = MagicMock()
    fake_u32.OpenInputDesktop.return_value = 0x1234
    fake_u32.SetThreadDesktop.return_value = 1

    with patch.object(sb_mod.sys, "platform", "win32"):
        ok = _attach_thread_to_input_desktop(fake_u32)

    assert ok is True
    fake_u32.OpenInputDesktop.assert_called_once_with(0, False, DESKTOP_ACCESS)
    fake_u32.SetThreadDesktop.assert_called_once_with(0x1234)
    fake_u32.CloseDesktop.assert_called_once_with(0x1234)
    fake_u32.GetThreadDesktop.assert_not_called()


def test_attach_thread_to_input_desktop_falls_back_to_default_and_closes():
    fake_u32 = MagicMock()
    fake_u32.OpenInputDesktop.return_value = 0
    fake_u32.OpenDesktopW.return_value = 0x5678
    fake_u32.SetThreadDesktop.return_value = 1

    with patch.object(sb_mod.sys, "platform", "win32"):
        ok = _attach_thread_to_input_desktop(fake_u32)

    assert ok is True
    fake_u32.OpenDesktopW.assert_called_once_with("Default", 0, False, DESKTOP_ACCESS)
    fake_u32.SetThreadDesktop.assert_called_once_with(0x5678)
    fake_u32.CloseDesktop.assert_called_once_with(0x5678)


def test_attach_thread_to_input_desktop_closes_handle_on_exception():
    fake_u32 = MagicMock()
    fake_u32.OpenInputDesktop.return_value = 0xABCD
    fake_u32.SetThreadDesktop.side_effect = OSError("Access denied")

    with patch.object(sb_mod.sys, "platform", "win32"):
        ok = _attach_thread_to_input_desktop(fake_u32)

    assert ok is False
    fake_u32.CloseDesktop.assert_called_once_with(0xABCD)


def test_attach_thread_to_input_desktop_skips_close_when_zero_handle():
    fake_u32 = MagicMock()
    fake_u32.OpenInputDesktop.return_value = 0
    fake_u32.OpenDesktopW.return_value = 0

    with patch.object(sb_mod.sys, "platform", "win32"):
        ok = _attach_thread_to_input_desktop(fake_u32)

    assert ok is False
    fake_u32.CloseDesktop.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Foreground Focus Reliability (AttachThreadInput + SetForegroundWindow)
# ---------------------------------------------------------------------------


def test_force_foreground_window_attaches_and_detaches_input_threads():
    fake_u32 = MagicMock()
    fake_u32.GetForegroundWindow.return_value = 0x1111
    fake_u32.GetWindowThreadProcessId.return_value = 4242
    fake_u32.AttachThreadInput.return_value = 1
    fake_u32.SetForegroundWindow.return_value = 1

    fake_k32 = MagicMock()
    fake_k32.GetCurrentThreadId.return_value = 9999

    with patch.object(sb_mod.sys, "platform", "win32"):
        ok = _force_foreground_window(0x2222, prev_hwnd=0x1111, u32=fake_u32, k32=fake_k32)

    assert ok is True
    assert fake_u32.AttachThreadInput.call_args_list[0].args == (9999, 4242, True)
    assert fake_u32.AttachThreadInput.call_args_list[-1].args == (9999, 4242, False)
    fake_u32.SetForegroundWindow.assert_called_once_with(0x2222)
    fake_u32.SetActiveWindow.assert_called_once_with(0x2222)


def test_force_foreground_window_detaches_even_on_exception():
    fake_u32 = MagicMock()
    fake_u32.GetForegroundWindow.return_value = 0x1111
    fake_u32.GetWindowThreadProcessId.return_value = 4242
    fake_u32.AttachThreadInput.return_value = 1
    fake_u32.SetForegroundWindow.side_effect = RuntimeError("boom")

    fake_k32 = MagicMock()
    fake_k32.GetCurrentThreadId.return_value = 9999

    with patch.object(sb_mod.sys, "platform", "win32"):
        ok = _force_foreground_window(0x2222, prev_hwnd=0x1111, u32=fake_u32, k32=fake_k32)

    assert ok is False
    assert fake_u32.AttachThreadInput.call_args_list[-1].args == (9999, 4242, False)


# ---------------------------------------------------------------------------
# 4. Non-Blocking UI Thread (Zero time.sleep) + Show/Hide/Focus + Sanitization
# ---------------------------------------------------------------------------


def test_spotlight_bar_source_contains_no_time_sleep():
    import ast

    src_path = os.path.join(PROJECT_ROOT, "ui", "spotlight_bar.py")
    tree = ast.parse(open(src_path, "r", encoding="utf-8").read(), filename=src_path)
    sleep_calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "sleep" and isinstance(node.func.value, ast.Name) and node.func.value.id == "time":
                sleep_calls.append(node.lineno)
    assert sleep_calls == [], f"Unexpected time.sleep call(s) at line(s): {sleep_calls}"


def _forbid_main_thread_sleep(*_args, **_kwargs):
    import threading

    if threading.current_thread() is threading.main_thread():
        raise AssertionError("UI main thread must not call time.sleep")


def test_spotlight_show_toggle_hide_esc_and_no_sleep(qapp):
    fake_u32 = MagicMock()
    fake_u32.GetForegroundWindow.return_value = 0x3333
    fake_u32.GetWindowThreadProcessId.return_value = 1234
    fake_u32.AttachThreadInput.return_value = 1
    fake_u32.SetForegroundWindow.return_value = 1

    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)

    try:
        with patch.object(sb_mod.time, "sleep", side_effect=_forbid_main_thread_sleep), \
             patch.object(sb_mod.ctypes, "windll", MagicMock(user32=fake_u32, kernel32=MagicMock(GetCurrentThreadId=MagicMock(return_value=5678)))), \
             patch("ui.spotlight_bar._synthesize_key_combo") as mock_synth, \
             patch("ui.spotlight_bar._release_hotkey_modifiers") as mock_rel:

            # 1. Trigger open
            bar.trigger_spotlight()
            assert bar.isVisible() is True
            assert bar.prev_hwnd == 0x3333
            fake_u32.PostMessageW.assert_any_call(0x3333, WM_CANCELMODE, 0, 0)
            mock_rel.assert_called_once()
            mock_synth.assert_any_call(VK_CONTROL, VK_C)

            # 2. Trigger again -> toggles closed cleanly
            bar.trigger_spotlight()
            assert bar.isVisible() is False

            # 3. Re-open then Esc dismisses cleanly
            bar.trigger_spotlight()
            assert bar.isVisible() is True
            esc_evt = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
            bar.keyPressEvent(esc_evt)
            assert bar.isVisible() is False
    finally:
        bar.cleanup()
        bar.close()


def test_spotlight_strips_think_tags_in_ui_and_async_paste(qapp):
    fake_u32 = MagicMock()
    fake_u32.GetForegroundWindow.return_value = 0x4444
    fake_u32.GetWindowThreadProcessId.return_value = 1234
    fake_u32.AttachThreadInput.return_value = 1
    fake_u32.SetForegroundWindow.return_value = 1

    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)

    try:
        bar._on_explanation_complete("<think>\nconsidering options\n</think>\nConcise answer")
        assert "Concise answer" in bar.output_box.toPlainText()
        assert "<think>" not in bar.output_box.toPlainText()
        assert bar._latest_reply == "Concise answer"

        bar._on_transform_complete("<think>plan refactor</think>def clean(): return 1")
        assert "def clean(): return 1" in bar.output_box.toPlainText()
        assert "<think>" not in bar.output_box.toPlainText()
        assert bar._latest_reply == "def clean(): return 1"

        # Even if raw <think> were placed directly in output_box, inject_replacement sanitizes it
        bar._latest_reply = ""
        bar.output_box.setPlainText("<think>hidden</think>safe_paste_value")
        bar.prev_hwnd = 0x4444
        clipboard = QApplication.clipboard()
        clipboard.setText("original_clip")

        pasted_texts = []

        def _capture_paste(mod, key):
            if mod == VK_CONTROL and key == VK_V:
                pasted_texts.append(clipboard.text())

        with patch.object(sb_mod.time, "sleep", side_effect=_forbid_main_thread_sleep), \
             patch.object(sb_mod.ctypes, "windll", MagicMock(user32=fake_u32, kernel32=MagicMock(GetCurrentThreadId=MagicMock(return_value=5678)))), \
             patch("ui.spotlight_bar._synthesize_key_combo", side_effect=_capture_paste):
            bar.inject_replacement(async_dispatch=True)
            # Pump Qt timers for 180ms so the QTimer.singleShot chain completes
            loop = QEventLoop()
            QTimer.singleShot(180, loop.quit)
            loop.exec()

        assert pasted_texts == ["safe_paste_value"]
        assert clipboard.text() == "original_clip"
    finally:
        bar.cleanup()
        bar.close()


# ---------------------------------------------------------------------------
# 5. prev_hwnd Window Capture, Multi-Turn Chat, Vision Routing, Copy & New Chat
# ---------------------------------------------------------------------------


def test_clamp_window_bbox_and_downscale_encoding():
    assert _clamp_window_bbox((-100, -50, 2200, 1200), (0, 0, 1920, 1080)) == (0, 0, 1920, 1080)
    # Minimized / degenerate rects return None
    assert _clamp_window_bbox((-32000, -32000, -31840, -31972), (0, 0, 1920, 1080)) is None
    assert _clamp_window_bbox((100, 100, 120, 120), (0, 0, 1920, 1080)) is None

    # Wide image downscales cleanly in memory to <= MAX_WINDOW_CAPTURE_WIDTH (896px)
    assert MAX_WINDOW_CAPTURE_WIDTH == 896
    wide_img = Image.new("RGB", (2560, 1440), color=(40, 90, 140))
    b64 = _encode_pil_image_to_b64(wide_img)
    assert len(b64) > 100
    import base64, io
    decoded = Image.open(io.BytesIO(base64.b64decode(b64)))
    assert decoded.width == 896
    assert decoded.height == 504


def test_capture_window_context_handles_minimized_and_valid_rects():
    # Minimized window -> skips screenshot cleanly
    fake_u32_min = MagicMock()
    fake_u32_min.GetWindowTextLengthW.return_value = 0
    fake_u32_min.IsIconic.return_value = 1
    grab_called = []

    with patch.object(sb_mod.sys, "platform", "win32"):
        ctx_min = capture_window_context(
            0x7777,
            u32=fake_u32_min,
            screen_bounds=(0, 0, 1920, 1080),
            capture_fn=lambda bbox: grab_called.append(bbox),
        )
    assert ctx_min["bbox"] is None
    assert ctx_min["image_b64"] == ""
    assert grab_called == []

    # Valid window -> clamps rect and encodes in memory
    fake_u32_ok = MagicMock()
    fake_u32_ok.GetWindowTextLengthW.return_value = 0
    fake_u32_ok.IsIconic.return_value = 0

    def _fill_rect(_hwnd, rect_ptr):
        rect = rect_ptr._obj
        rect.left, rect.top, rect.right, rect.bottom = (-20, 40, 1600, 1000)
        return 1

    fake_u32_ok.GetWindowRect.side_effect = _fill_rect
    captured_bboxes = []

    def _fake_grab(bbox):
        captured_bboxes.append(bbox)
        return Image.new("RGB", (bbox[2] - bbox[0], bbox[3] - bbox[1]), color=(20, 50, 80))

    with patch.object(sb_mod.sys, "platform", "win32"), \
         patch("ui.spotlight_bar._is_spotlight_gaming_mode_active", return_value=False):
        ctx_ok = capture_window_context(
            0x8888,
            u32=fake_u32_ok,
            screen_bounds=(0, 0, 1920, 1080),
            capture_fn=_fake_grab,
        )
    assert captured_bboxes == [(0, 40, 1600, 1000)]
    assert ctx_ok["bbox"] == (0, 40, 1600, 1000)
    assert len(ctx_ok["image_b64"]) > 100


def test_trigger_spotlight_captures_prev_hwnd_before_show_and_refreshes_on_switch(qapp):
    events = []
    fake_u32 = MagicMock()
    fake_u32.GetForegroundWindow.return_value = 0xAAA1
    fake_u32.GetWindowThreadProcessId.return_value = 1234
    fake_u32.AttachThreadInput.return_value = 1
    fake_u32.SetForegroundWindow.return_value = 1

    def _fake_capture(hwnd):
        events.append(("capture", hwnd))
        return {
            "hwnd": hwnd,
            "app_name": "VS Code" if hwnd == 0xAAA1 else "Google Chrome",
            "window_title": "main.py" if hwnd == 0xAAA1 else "Docs",
            "bbox": (0, 0, 1200, 800),
            "image_b64": "ZmFrZV9pbWc=",
        }

    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)

    orig_show = bar.show

    def _tracked_show():
        events.append(("show", bar.prev_hwnd))
        return orig_show()

    bar.show = _tracked_show  # type: ignore[method-assign]

    try:
        with patch.object(sb_mod.ctypes, "windll", MagicMock(user32=fake_u32, kernel32=MagicMock(GetCurrentThreadId=MagicMock(return_value=5678)))), \
             patch("ui.spotlight_bar.capture_window_context", side_effect=_fake_capture), \
             patch("ui.spotlight_bar._synthesize_key_combo"), \
             patch("ui.spotlight_bar._release_hotkey_modifiers"):
            # Open on window 1
            bar.trigger_spotlight()
            assert events == [("capture", 0xAAA1), ("show", 0xAAA1)]
            assert "VS Code" in bar.window_pill.text()
            bar._chat_history.append({"role": "user", "content": "old question"})
            bar._window_image_sent = True

            # Dismiss then reopen on window 2 -> refreshes capture & resets history
            bar.trigger_spotlight()
            assert bar.isVisible() is False
            fake_u32.GetForegroundWindow.return_value = 0xBBB2
            bar.trigger_spotlight()
            assert events[-2:] == [("capture", 0xBBB2), ("show", 0xBBB2)]
            assert "Google Chrome" in bar.window_pill.text()
            assert bar._chat_history == []
            assert bar._window_image_sent is False
    finally:
        bar.cleanup()
        bar.close()


def test_multiturn_chat_vision_routing_copy_latest_and_new_chat(qapp):
    import json

    sent_calls = []
    reply_queue = [
        "<think>looking at screenshot</think>That is a FastAPI route error on line 42.",
        "<think>follow up reasoning</think>Add a try/except around the JSON parse.",
        "<think>rechecking image</think>The red badge at the top right says 3 errors.",
    ]

    class _FakeStreamResp:
        def __init__(self, text: str):
            self.status_code = 200
            self.closed = False
            mid = max(1, len(text) // 2)
            self._lines = [
                json.dumps({"message": {"content": text[:mid]}, "done": False}),
                json.dumps({"message": {"content": text[mid:]}, "done": False}),
                json.dumps({"message": {"content": ""}, "done": True}),
            ]

        def iter_lines(self, decode_unicode: bool = True):
            for ln in self._lines:
                yield ln if decode_unicode else ln.encode("utf-8")

        def close(self):
            self.closed = True

    created_resps = []

    def _fake_post(url, json=None, timeout=None, stream=False):
        sent_calls.append({"url": url, "json": json, "timeout": timeout, "stream": stream})
        idx = len(sent_calls) - 1
        resp = _FakeStreamResp(reply_queue[idx])
        created_resps.append(resp)
        return resp

    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)

    def _wait_reply():
        loop = QEventLoop()
        QTimer.singleShot(80, loop.quit)
        loop.exec()

    try:
        bar.prev_hwnd = 0x5555
        bar._window_context = {
            "hwnd": 0x5555,
            "app_name": "VS Code",
            "window_title": "server.py",
            "bbox": (0, 0, 1280, 720),
            "image_b64": "ZmFrZV9qcGVn",
        }
        bar._window_image_sent = False

        with patch("ui.spotlight_bar.requests.post", side_effect=_fake_post), \
             patch("ui.spotlight_bar._is_spotlight_gaming_mode_active", return_value=False):
            # Turn 1: attaches image -> routes to local vision model (qwen2.5vl:7b) with streaming + num_ctx=8192
            bar.input_field.setText("What is wrong here?")
            bar.on_submit()
            assert bar.input_field.text() == ""
            assert "Analyzing window..." in bar.output_box.toPlainText()
            _wait_reply()

            assert len(sent_calls) == 1
            c0 = sent_calls[0]
            assert c0["stream"] is True
            assert c0["timeout"] == (10, 90)
            assert c0["json"]["stream"] is True
            assert c0["json"]["model"] == "qwen2.5vl:7b"
            assert c0["json"]["options"]["num_ctx"] == 8192
            assert c0["json"]["options"]["num_predict"] == 384
            assert "VS Code - server.py" in c0["json"]["messages"][0]["content"]
            assert c0["json"]["messages"][-1]["images"] == ["ZmFrZV9qcGVn"]
            assert created_resps[0].closed is True
            assert bar._latest_reply == "That is a FastAPI route error on line 42."
            assert "<think>" not in bar.output_box.toPlainText()

            # Turn 2: non-visual follow-up -> routes to qwen3:8b with full text history & no image
            bar.input_field.setText("How should I handle it?")
            bar.on_submit()
            _wait_reply()

            assert len(sent_calls) == 2
            c1 = sent_calls[1]
            assert c1["stream"] is True
            assert c1["timeout"] == (10, 90)
            assert c1["json"]["model"] == "qwen3:8b"
            assert c1["json"]["options"]["num_ctx"] == 8192
            assert c1["json"]["options"]["num_predict"] == 384
            assert c1["json"].get("think") is False
            assert "images" not in c1["json"]["messages"][-1]
            roles = [m["role"] for m in c1["json"]["messages"]]
            assert roles == ["system", "user", "assistant", "user"]
            assert bar._latest_reply == "Add a try/except around the JSON parse."

            # Copy button copies ONLY the latest assistant reply
            clipboard = QApplication.clipboard()
            clipboard.clear()
            bar.copy_output()
            assert clipboard.text() == "Add a try/except around the JSON parse."

            # Turn 3: visual follow-up -> re-attaches image & routes back to qwen2.5vl:7b
            bar.input_field.setText("Read the badge at the top right")
            bar.on_submit()
            _wait_reply()

            assert len(sent_calls) == 3
            c2 = sent_calls[2]
            assert c2["json"]["model"] == "qwen2.5vl:7b"
            assert c2["json"]["options"]["num_ctx"] == 8192
            assert c2["json"]["messages"][-1]["images"] == ["ZmFrZV9qcGVn"]
            assert bar._latest_reply == "The red badge at the top right says 3 errors."
            assert len(bar._chat_history) == 6
            assert "<think>" not in bar.output_box.toPlainText()

        # New Chat resets history and re-captures prev_hwnd
        with patch("ui.spotlight_bar.capture_window_context", return_value={
            "hwnd": 0x5555,
            "app_name": "VS Code",
            "window_title": "server.py",
            "bbox": (0, 0, 1280, 720),
            "image_b64": "cmVjYXB0dXJlZA==",
        }) as mock_recap:
            bar.new_chat()
        mock_recap.assert_called_once_with(0x5555)
        assert bar._chat_history == []
        assert bar._latest_reply == ""
        assert bar._window_image_sent is False
        assert bar._window_context["image_b64"] == "cmVjYXB0dXJlZA=="
    finally:
        bar.cleanup()
        bar.close()
