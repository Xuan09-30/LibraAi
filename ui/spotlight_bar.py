"""
Project Libra — Universal 'Highlight & Ask' Global Hotkey Bar (SpotlightBar)
Obsidian Linen & Warm Brass styling + F13 fixes:
  - Top-level `import threading` (fixes NameError on transform worker)
  - Qt signal delivery from background workers (zero unsafe non-GUI QTimer calls)
  - Win32 PostThreadMessageW(tid, WM_QUIT, 0, 0) clean thread shutdown
  - Gaming Shield VRAM governor model compliance
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import importlib.util
import os
import re
import sys
import threading
import time
from typing import Optional

import requests
from PyQt6.QtCore import QEventLoop, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QGuiApplication, QKeyEvent
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from ui.tokens import FONT_MONO, get_palette


def _get_clipboard_skill():
    for folder in ["clipboard-manager", "clipboard_manager"]:
        py_path = os.path.join(PROJECT_ROOT, "skills", folder, "skill.py")
        if os.path.isfile(py_path):
            try:
                spec = importlib.util.spec_from_file_location(f"skills.{folder.replace('-', '_')}.skill", py_path)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    return mod
            except Exception:
                pass
    return None


clipboard_skill = _get_clipboard_skill()

KEYBOARD_AVAILABLE = False

# Win32 Constants
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
VK_MENU = 0x12
VK_SPACE = 0x20
VK_CONTROL = 0x11
VK_C = 0x43
VK_V = 0x56
VK_L = 0x4C
WM_QUIT = 0x0012
WM_CANCELMODE = 0x001F
WM_HOTKEY = 0x0312
SW_SHOW = 5
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040
DESKTOP_ACCESS = 0x01FF
HOTKEY_ID_SPOTLIGHT = 9001
HOTKEY_ID_SPOTLIGHT_FALLBACK = 9002

KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1

_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<think\b[^>]*>.*", re.IGNORECASE | re.DOTALL)
_ORPHAN_CLOSE_THINK_RE = re.compile(r"</think>", re.IGNORECASE)


def strip_think_tags(text: Optional[str]) -> str:
    """
    Removes raw `<think>...</think>` blocks (including multiline, repeated,
    unclosed `<think>...` tails, and orphan `</think>` tags) from model output.
    """
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", str(text))
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    cleaned = _ORPHAN_CLOSE_THINK_RE.sub("", cleaned)
    return cleaned.strip()


if sys.platform == "win32":
    try:
        user32 = ctypes.windll.user32
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.PostQuitMessage.restype = None
        user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.OpenDesktopW.restype = wintypes.HANDLE
        user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
        user32.SetThreadDesktop.restype = wintypes.BOOL
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.restype = wintypes.BOOL
    except Exception:
        pass


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", INPUT_UNION),
    ]


def _is_spotlight_gaming_mode_active() -> bool:
    try:
        from core.vram_governor import get_vram_governor
        return bool(get_vram_governor().is_gaming_lite_mode())
    except Exception:
        return False


def _attach_thread_to_input_desktop(u32=None) -> bool:
    """
    Attaches the calling Win32 thread to the active input desktop (falling back to
    the 'Default' desktop) and guarantees `CloseDesktop(hdesk)` runs in `finally`
    so no kernel HDESK handle is ever leaked. Never closes a `GetThreadDesktop` handle.
    """
    if sys.platform != "win32":
        return False
    u32 = u32 or ctypes.windll.user32
    h_desk = None
    try:
        try:
            h_desk = u32.OpenInputDesktop(0, False, DESKTOP_ACCESS)
        except Exception:
            h_desk = None
        if not h_desk:
            h_desk = u32.OpenDesktopW("Default", 0, False, DESKTOP_ACCESS)
        if not h_desk:
            return False
        return bool(u32.SetThreadDesktop(h_desk))
    except Exception:
        return False
    finally:
        if h_desk:
            try:
                u32.CloseDesktop(h_desk)
            except Exception:
                pass


def _release_hotkey_modifiers(u32=None) -> None:
    """Releases Alt and Space via SendInput KEYUP so Windows does not open the native system menu."""
    if sys.platform != "win32" or _is_spotlight_gaming_mode_active():
        return
    u32 = u32 or ctypes.windll.user32
    inputs = [
        INPUT(type=INPUT_KEYBOARD, u=INPUT_UNION(ki=KEYBDINPUT(wVk=VK_SPACE, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=None))),
        INPUT(type=INPUT_KEYBOARD, u=INPUT_UNION(ki=KEYBDINPUT(wVk=VK_MENU, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=None))),
    ]
    inp_array = (INPUT * 2)(*inputs)
    try:
        u32.SendInput(2, ctypes.byref(inp_array), ctypes.sizeof(INPUT))
    except Exception:
        pass


def _force_foreground_window(hwnd: int, prev_hwnd: Optional[int] = None, u32=None, k32=None) -> bool:
    """
    Reliably raises and focuses `hwnd` above active Windows apps by temporarily
    attaching input threads (`AttachThreadInput`) inside try/finally alongside
    topmost Z-order placement and `SetForegroundWindow`.
    """
    if sys.platform != "win32" or not hwnd:
        return False
    u32 = u32 or ctypes.windll.user32
    k32 = k32 or ctypes.windll.kernel32
    attached = False
    cur_tid = 0
    fg_tid = 0
    try:
        fg_hwnd = u32.GetForegroundWindow() or prev_hwnd
        cur_tid = int(k32.GetCurrentThreadId())
        if fg_hwnd and int(fg_hwnd) != int(hwnd):
            fg_tid = int(u32.GetWindowThreadProcessId(fg_hwnd, None))
            if fg_tid and fg_tid != cur_tid:
                attached = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
        u32.ShowWindow(hwnd, SW_SHOW)
        try:
            u32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        except Exception:
            pass
        try:
            u32.BringWindowToTop(hwnd)
        except Exception:
            pass
        ok = bool(u32.SetForegroundWindow(hwnd))
        try:
            u32.SetActiveWindow(hwnd)
        except Exception:
            pass
        return ok
    except Exception:
        return False
    finally:
        if attached and cur_tid and fg_tid:
            try:
                u32.AttachThreadInput(cur_tid, fg_tid, False)
            except Exception:
                pass


def _qt_nonblocking_delay(ms: int) -> None:
    """
    Non-blocking Qt event-loop delay backed by `QTimer.singleShot` so the UI
    thread never blocks on `time.sleep(...)`.
    """
    delay_ms = max(0, int(ms))
    if delay_ms <= 0:
        return
    if QApplication.instance() is None:
        return
    loop = QEventLoop()
    QTimer.singleShot(delay_ms, loop.quit)
    loop.exec()


def _synthesize_key_combo(vk_modifier: int, vk_key: int):
    """Synthesizes modifier + key press (e.g. Ctrl + C or Ctrl + V). Disabled in Gaming Mode."""
    if sys.platform != "win32" or _is_spotlight_gaming_mode_active():
        return
    u32 = ctypes.windll.user32
    inputs = [
        INPUT(type=INPUT_KEYBOARD, u=INPUT_UNION(ki=KEYBDINPUT(wVk=vk_modifier, wScan=0, dwFlags=0, time=0, dwExtraInfo=None))),
        INPUT(type=INPUT_KEYBOARD, u=INPUT_UNION(ki=KEYBDINPUT(wVk=vk_key, wScan=0, dwFlags=0, time=0, dwExtraInfo=None))),
        INPUT(type=INPUT_KEYBOARD, u=INPUT_UNION(ki=KEYBDINPUT(wVk=vk_key, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=None))),
        INPUT(type=INPUT_KEYBOARD, u=INPUT_UNION(ki=KEYBDINPUT(wVk=vk_modifier, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=None))),
    ]
    inp_array = (INPUT * 4)(*inputs)
    u32.SendInput(4, ctypes.byref(inp_array), ctypes.sizeof(INPUT))


class GlobalHotkeyThread(QThread):
    """Background QThread hosting low-overhead Win32 message loop for Alt + Space."""

    hotkey_triggered = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._running = True
        self._last_trigger_time = 0.0
        self._win32_thread_id: Optional[int] = None

    def _safe_trigger(self):
        now = time.time()
        if now - self._last_trigger_time < 0.35:
            return
        self._last_trigger_time = now
        self.hotkey_triggered.emit()

    def run(self):
        if sys.platform != "win32":
            return
        u32 = ctypes.windll.user32
        try:
            self._win32_thread_id = int(ctypes.windll.kernel32.GetCurrentThreadId())
        except Exception:
            self._win32_thread_id = None

        _attach_thread_to_input_desktop(u32)

        success1 = u32.RegisterHotKey(None, HOTKEY_ID_SPOTLIGHT, MOD_ALT | MOD_NOREPEAT, VK_SPACE)
        success2 = u32.RegisterHotKey(
            None, HOTKEY_ID_SPOTLIGHT_FALLBACK, MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, VK_L
        )
        if success1:
            print("[Spotlight] Global hotkey registered: [Alt + Space] -> Universal Highlight & Ask.")
        else:
            print("[Spotlight Warning]: Alt + Space in use by Windows. Fallback active.")

        if success2:
            print("[Spotlight] Fallback hotkey registered: [Ctrl + Shift + L] -> Universal Highlight & Ask.")

        if not success1 and not success2:
            print(f"[Spotlight] Failed to register global hotkeys (Error {ctypes.GetLastError()}).")
            return

        msg = wintypes.MSG()
        try:
            while self._running:
                res = u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if not isinstance(res, int) or res <= 0:
                    break
                if msg.message == WM_HOTKEY and msg.wParam in (HOTKEY_ID_SPOTLIGHT, HOTKEY_ID_SPOTLIGHT_FALLBACK):
                    self._safe_trigger()
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            try:
                u32.UnregisterHotKey(None, HOTKEY_ID_SPOTLIGHT)
            except Exception:
                pass
            try:
                u32.UnregisterHotKey(None, HOTKEY_ID_SPOTLIGHT_FALLBACK)
            except Exception:
                pass
            self._win32_thread_id = None

    def stop(self):
        self._running = False
        if sys.platform == "win32":
            try:
                u32 = ctypes.windll.user32
                if self._win32_thread_id:
                    u32.PostThreadMessageW(self._win32_thread_id, WM_QUIT, 0, 0)
                else:
                    u32.PostQuitMessage(0)
            except Exception:
                pass
        if self.isRunning():
            self.wait(800)


class SpotlightBar(QWidget):
    """
    Universal 'Highlight & Ask' Global Hotkey Bar.
    Centered, frameless HUD appearing on Alt + Space.
    Non-destructively grabs active text selection via Win32 SendInput Ctrl+C,
    preserves previous clipboard state, and performs inline transformations (Ctrl+V)
    or conversational reasoning via Ollama while respecting Gaming Shield VRAM mode.
    """

    transform_ready = pyqtSignal(str)
    explanation_ready = pyqtSignal(str)
    error_ready = pyqtSignal(str)

    def __init__(self, orchestrator=None, theme: str = "dark", parent=None):
        super().__init__(parent)
        self.orchestrator = orchestrator
        self.theme = theme
        self.prev_hwnd: Optional[int] = None
        self.active_selection: str = ""
        self.ollama_url = "http://localhost:11434"

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedWidth(720)

        self.transform_ready.connect(self._on_transform_complete)
        self.explanation_ready.connect(self._on_explanation_complete)
        self.error_ready.connect(self._on_worker_error)

        self.init_ui()

        self.hotkey_thread: Optional[GlobalHotkeyThread] = GlobalHotkeyThread(self)
        self.hotkey_thread.hotkey_triggered.connect(self.trigger_spotlight)
        self.hotkey_thread.start()

    def init_ui(self):
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(10, 10, 10, 10)
        root_layout.setSpacing(0)

        self.container = QFrame(self)
        self.container.setObjectName("SpotlightContainer")

        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(10)

        # 1. Top row: Selection pill + hint
        self.top_row = QHBoxLayout()
        self.top_row.setSpacing(8)

        self.pill_btn = QPushButton("")
        self.pill_btn.setToolTip("Click to remove captured selection context")
        self.pill_btn.clicked.connect(self.clear_selection)
        self.pill_btn.hide()
        self.top_row.addWidget(self.pill_btn)

        self.top_row.addStretch()

        self.esc_hint = QLabel("Esc to dismiss · Enter to run")
        self.top_row.addWidget(self.esc_hint)

        layout.addLayout(self.top_row)

        # 2. Input Box
        input_row = QHBoxLayout()
        input_row.setSpacing(10)

        self.icon_lbl = QLabel("›")
        self.icon_lbl.setFont(QFont("Georgia", 16, QFont.Weight.Bold))
        input_row.addWidget(self.icon_lbl)

        self.input_field = QLineEdit()
        self.input_box = self.input_field
        self.input_field.setPlaceholderText(
            "Ask Libra, or enter an inline edit (fix, rewrite, refactor, explain)..."
        )
        self.input_field.setFont(QFont("Segoe UI", 11))
        self.input_field.returnPressed.connect(self.on_submit)
        input_row.addWidget(self.input_field, stretch=1)

        layout.addLayout(input_row)

        # 3. Response Box
        self.output_box = QTextEdit()
        self.output_box.setReadOnly(True)
        self.output_box.setFixedHeight(190)
        self.output_box.hide()
        layout.addWidget(self.output_box)

        # 4. Action bar
        self.action_row = QHBoxLayout()
        self.action_row.setSpacing(8)
        self.action_row.addStretch()

        self.replace_btn = QPushButton("Replace selection")
        self.replace_btn.clicked.connect(lambda: self.inject_replacement(async_dispatch=True))
        self.replace_btn.hide()
        self.action_row.addWidget(self.replace_btn)

        self.copy_btn = QPushButton("Copy")
        self.copy_btn.clicked.connect(self.copy_output)
        self.copy_btn.hide()
        self.action_row.addWidget(self.copy_btn)

        layout.addLayout(self.action_row)
        root_layout.addWidget(self.container)

        self.apply_theme(self.theme)

    def apply_theme(self, theme: str = "dark"):
        self.theme = theme
        p = get_palette(theme)
        self.container.setStyleSheet(
            f"""
            QFrame#SpotlightContainer {{
                background-color: {p['bg_rail']};
                border: 1px solid {p['border_default']};
                border-top: 1px solid {p['border_specular']};
                border-radius: 14px;
            }}
            """
        )
        self.pill_btn.setStyleSheet(
            f"""
            QPushButton {{
                background: {p['accent_soft']};
                color: {p['accent']};
                border: 1px solid {p['accent_border']};
                border-radius: 6px;
                padding: 3px 9px;
                font-size: 11.5px;
                font-weight: 600;
                text-align: left;
            }}
            QPushButton:hover {{
                background: {p['danger_soft']};
                color: {p['danger']};
                border-color: {p['danger']};
            }}
            """
        )
        self.esc_hint.setStyleSheet(f"color: {p['text_dim']}; font-size: 11px; background: transparent;")
        self.icon_lbl.setStyleSheet(f"color: {p['accent']}; background: transparent;")
        self.input_field.setStyleSheet(
            f"""
            QLineEdit {{
                background: transparent;
                color: {p['text_primary']};
                border: none;
                padding: 4px;
                font-size: 14px;
            }}
            """
        )
        self.output_box.setStyleSheet(
            f"""
            QTextEdit {{
                background-color: {p['bg_input']};
                color: {p['text_primary']};
                border: 1px solid {p['border_subtle']};
                border-radius: 8px;
                padding: 10px;
                font-family: {FONT_MONO};
                font-size: 12.5px;
            }}
            """
        )
        self.replace_btn.setStyleSheet(
            f"""
            QPushButton {{
                background-color: {p['accent']};
                color: {p['accent_fg']};
                border: none;
                border-radius: 7px;
                padding: 6px 14px;
                font-weight: 600;
                font-size: 12.5px;
            }}
            QPushButton:hover {{ background-color: {p['accent_hover']}; }}
            """
        )
        self.copy_btn.setStyleSheet(
            f"""
            QPushButton {{
                background-color: {p['bg_surface']};
                color: {p['text_primary']};
                border: 1px solid {p['border_default']};
                border-radius: 7px;
                padding: 6px 14px;
                font-size: 12.5px;
            }}
            QPushButton:hover {{
                background-color: {p['bg_hover']};
                border-color: {p['border_strong']};
            }}
            """
        )

    def _resolve_ollama_model_and_options(self) -> tuple[str, dict]:
        """Respects Gaming Shield VRAMAutoGovernor so Spotlight never wakes GPU VRAM during games."""
        from core.model_manager import get_model_num_ctx
        try:
            from core.vram_governor import get_vram_governor

            gov = get_vram_governor()
            if gov and gov.is_gaming_lite_mode():
                cpu_model = getattr(gov, "cpu_model", "qwen3:1.7b")
                cpu_threads = int(getattr(gov, "max_cpu_threads", 2))
                return cpu_model, {
                    "num_gpu": 0,
                    "num_thread": cpu_threads,
                    "num_ctx": get_model_num_ctx(cpu_model),
                    "temperature": 0.2,
                }
        except Exception:
            pass
        return "qwen3:8b", {"temperature": 0.2, "num_ctx": get_model_num_ctx("qwen3:8b")}

    def _dismiss_spotlight(self, restore_focus: bool = True):
        """Hides the Spotlight HUD and optionally restores focus to the prior foreground window."""
        self.hide()
        if restore_focus and sys.platform == "win32" and self.prev_hwnd:
            try:
                _force_foreground_window(int(self.prev_hwnd))
            except Exception:
                pass

    def trigger_spotlight(self):
        """Called when Alt + Space or Ctrl + Shift + L global hotkey fires."""
        if self.isVisible():
            self._dismiss_spotlight(restore_focus=True)
            return

        if sys.platform == "win32":
            try:
                u32 = ctypes.windll.user32
                self.prev_hwnd = u32.GetForegroundWindow()
                # Dismiss any native Windows Alt+Space system menu on the active app
                if self.prev_hwnd:
                    try:
                        u32.PostMessageW(self.prev_hwnd, WM_CANCELMODE, 0, 0)
                    except Exception:
                        pass
            except Exception:
                self.prev_hwnd = None

        self.active_selection = self._capture_active_selection()
        if self.active_selection:
            snippet = self.active_selection.strip().replace("\n", " ")[:30]
            self.pill_btn.setText(f'[Selection: {len(self.active_selection)} chars — "{snippet}..."] ✕')
            self.pill_btn.show()
        else:
            self.pill_btn.hide()

        self.input_field.clear()
        self.output_box.clear()
        self.output_box.hide()
        self.replace_btn.hide()
        self.copy_btn.hide()

        screen_obj = QGuiApplication.primaryScreen()
        if screen_obj is not None:
            screen = screen_obj.geometry()
            x = (screen.width() - self.width()) // 2
            y = max(100, int(screen.height() * 0.18))
            self.move(x, y)

        self.show()
        self.raise_()
        self.activateWindow()

        if sys.platform == "win32":
            try:
                hwnd = int(self.winId())
                _force_foreground_window(hwnd, prev_hwnd=self.prev_hwnd)
            except Exception:
                pass

        self.input_field.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def pause_hotkeys(self):
        if getattr(self, "hotkey_thread", None):
            self.hotkey_thread.stop()
            self.hotkey_thread = None

    def resume_hotkeys(self):
        if not getattr(self, "hotkey_thread", None):
            self.hotkey_thread = GlobalHotkeyThread(self)
            self.hotkey_thread.hotkey_triggered.connect(self.trigger_spotlight)
            self.hotkey_thread.start()

    def cleanup(self):
        self.pause_hotkeys()
        self.hide()

    def _capture_active_selection(self) -> str:
        """
        Non-destructively captures text selection from the active foreground window:
        1. Backs up user's existing clipboard text into skill ring-buffer.
        2. Synthesizes Ctrl + C via SendInput (waits 35ms).
        3. Reads newly copied selection.
        4. Restores previous clipboard text so user clipboard is 100% unpolluted.
        Disabled automatically in Gaming Mode (Hard Rule 1).
        """
        if _is_spotlight_gaming_mode_active():
            return ""
        clipboard = QApplication.clipboard()
        prev_clipboard = clipboard.text() if clipboard else ""

        if prev_clipboard and clipboard_skill:
            try:
                clipboard_skill.execute({"action": "save", "text": prev_clipboard}, {})
            except Exception:
                pass

        _release_hotkey_modifiers()

        if clipboard:
            clipboard.clear()
        _qt_nonblocking_delay(10)

        _synthesize_key_combo(VK_CONTROL, VK_C)
        _qt_nonblocking_delay(35)

        captured = clipboard.text() if clipboard else ""
        if prev_clipboard and clipboard:
            clipboard.setText(prev_clipboard)

        return captured.strip() if captured else ""

    def clear_selection(self):
        self.active_selection = ""
        self.pill_btn.hide()
        self.input_field.setFocus()

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key.Key_Escape:
            self._dismiss_spotlight(restore_focus=True)
        else:
            super().keyPressEvent(event)

    def on_submit(self):
        prompt = self.input_field.text().strip()
        if not prompt:
            return

        is_transform = any(
            k in prompt.lower()
            for k in (
                "fix",
                "rewrite",
                "replace",
                "refactor",
                "correct",
                "translate",
                "format",
                "clean up",
                "optimize",
                "convert",
                "camel case",
                "snake case",
            )
        )
        if is_transform and self.active_selection:
            self._execute_transformation(prompt, self.active_selection)
        else:
            self._execute_explanation(prompt, self.active_selection)

    def _execute_transformation(self, prompt: Optional[str] = None, selection: Optional[str] = None):
        prompt = self.input_field.text().strip() if prompt is None else prompt
        selection = self.active_selection if selection is None else selection
        self.output_box.clear()
        self.output_box.setPlaceholderText("Processing inline transformation...")
        self.output_box.show()
        self.replace_btn.show()
        self.copy_btn.show()

        model_name, opts = self._resolve_ollama_model_and_options()

        def _worker():
            try:
                sys_prompt = (
                    "You are an elite code and text transformation engine. "
                    "Apply the user's requested transformation to the provided selection. "
                    "Return ONLY the replacement text. Do NOT include explanations, apologies, "
                    "or conversational markdown wrappers unless code blocks were originally present."
                )
                user_msg = f"User Request: {prompt}\n\nSelection to transform:\n{selection}"
                payload = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_msg},
                    ],
                    "stream": False,
                    "options": opts,
                }
                if "qwen3" in model_name.lower():
                    payload["think"] = False
                resp = requests.post(
                    f"{self.ollama_url}/api/chat",
                    json=payload,
                    timeout=20,
                )
                if resp.status_code == 200:
                    raw_out = resp.json().get("message", {}).get("content", "")
                    out = strip_think_tags(raw_out)
                    self.transform_ready.emit(out)
                else:
                    self.error_ready.emit(f"Ollama error: HTTP {resp.status_code}")
            except Exception as exc:
                self.error_ready.emit(f"Inference error: {exc}")

        threading.Thread(target=_worker, daemon=True, name="SpotlightTransform").start()

    def _on_transform_complete(self, replacement: str):
        self.output_box.setPlainText(strip_think_tags(replacement))
        self.replace_btn.setFocus()

    def _on_explanation_complete(self, text: str):
        self.output_box.setPlainText(strip_think_tags(text))

    def _on_worker_error(self, message: str):
        self.output_box.setPlainText(message)

    def _execute_explanation(self, prompt: Optional[str] = None, selection: Optional[str] = None):
        prompt = self.input_field.text().strip() if prompt is None else prompt
        selection = self.active_selection if selection is None else selection
        self.output_box.clear()
        self.output_box.setPlaceholderText("Thinking...")
        self.output_box.show()
        self.copy_btn.show()

        model_name, opts = self._resolve_ollama_model_and_options()

        def _worker():
            try:
                context_part = f"\nContext:\n{selection}\n" if selection else ""
                payload = {
                    "model": model_name,
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are Libra, a local desktop AI assistant. Provide concise, direct answers.",
                        },
                        {"role": "user", "content": f"{prompt}{context_part}"},
                    ],
                    "stream": False,
                    "options": opts,
                }
                if "qwen3" in model_name.lower():
                    payload["think"] = False
                resp = requests.post(
                    f"{self.ollama_url}/api/chat",
                    json=payload,
                    timeout=20,
                )
                if resp.status_code == 200:
                    raw_out = resp.json().get("message", {}).get("content", "")
                    out = strip_think_tags(raw_out)
                    self.explanation_ready.emit(out)
                else:
                    self.error_ready.emit(f"Inference error: HTTP {resp.status_code}")
            except Exception as exc:
                self.error_ready.emit(f"Error: {exc}")

        threading.Thread(target=_worker, daemon=True, name="SpotlightExplain").start()

    def inject_replacement(self, async_dispatch: bool = False):
        """
        Restores foreground focus to target window and injects sanitized replacement via Ctrl + V
        without blocking the Qt UI thread on `time.sleep`.
        """
        replacement = strip_think_tags(self.output_box.toPlainText())
        if not replacement or sys.platform != "win32":
            return

        self.hide()
        clipboard = QApplication.clipboard()
        prev_clip = clipboard.text() if clipboard else ""

        if self.prev_hwnd:
            _force_foreground_window(int(self.prev_hwnd))

        if async_dispatch:
            def _step_set_clipboard():
                if clipboard:
                    clipboard.setText(replacement)
                QTimer.singleShot(20, _step_paste)

            def _step_paste():
                _synthesize_key_combo(VK_CONTROL, VK_V)
                QTimer.singleShot(50, _step_restore)

            def _step_restore():
                if prev_clip and clipboard:
                    clipboard.setText(prev_clip)

            QTimer.singleShot(50 if self.prev_hwnd else 0, _step_set_clipboard)
            return

        if self.prev_hwnd:
            _qt_nonblocking_delay(50)

        if clipboard:
            clipboard.setText(replacement)
        _qt_nonblocking_delay(20)

        _synthesize_key_combo(VK_CONTROL, VK_V)
        _qt_nonblocking_delay(50)

        if prev_clip and clipboard:
            clipboard.setText(prev_clip)

    def copy_output(self):
        text = strip_think_tags(self.output_box.toPlainText())
        if text:
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(text)
            self.copy_btn.setText("Copied")
            QTimer.singleShot(1500, lambda: self.copy_btn.setText("Copy"))
