import ast
import os
import sys
import threading
import time
from typing import Optional
from unittest.mock import MagicMock

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def _extract_read_mic_nonblocking():
    """Extracts VoiceAssistantWorker._read_mic_nonblocking cleanly without requiring PyQt6 in headless CI."""
    gui_path = os.path.join(PROJECT_ROOT, "ui", "gui.py")
    with open(gui_path, "r", encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "VoiceAssistantWorker":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "_read_mic_nonblocking":
                    ns = {"Optional": Optional}
                    mod = ast.Module(body=[item], type_ignores=[])
                    exec(compile(mod, gui_path, "exec"), ns)
                    return ns["_read_mic_nonblocking"], src
    raise AssertionError("_read_mic_nonblocking not found in ui/gui.py")


def test_nonblocking_mic_reader_never_blocks_when_zero_frames_available():
    read_nb, src = _extract_read_mic_nonblocking()

    # 1. Stalled Windows audio stream (0 frames available) must return None WITHOUT calling blocking .read()
    stalled_stream = MagicMock()
    stalled_stream.get_read_available.return_value = 0
    stalled_stream.read.side_effect = AssertionError("Blocking .read() must NOT be called when <512 frames available!")
    assert read_nb(stalled_stream, 512) is None
    stalled_stream.get_read_available.assert_called_once()

    # 2. Stream with >=512 frames available reads normally
    active_stream = MagicMock()
    active_stream.get_read_available.return_value = 1024
    active_stream.read.return_value = b"\x00\x01" * 512
    data = read_nb(active_stream, 512)
    assert data == b"\x00\x01" * 512
    active_stream.read.assert_called_once_with(512, exception_on_overflow=False)

    # 3. None stream returns None safely
    assert read_nb(None, 512) is None

    # 4. Verify standby & listening loops no longer call raw blocking self.input_stream.read(512)
    #    (only _read_mic_nonblocking and barge-in/flush guarded by get_read_available may read)
    assert "audio_data = self._read_mic_nonblocking(self.input_stream, 512)" in src
    assert "chunk = self._read_mic_nonblocking(self.input_stream, 512)" in src
    assert "audio_data = self.input_stream.read(" not in src
    assert "chunk = self.input_stream.read(" not in src


def test_typed_text_fixes_unbound_is_game_active_and_gaming_shield_bypass():
    gui_path = os.path.join(PROJECT_ROOT, "ui", "gui.py")
    with open(gui_path, "r", encoding="utf-8") as f:
        src = f.read()

    # 1. is_game_active initialized BEFORE `while self.running:` so queued typed text can never trigger UnboundLocalError
    idx_init = src.index('is_game_active = bool(getattr(self, "is_game_active", False))')
    idx_loop = src.index("while self.running:")
    assert idx_init < idx_loop

    # 2. Gaming Shield post-STT wake-word filter ONLY applies to voice transcriptions, never typed GUI text
    assert 'if input_source == "voice" and is_game_active and not in_followup_mode:' in src
    assert (
        'if input_source == "voice" and clean_phrase in ("hey libra", "libra", "hey", "hello libra"):' in src
        or 'if input_source == "voice" and clean_phrase in ["hey libra", "libra", "hey", "hello libra"]:' in src
    )

    # 3. Worker fatal guard and text fallback helpers exist
    assert "def dispatch_text_fallback(self, text: str):" in src
    assert "def _run_worker_main(self):" in src
