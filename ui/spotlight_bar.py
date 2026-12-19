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
import sys
import threading
import time
from typing import Optional

import requests
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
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
VK_SPACE = 0x20
VK_CONTROL = 0x11
VK_C = 0x43
VK_V = 0x56
VK_L = 0x4C
WM_QUIT = 0x0012
WM_HOTKEY = 0x0312
HOTKEY_ID_SPOTLIGHT = 9001
HOTKEY_ID_SPOTLIGHT_FALLBACK = 9002

KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1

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

        try:
            h_desk = u32.OpenDesktopW("Default", 0, False, 0x01FF)
            if h_desk:
                u32.SetThreadDesktop(h_desk)
        except Exception:
            pass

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
        while self._running:
            res = u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if not isinstance(res, int) or res <= 0:
                break
            if msg.message == WM_HOTKEY and msg.wParam in (HOTKEY_ID_SPOTLIGHT, HOTKEY_ID_SPOTLIGHT_FALLBACK):
                self._safe_trigger()
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))

        u32.UnregisterHotKey(None, HOTKEY_ID_SPOTLIGHT)
        u32.UnregisterHotKey(None, HOTKEY_ID_SPOTLIGHT_FALLBACK)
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
        self.replace_btn.clicked.connect(self.inject_replacement)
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

    def trigger_spotlight(self):
        """Called when Alt + Space or Ctrl + Shift + L global hotkey fires."""
        if self.isVisible():
            self.hide()
            return

        if sys.platform == "win32":
            self.prev_hwnd = ctypes.windll.user32.GetForegroundWindow()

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
                ctypes.windll.user32.ShowWindow(hwnd, 5)
                ctypes.windll.user32.SetForegroundWindow(hwnd)
                ctypes.windll.user32.SetActiveWindow(hwnd)
            except Exception:
                pass

        self.input_field.setFocus()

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

        if sys.platform == "win32":
            ctypes.windll.user32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)
            ctypes.windll.user32.keybd_event(0x20, 0, KEYEVENTF_KEYUP, 0)

        if clipboard:
            clipboard.clear()
        time.sleep(0.01)

        _synthesize_key_combo(VK_CONTROL, VK_C)
        time.sleep(0.035)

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
            self.hide()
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
                resp = requests.post(
                    f"{self.ollama_url}/api/chat",
                    json={
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": sys_prompt},
                            {"role": "user", "content": user_msg},
                        ],
                        "stream": False,
                        "options": opts,
                    },
                    timeout=20,
                )
                if resp.status_code == 200:
                    out = resp.json().get("message", {}).get("content", "").strip()
                    self.transform_ready.emit(out)
                else:
                    self.error_ready.emit(f"Ollama error: HTTP {resp.status_code}")
            except Exception as exc:
                self.error_ready.emit(f"Inference error: {exc}")

        threading.Thread(target=_worker, daemon=True, name="SpotlightTransform").start()

    def _on_transform_complete(self, replacement: str):
        self.output_box.setPlainText(replacement)
        self.replace_btn.setFocus()

    def _on_explanation_complete(self, text: str):
        self.output_box.setPlainText(text)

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
                resp = requests.post(
                    f"{self.ollama_url}/api/chat",
                    json={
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
                    },
                    timeout=20,
                )
                if resp.status_code == 200:
                    out = resp.json().get("message", {}).get("content", "").strip()
                    self.explanation_ready.emit(out)
                else:
                    self.error_ready.emit(f"Inference error: HTTP {resp.status_code}")
            except Exception as exc:
                self.error_ready.emit(f"Error: {exc}")

        threading.Thread(target=_worker, daemon=True, name="SpotlightExplain").start()

    def inject_replacement(self):
        """Restores foreground focus to target window and injects replacement via Ctrl + V."""
        replacement = self.output_box.toPlainText()
        if not replacement or sys.platform != "win32":
            return

        self.hide()
        if self.prev_hwnd:
            ctypes.windll.user32.SetForegroundWindow(self.prev_hwnd)
            time.sleep(0.05)

        clipboard = QApplication.clipboard()
        prev_clip = clipboard.text() if clipboard else ""
        if clipboard:
            clipboard.setText(replacement)
        time.sleep(0.02)

        _synthesize_key_combo(VK_CONTROL, VK_V)
        time.sleep(0.05)

        if prev_clip and clipboard:
            clipboard.setText(prev_clip)

    def copy_output(self):
        text = self.output_box.toPlainText()
        if text:
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(text)
            self.copy_btn.setText("Copied")
            QTimer.singleShot(1500, lambda: self.copy_btn.setText("Copy"))
