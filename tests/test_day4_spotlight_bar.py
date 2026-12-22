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
from PyQt6.QtCore import QEventLoop, Qt, QTimer, QUrl
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QApplication, QTextBrowser

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import ui.spotlight_bar as sb_mod
from ui.spotlight_bar import (
    DESKTOP_ACCESS,
    GlobalHotkeyThread,
    MAX_CHAT_TURNS,
    MAX_WINDOW_CAPTURE_WIDTH,
    SpotlightBar,
    VK_C,
    VK_CONTROL,
    VK_V,
    WM_CANCELMODE,
    WS_EX_TOOLWINDOW,
    _attach_thread_to_input_desktop,
    _clamp_window_bbox,
    _encode_pil_image_to_b64,
    _force_foreground_window,
    _get_window_behind_spotlight,
    capture_window_context,
    compute_drag_position,
    compute_spotlight_position,
    is_sensitive_window,
    parse_slash_command,
    render_markdown_to_html,
    strip_think_tags,
)
from ui.tokens import get_palette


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

            # Dismiss then reopen on window 2 -> refreshes capture, resets image flag, keeps chat history intact
            bar.trigger_spotlight()
            assert bar.isVisible() is False
            fake_u32.GetForegroundWindow.return_value = 0xBBB2
            bar.trigger_spotlight()
            assert events[-2:] == [("capture", 0xBBB2), ("show", 0xBBB2)]
            assert "Google Chrome" in bar.window_pill.text()
            assert bar._chat_history == [{"role": "user", "content": "old question"}]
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
        bar._last_screenshot_hwnd = 0x5555
        bar._last_screenshot_title = "server.py"
        bar._window_context = {
            "hwnd": 0x5555,
            "app_name": "VS Code",
            "window_title": "server.py",
            "bbox": (0, 0, 1280, 720),
            "image_b64": "ZmFrZV9qcGVn",
        }
        bar._window_image_sent = False

        with patch("ui.spotlight_bar.requests.post", side_effect=_fake_post), \
             patch("ui.spotlight_bar._get_window_behind_spotlight", return_value=0x5555), \
             patch("ui.spotlight_bar._get_window_metadata", return_value=("VS Code", "server.py")), \
             patch("ui.spotlight_bar.capture_window_context", return_value=dict(bar._window_context)), \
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
        with patch("ui.spotlight_bar._get_window_behind_spotlight", return_value=0x5555), \
             patch("ui.spotlight_bar.capture_window_context", return_value={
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


# ---------------------------------------------------------------------------
# 6. Live Behind-Window Z-Order Tracking & Fixed-Height Header Layout
# ---------------------------------------------------------------------------


def test_get_window_behind_spotlight_skips_invisible_tool_cloaked_and_shell():
    # Z-order chain: Spotlight(100) -> Invisible(101) -> Tool(102) -> Cloaked(103) -> Progman(104) -> Chrome(105)
    next_map = {100: 101, 101: 102, 102: 103, 103: 104, 104: 105, 105: 0}
    visible_set = {102, 103, 104, 105}
    class_map = {104: "Progman", 105: "Chrome_WidgetWin_1"}

    fake_u32 = MagicMock()
    fake_u32.GetWindow.side_effect = lambda h, _cmd: next_map.get(int(h), 0)
    fake_u32.IsWindowVisible.side_effect = lambda h: 1 if int(h) in visible_set else 0
    fake_u32.IsIconic.return_value = 0
    fake_u32.GetWindowLongW.side_effect = lambda h, _idx: WS_EX_TOOLWINDOW if int(h) == 102 else 0
    fake_u32.GetWindowTextLengthW.return_value = 12

    def _get_cls(h, buf, _n):
        cls_name = class_map.get(int(h), "GenericWnd")
        buf.value = cls_name
        return len(cls_name)

    def _get_rect(_h, rect_ptr):
        r = rect_ptr._obj
        r.left, r.top, r.right, r.bottom = (0, 0, 1280, 720)
        return 1

    fake_u32.GetClassNameW.side_effect = _get_cls
    fake_u32.GetWindowRect.side_effect = _get_rect

    fake_dwm = MagicMock()

    def _dwm_attr(h, _attr, ptr, _sz):
        ptr._obj.value = 1 if int(h) == 103 else 0
        return 0

    fake_dwm.DwmGetWindowAttribute.side_effect = _dwm_attr

    with patch.object(sb_mod.sys, "platform", "win32"):
        found = _get_window_behind_spotlight(100, u32=fake_u32, dwmapi=fake_dwm)

    assert found == 105


def test_live_window_switch_updates_pill_and_triggers_fresh_capture_on_prompt(qapp):
    import json

    sent_calls = []

    class _StreamResp:
        def __init__(self, text: str):
            self.status_code = 200
            self._lines = [
                json.dumps({"message": {"content": text}, "done": False}),
                json.dumps({"message": {"content": ""}, "done": True}),
            ]

        def iter_lines(self, decode_unicode: bool = True):
            return iter(self._lines)

        def close(self):
            pass

    def _fake_post(url, json=None, timeout=None, stream=False):
        sent_calls.append(json)
        return _StreamResp("I now see YouTube in Chrome.")

    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)

    def _wait_reply():
        loop = QEventLoop()
        QTimer.singleShot(80, loop.quit)
        loop.exec()

    try:
        bar.show()
        bar.prev_hwnd = 0x1001
        bar._last_screenshot_hwnd = 0x1001
        bar._last_screenshot_title = "Docs - Google Chrome"
        bar._window_context = {
            "hwnd": 0x1001,
            "app_name": "Google Chrome",
            "window_title": "Docs - Google Chrome",
            "bbox": (0, 0, 1280, 720),
            "image_b64": "b2xkX2ltZw==",
        }
        bar._window_image_sent = True
        bar._chat_history = [
            {"role": "user", "content": "What page is this?"},
            {"role": "assistant", "content": "Google Docs."},
        ]

        # 1. Metadata poll detects browser tab title change WITHOUT calling capture_window_context
        with patch("ui.spotlight_bar._get_window_behind_spotlight", return_value=0x1001), \
             patch("ui.spotlight_bar._get_window_metadata", return_value=("Google Chrome", "YouTube - Google Chrome")), \
             patch("ui.spotlight_bar.capture_window_context", side_effect=AssertionError("Timer must not take screenshots")):
            bar._poll_behind_window_metadata()

        assert "Viewing: Google Chrome — YouTube" in bar.window_pill.text()

        # 2. Submitting "how about now" triggers fresh capture & routes to qwen2.5vl:7b keeping prior history
        fresh_ctx = {
            "hwnd": 0x1001,
            "app_name": "Google Chrome",
            "window_title": "YouTube - Google Chrome",
            "bbox": (0, 0, 1280, 720),
            "image_b64": "bmV3X3lvdXR1YmVfaW1n",
        }
        with patch("ui.spotlight_bar._get_window_behind_spotlight", return_value=0x1001), \
             patch("ui.spotlight_bar._get_window_metadata", return_value=("Google Chrome", "YouTube - Google Chrome")), \
             patch("ui.spotlight_bar.capture_window_context", return_value=fresh_ctx) as mock_cap, \
             patch("ui.spotlight_bar.requests.post", side_effect=_fake_post), \
             patch("ui.spotlight_bar._is_spotlight_gaming_mode_active", return_value=False):
            bar.input_field.setText("how about now")
            bar.on_submit()
            _wait_reply()

        mock_cap.assert_called_once_with(0x1001)
        assert len(sent_calls) == 1
        assert sent_calls[0]["model"] == "qwen2.5vl:7b"
        assert sent_calls[0]["messages"][-1]["images"] == ["bmV3X3lvdXR1YmVfaW1n"]
        assert "Google Chrome - YouTube - Google Chrome" in sent_calls[0]["messages"][0]["content"]
        # Prior chat history preserved across tab/window switch
        assert len(bar._chat_history) == 4
        assert bar._chat_history[0]["content"] == "What page is this?"
    finally:
        bar.cleanup()
        bar.close()


def test_header_bar_and_window_pill_fixed_height_never_stretch(qapp):
    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)

    try:
        bar._window_context = {
            "hwnd": 0x2002,
            "app_name": "Antigravity IDE",
            "window_title": "spotlight_bar.py — LibraAi",
            "bbox": (0, 0, 1280, 720),
            "image_b64": "ZmFrZQ==",
        }
        bar._update_window_pill()
        bar.show()
        qapp.processEvents()

        # Compact state (transcript hidden): header & pill strictly <= 36px
        assert bar.output_box.isVisible() is False
        assert bar.header_bar.height() <= 36
        assert bar.window_pill.height() <= 36
        assert bar.window_pill.wordWrap() is False

        # Even if Spotlight is forcibly resized taller, header_bar and window_pill stay fixed height
        bar.resize(720, 420)
        qapp.processEvents()
        assert bar.header_bar.height() == 32
        assert bar.window_pill.height() == 24

        # _resize_compact collapses empty space back down
        bar._resize_compact()
        qapp.processEvents()
        assert bar.height() < 200
    finally:
        bar.cleanup()
        bar.close()


# ---------------------------------------------------------------------------
# 7. Polish Pass: Rich Markdown, Slash Commands, Privacy/Vision, Drag & Cap
# ---------------------------------------------------------------------------


def test_markdown_rendering_and_per_block_code_copy(qapp):
    code_blocks = {}
    pal = get_palette("dark")
    md = (
        "Here is **bold**, *italic*, and `inline_fn()`.\n"
        "- First bullet\n"
        "- Second bullet\n"
        "```python\n"
        "def add(a, b):\n"
        "    return a + b\n"
        "```\n"
        "```bash\n"
        "pytest -q\n"
        "```"
    )
    rendered = render_markdown_to_html(md, code_blocks=code_blocks, palette=pal)
    assert "<b>bold</b>" in rendered
    assert "<i>italic</i>" in rendered
    assert "inline_fn()" in rendered
    assert "<ul " in rendered and "<li " in rendered
    assert 'href="copy-code://0"' in rendered
    assert 'href="copy-code://1"' in rendered
    assert code_blocks[0] == "def add(a, b):\n    return a + b"
    assert code_blocks[1] == "pytest -q"

    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)
    try:
        assert isinstance(bar.output_box, QTextBrowser)
        assert bar.output_box.openExternalLinks() is False
        assert bar.output_box.openLinks() is False

        bar._on_explanation_complete(md)
        assert bar._code_blocks[0] == "def add(a, b):\n    return a + b"

        clipboard = QApplication.clipboard()
        clipboard.clear()
        bar._on_transcript_anchor_clicked(QUrl("copy-code://0"))
        assert clipboard.text() == "def add(a, b):\n    return a + b"
        assert bar.copy_btn.text() == "Copied code"
    finally:
        bar.cleanup()
        bar.close()


def test_slash_commands_and_unknown_passthrough():
    cmd, expanded, vis = parse_slash_command("/fix")
    assert cmd == "fix" and vis is True and "fix" in expanded.lower()

    cmd2, expanded2, vis2 = parse_slash_command("/FIX handle empty list")
    assert cmd2 == "fix" and vis2 is True and "handle empty list" in expanded2

    cmd3, expanded3, vis3 = parse_slash_command("/explain this traceback")
    assert cmd3 == "explain" and vis3 is True and "this traceback" in expanded3

    cmd4, expanded4, vis4 = parse_slash_command("/summarize")
    assert cmd4 == "summarize" and vis4 is True and "bullet-point" in expanded4.lower()

    # Unknown slash command & regular text pass through untouched
    cmd_u, expanded_u, vis_u = parse_slash_command("/unknown foo")
    assert cmd_u is None and expanded_u == "/unknown foo" and vis_u is False

    cmd_n, expanded_n, vis_n = parse_slash_command("hello libra")
    assert cmd_n is None and expanded_n == "hello libra" and vis_n is False


def test_vision_toggle_and_privacy_blocklist(qapp):
    # Automatic privacy blocklist checks
    assert is_sensitive_window("Bitwarden", "Vault") is True
    assert is_sensitive_window("Google Chrome", "Docs - Incognito") is True
    assert is_sensitive_window("Microsoft Edge", "Search - InPrivate") is True
    assert is_sensitive_window("VS Code", ".env — LibraAi") is True
    assert is_sensitive_window("VS Code", "vertex_sa.json — LibraAi") is True
    assert is_sensitive_window("KeePassXC", "Passwords.kdbx") is True
    assert is_sensitive_window("VS Code", "spotlight_bar.py — LibraAi") is False
    assert is_sensitive_window("Google Chrome", "YouTube") is False

    import json

    sent_models = []

    class _StreamResp:
        status_code = 200

        def iter_lines(self, decode_unicode: bool = True):
            return iter([
                json.dumps({"message": {"content": "Text-only reply."}, "done": False}),
                json.dumps({"message": {"content": ""}, "done": True}),
            ])

        def close(self):
            pass

    def _fake_post(url, json=None, timeout=None, stream=False):
        sent_models.append((json["model"], "images" in json["messages"][-1]))
        return _StreamResp()

    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)

    def _wait_reply():
        loop = QEventLoop()
        QTimer.singleShot(80, loop.quit)
        loop.exec()

    try:
        bar.prev_hwnd = 0x6001
        bar._window_context = {
            "hwnd": 0x6001,
            "app_name": "VS Code",
            "window_title": "app.py",
            "bbox": (0, 0, 1280, 720),
            "image_b64": "ZmFrZQ==",
        }

        # 1. Ctrl+Shift+V toggles Vision OFF -> skips capture & routes text-only qwen3:8b
        ev = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_V,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        )
        bar.keyPressEvent(ev)
        assert bar._vision_enabled is False
        assert bar.vision_btn.text() == "Vision: OFF"
        assert "(Vision Off)" in bar.window_pill.text()

        with patch("ui.spotlight_bar._get_window_behind_spotlight", return_value=0x6001), \
             patch("ui.spotlight_bar._get_window_metadata", return_value=("VS Code", "app.py")), \
             patch("ui.spotlight_bar.capture_window_context", side_effect=AssertionError("Must skip capture when Vision OFF")), \
             patch("ui.spotlight_bar.requests.post", side_effect=_fake_post), \
             patch("ui.spotlight_bar._is_spotlight_gaming_mode_active", return_value=False):
            bar.input_field.setText("what is on my screen")
            bar.on_submit()
            _wait_reply()

        assert sent_models[-1] == ("qwen3:8b", False)

        # 2. Re-enable Vision ON, but switch behind-window to Bitwarden -> Privacy Protected blocks capture
        bar.toggle_vision()
        assert bar._vision_enabled is True
        with patch("ui.spotlight_bar._get_window_behind_spotlight", return_value=0x6002), \
             patch("ui.spotlight_bar._get_window_metadata", return_value=("Bitwarden", "Bitwarden Vault")), \
             patch("ui.spotlight_bar.capture_window_context", side_effect=AssertionError("Must block capture on Bitwarden")), \
             patch("ui.spotlight_bar.requests.post", side_effect=_fake_post), \
             patch("ui.spotlight_bar._is_spotlight_gaming_mode_active", return_value=False):
            bar.input_field.setText("read my password")
            bar.on_submit()
            _wait_reply()

        assert bar._privacy_blocked is True
        assert bar.window_pill.text() == "Privacy Protected (Vision Paused)"
        assert sent_models[-1] == ("qwen3:8b", False)
    finally:
        bar.cleanup()
        bar.close()


def test_sliding_window_history_cap_trims_to_10_turns(qapp):
    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)
    try:
        assert MAX_CHAT_TURNS == 10
        for i in range(15):
            bar._chat_history.append({"role": "user", "content": f"q{i}"})
            bar._chat_history.append({"role": "assistant", "content": f"a{i}"})
        bar._trim_chat_history()
        assert len(bar._chat_history) == 20
        assert bar._chat_history[0] == {"role": "user", "content": "q5"}
        assert bar._chat_history[-1] == {"role": "assistant", "content": "a14"}
    finally:
        bar.cleanup()
        bar.close()


def test_drag_offset_active_monitor_clamping_and_header_height(qapp):
    assert compute_drag_position((500, 300), (120, 16)) == (380, 284)

    # Secondary monitor at x=1920..3840 -> centered horizontally on monitor 2
    x2, y2 = compute_spotlight_position((720, 140), (1920, 0, 1920, 1040))
    assert x2 == 1920 + (1920 - 720) // 2
    assert 40 <= y2 <= 1040 - 140

    # Small screen clamps cleanly inside available geometry
    xs, ys = compute_spotlight_position((720, 300), (100, 50, 600, 250))
    assert xs == 100
    assert ys == 50

    with patch.object(GlobalHotkeyThread, "start", return_value=None):
        bar = SpotlightBar(theme="dark", parent=None)
    try:
        bar.show()
        bar.resize(720, 400)
        qapp.processEvents()
        assert bar.header_bar.height() <= 36
        assert bar.header_bar.height() == 32
        assert bar.vision_btn.height() == 24
    finally:
        bar.cleanup()
        bar.close()
