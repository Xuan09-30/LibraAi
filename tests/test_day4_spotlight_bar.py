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
    SpotlightBar,
    VK_C,
    VK_CONTROL,
    VK_V,
    WM_CANCELMODE,
    _attach_thread_to_input_desktop,
    _force_foreground_window,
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
        assert bar.output_box.toPlainText() == "Concise answer"

        bar._on_transform_complete("<think>plan refactor</think>def clean(): return 1")
        assert bar.output_box.toPlainText() == "def clean(): return 1"

        # Even if raw <think> were placed directly in output_box, inject_replacement sanitizes it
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
