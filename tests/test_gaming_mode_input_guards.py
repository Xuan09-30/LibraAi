import ast
import ctypes
import os
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.vram_governor import get_vram_governor
from tools.media_controller import MediaController


@pytest.fixture(autouse=True)
def reset_gaming_mode():
    gov = get_vram_governor()
    gov.stop()
    gov.set_override_mode("off", dry_run=True)
    yield gov
    gov.set_override_mode("auto", dry_run=True)
    gov.gaming_lite_mode = False


def test_media_controller_blocks_keybd_event_in_gaming_mode_and_works_when_off(monkeypatch):
    """
    Phase 1 / Hard Rule 1:
    Verify MediaController NEVER calls user32.keybd_event while Gaming Mode is active,
    and resumes calling user32.keybd_event normally once Gaming Mode is off.
    """
    mock_user32 = MagicMock()
    fake_windll = types.SimpleNamespace(user32=mock_user32)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

    mc = MediaController()
    gov = get_vram_governor()

    # 1. Gaming Mode ON -> every media action blocked, zero keybd_event calls
    gov.set_override_mode("on", dry_run=True)
    for fn in (
        lambda: mc.pause(dry_run=False),
        lambda: mc.play_pause(dry_run=False),
        lambda: mc.next_track(dry_run=False),
        lambda: mc.prev_track(dry_run=False),
        lambda: mc.mute(dry_run=False),
    ):
        res = fn()
        assert res["status"] == "error"
    mc.volume_up(steps=2, dry_run=False)
    mc.volume_down(steps=2, dry_run=False)
    mock_user32.keybd_event.assert_not_called()

    # 2. Gaming Mode OFF -> keybd_event dispatches normally (down + up)
    gov.set_override_mode("off", dry_run=True)
    res_ok = mc.pause(dry_run=False)
    assert res_ok["status"] == "success"
    assert mock_user32.keybd_event.call_count == 2


def test_spotlight_bar_blocks_sendinput_and_keybd_event_in_gaming_mode(monkeypatch):
    """
    Phase 1 / Hard Rule 1:
    Verify SpotlightBar._synthesize_key_combo and SpotlightBar._capture_active_selection
    NEVER emit Win32 SendInput or keybd_event while Gaming Mode is active.
    """
    pytest.importorskip("PyQt6")
    from ui import spotlight_bar

    mock_user32 = MagicMock()
    fake_windll = types.SimpleNamespace(user32=mock_user32)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

    gov = get_vram_governor()

    # 1. Gaming Mode ON -> _synthesize_key_combo is a strict no-op (no SendInput)
    gov.set_override_mode("on", dry_run=True)
    spotlight_bar._synthesize_key_combo(spotlight_bar.VK_CONTROL, spotlight_bar.VK_C)
    mock_user32.SendInput.assert_not_called()

    # 2. Gaming Mode ON -> SpotlightBar._capture_active_selection returns "" immediately
    #    without touching QApplication.clipboard(), keybd_event, or SendInput
    with patch.object(
        spotlight_bar.QApplication,
        "clipboard",
        side_effect=AssertionError("clipboard must not be accessed when Gaming Mode is active"),
    ):
        captured = spotlight_bar.SpotlightBar._capture_active_selection(MagicMock())
    assert captured == ""
    mock_user32.keybd_event.assert_not_called()
    mock_user32.SendInput.assert_not_called()

    # 3. Gaming Mode OFF -> _synthesize_key_combo invokes SendInput normally
    gov.set_override_mode("off", dry_run=True)
    spotlight_bar._synthesize_key_combo(spotlight_bar.VK_CONTROL, spotlight_bar.VK_C)
    assert mock_user32.SendInput.call_count == 1


def test_no_low_level_keyboard_hooks_in_hotkey_modules():
    """
    Cross-platform static guard complementing tests/test_keyboard_no_low_level_hooks.py:
    ensures ui/spotlight_bar.py, ui/gui.py, and core/dictation.py never call
    keyboard.add_hotkey / keyboard.hook / SetWindowsHookEx.
    """
    forbidden_attrs = {"add_hotkey", "hook", "on_press", "on_release", "SetWindowsHookExW", "SetWindowsHookExA"}
    for rel_path in ("ui/spotlight_bar.py", "ui/gui.py", "core/dictation.py"):
        full = os.path.join(PROJECT_ROOT, rel_path)
        with open(full, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=full)
        attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        found = attrs & forbidden_attrs
        assert not found, f"Forbidden low-level keyboard hook attribute(s) {found} in {rel_path}"
