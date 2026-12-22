"""
Project Libra — Universal 'Highlight & Ask' Global Hotkey Bar (SpotlightBar)
Obsidian Linen & Warm Brass styling + F13 fixes:
  - Top-level `import threading` (fixes NameError on transform worker)
  - Qt signal delivery from background workers (zero unsafe non-GUI QTimer calls)
  - Win32 PostThreadMessageW(tid, WM_QUIT, 0, 0) clean thread shutdown
  - Gaming Shield VRAM governor model compliance
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import html
import importlib.util
import io
import os
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
from PyQt6.QtCore import QEventLoop, QPoint, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QCursor, QFont, QGuiApplication, QKeyEvent
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QTextBrowser,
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
GW_HWNDNEXT = 2
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WDA_EXCLUDEFROMCAPTURE = 0x00000011
DWMWA_CLOAKED = 14
HOTKEY_ID_SPOTLIGHT = 9001
HOTKEY_ID_SPOTLIGHT_FALLBACK = 9002

KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1

_SHELL_WINDOW_CLASSES = frozenset({
    "progman",
    "workerw",
    "shell_traywnd",
    "shell_secondarytraywnd",
    "windows.ui.core.corewindow",
    "dv2controlhost",
    "msctfime ui",
    "ime",
})

_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<think\b[^>]*>.*", re.IGNORECASE | re.DOTALL)
_ORPHAN_CLOSE_THINK_RE = re.compile(r"</think>", re.IGNORECASE)
_VISUAL_FOLLOWUP_RE = re.compile(
    r"\b(?:screen|window|see|seeing|look|looking|read|showing|visible|screenshot|image|"
    r"chart|graph|table|button|icon|menu|top|bottom|left|right|color|highlight|"
    r"this page|on here|what is this|what's on|whats on|error message|"
    r"how about now|what about now|now|what am i looking|behind you)\b",
    re.IGNORECASE,
)
MAX_WINDOW_CAPTURE_WIDTH = 896
WINDOW_CAPTURE_JPEG_QUALITY = 78
MIN_WINDOW_CAPTURE_DIM = 40
MAX_CHAT_TURNS = 10
MAX_CHAT_HISTORY_MESSAGES = MAX_CHAT_TURNS * 2
SPOTLIGHT_OLLAMA_TIMEOUT = (10, 90)
SPOTLIGHT_NUM_PREDICT = 384

_SENSITIVE_WINDOW_RE = re.compile(
    r"(?:"
    r"\b(?:1password|bitwarden|keepass(?:xc)?|lastpass|dashlane|proton\s*pass)\b|"
    r"\b(?:inprivate|incognito|private\s+browsing)\b|"
    r"(?:^|[\s/\\(\[\-`\"'])\.env(?:\.[\w.-]+)?(?=$|[\s/\\)\]\-`\"':,])|"
    r"\bvertex_sa\.json\b|\bid_rsa\b|\bid_ed25519\b|"
    r"\b(?:credentials?|secrets?|keychain|wallet)\b"
    r")",
    re.IGNORECASE,
)
_SLASH_CMD_RE = re.compile(r"^/(fix|explain|summarize)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_FENCED_CODE_RE = re.compile(r"```([a-zA-Z0-9_+#.-]*)\s*\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)([^*\n]+?)(?<!\*)\*(?!\*)")


def is_sensitive_window(app_name: Optional[str], title: Optional[str]) -> bool:
    """
    Automatic privacy blocklist matching password managers, private/incognito browsers,
    and secret/credential file titles so Spotlight never screenshots sensitive windows.
    """
    combined = f"{app_name or ''} {title or ''}".strip()
    if not combined:
        return False
    return bool(_SENSITIVE_WINDOW_RE.search(combined))


def parse_slash_command(text: Optional[str]) -> Tuple[Optional[str], str, bool]:
    """
    Parses leading `/fix`, `/explain`, or `/summarize` commands (case-insensitive).
    Returns `(cmd_name, expanded_prompt, prefer_vision)`.
    Unknown `/...` commands pass through untouched as regular chat prompts.
    """
    raw = str(text or "").strip()
    if not raw:
        return None, "", False
    m = _SLASH_CMD_RE.match(raw)
    if not m:
        return None, raw, False
    cmd = m.group(1).lower()
    notes = (m.group(2) or "").strip()
    suffix = f" Additional instructions: {notes}" if notes else ""
    if cmd == "fix":
        return (
            "fix",
            f"Identify and fix any bugs or errors in the active selection or visible window. Return concise corrected code or steps.{suffix}",
            True,
        )
    if cmd == "explain":
        return (
            "explain",
            f"Clearly and concisely explain what is selected or visible in the active window.{suffix}",
            True,
        )
    return (
        "summarize",
        f"Produce a tight bullet-point summary of the active selection or visible window content.{suffix}",
        True,
    )


def _format_inline_markdown(segment: str, palette: Dict[str, str]) -> str:
    """Formats non-code Markdown text (inline code, bold, italics, bullet lists) into safe HTML."""
    lines = segment.splitlines()
    out_parts: List[str] = []
    in_list = False

    def _inline(line_txt: str) -> str:
        code_tokens: List[str] = []

        def _stash_code(match):
            idx = len(code_tokens)
            escaped_c = html.escape(match.group(1))
            code_tokens.append(
                f'<code style="background:{palette["bg_surface"]}; color:{palette["accent"]}; '
                f'padding:1px 4px; border-radius:4px; font-family:{FONT_MONO};">{escaped_c}</code>'
            )
            return f"@@INLCODE{idx}@@"

        work = _INLINE_CODE_RE.sub(_stash_code, line_txt)
        work = html.escape(work)
        work = _BOLD_RE.sub(r"<b>\1</b>", work)
        work = _ITALIC_RE.sub(r"<i>\1</i>", work)
        for idx, tok in enumerate(code_tokens):
            work = work.replace(f"@@INLCODE{idx}@@", tok)
        return work

    for line in lines:
        m_bullet = re.match(r"^\s*[-*]\s+(.+)$", line)
        if m_bullet:
            if not in_list:
                out_parts.append('<ul style="margin:4px 0 6px 16px; padding-left:0;">')
                in_list = True
            out_parts.append(f'<li style="margin-bottom:2px;">{_inline(m_bullet.group(1))}</li>')
        else:
            if in_list:
                out_parts.append("</ul>")
                in_list = False
            if line.strip():
                out_parts.append(_inline(line) + "<br>")
            elif out_parts and not out_parts[-1].endswith("</ul>"):
                out_parts.append("<br>")
    if in_list:
        out_parts.append("</ul>")
    res = "".join(out_parts)
    if res.endswith("<br>"):
        res = res[:-4]
    return res


def render_markdown_to_html(
    text: str,
    *,
    code_blocks: Dict[int, str],
    palette: Dict[str, str],
    next_id: Optional[List[int]] = None,
) -> str:
    """
    Renders finalized assistant Markdown into clean Qt-safe HTML (no QtWebEngine),
    extracting each fenced code block into `code_blocks[idx]` with a clickable
    `copy-code://<idx>` anchor.
    """
    counter = next_id if next_id is not None else [len(code_blocks)]
    parts: List[str] = []
    last_end = 0

    for m in _FENCED_CODE_RE.finditer(text or ""):
        before = (text or "")[last_end:m.start()]
        if before.strip():
            parts.append(_format_inline_markdown(before, palette))
        lang = html.escape((m.group(1) or "code").strip() or "code")
        raw_code = m.group(2).rstrip("\n")
        idx = counter[0]
        counter[0] += 1
        code_blocks[idx] = raw_code
        escaped_code = html.escape(raw_code)
        parts.append(
            f'<div style="margin:6px 0; background:{palette["bg_surface"]}; '
            f'border:1px solid {palette["border_subtle"]}; border-radius:6px; padding:6px 8px;">'
            f'<div style="margin-bottom:4px; font-size:11px; color:{palette["text_dim"]};">'
            f'<span>{lang}</span> &nbsp; '
            f'<a href="copy-code://{idx}" style="color:{palette["accent"]}; text-decoration:none; font-weight:600;">[Copy code]</a>'
            f'</div>'
            f'<pre style="margin:0; white-space:pre-wrap; font-family:{FONT_MONO}; '
            f'font-size:12px; color:{palette["text_primary"]};">{escaped_code}</pre>'
            f'</div>'
        )
        last_end = m.end()

    tail = (text or "")[last_end:]
    if tail.strip():
        parts.append(_format_inline_markdown(tail, palette))
    return "".join(parts)


def compute_drag_position(
    global_pos: Tuple[int, int],
    drag_offset: Tuple[int, int],
) -> Tuple[int, int]:
    """Computes new top-left window position from pointer global coordinates and grab offset."""
    return (int(global_pos[0]) - int(drag_offset[0]), int(global_pos[1]) - int(drag_offset[1]))


def compute_spotlight_position(
    win_size: Tuple[int, int],
    avail_rect: Tuple[int, int, int, int],
) -> Tuple[int, int]:
    """
    Centers Spotlight horizontally and places it in the upper band of `avail_rect`
    `(left, top, width, height)`, clamped strictly inside the active monitor's available geometry.
    """
    win_w, win_h = max(1, int(win_size[0])), max(1, int(win_size[1]))
    al, at, aw, ah = (int(avail_rect[0]), int(avail_rect[1]), max(1, int(avail_rect[2])), max(1, int(avail_rect[3])))
    x = al + (aw - win_w) // 2
    y = at + max(40, int(ah * 0.16))
    max_x = al + max(0, aw - win_w)
    max_y = at + max(0, ah - win_h)
    x = max(al, min(x, max_x))
    y = max(at, min(y, max_y))
    return (x, y)


class _DraggableHeaderBar(QWidget):
    """Fixed-height draggable Spotlight header that never intercepts child button clicks."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._drag_offset: Optional[QPoint] = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.position().toPoint())
            if not isinstance(child, QPushButton):
                win = self.window()
                if win is not None:
                    gpos = event.globalPosition().toPoint()
                    self._drag_offset = gpos - win.frameGeometry().topLeft()
                    self.setCursor(Qt.CursorShape.ClosedHandCursor)
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and bool(event.buttons() & Qt.MouseButton.LeftButton):
            win = self.window()
            if win is not None:
                gpos = event.globalPosition().toPoint()
                nx, ny = compute_drag_position(
                    (gpos.x(), gpos.y()),
                    (self._drag_offset.x(), self._drag_offset.y()),
                )
                win.move(nx, ny)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_offset is not None:
            self._drag_offset = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)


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


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _get_screen_bounds(u32=None) -> Tuple[int, int, int, int]:
    """Returns `(left, top, right, bottom)` for the primary/virtual screen."""
    try:
        screen_obj = QGuiApplication.primaryScreen()
        if screen_obj is not None:
            geo = screen_obj.geometry()
            return (int(geo.left()), int(geo.top()), int(geo.left() + geo.width()), int(geo.top() + geo.height()))
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            u32 = u32 or ctypes.windll.user32
            w = int(u32.GetSystemMetrics(0))
            h = int(u32.GetSystemMetrics(1))
            if w > 0 and h > 0:
                return (0, 0, w, h)
        except Exception:
            pass
    return (0, 0, 1920, 1080)


def _clamp_window_bbox(
    raw_rect: Tuple[int, int, int, int],
    screen_bounds: Tuple[int, int, int, int],
) -> Optional[Tuple[int, int, int, int]]:
    """Clamps `(left, top, right, bottom)` to `screen_bounds` and rejects minimized/degenerate rects."""
    l, t, r, b = (int(raw_rect[0]), int(raw_rect[1]), int(raw_rect[2]), int(raw_rect[3]))
    sl, st, sr, sb = (int(screen_bounds[0]), int(screen_bounds[1]), int(screen_bounds[2]), int(screen_bounds[3]))
    cl = max(sl, l)
    ct = max(st, t)
    cr = min(sr, r)
    cb = min(sb, b)
    if (cr - cl) < MIN_WINDOW_CAPTURE_DIM or (cb - ct) < MIN_WINDOW_CAPTURE_DIM:
        return None
    return (cl, ct, cr, cb)


def _encode_pil_image_to_b64(img: Any, max_width: int = MAX_WINDOW_CAPTURE_WIDTH) -> str:
    """Downscales PIL image cleanly to `max_width` and encodes as in-memory JPEG base64 (zero temp files)."""
    if img is None or not hasattr(img, "save"):
        return ""
    try:
        w, h = int(img.width), int(img.height)
        if w <= 0 or h <= 0:
            return ""
        if w > max_width:
            scale = float(max_width) / float(w)
            new_h = max(1, int(round(h * scale)))
            img = img.resize((max_width, new_h))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=WINDOW_CAPTURE_JPEG_QUALITY)
        return base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception:
        return ""


def _grab_bbox_in_memory(bbox: Tuple[int, int, int, int]):
    """Captures strictly `bbox` in memory (PIL ImageGrab -> mss fallback) with clean HDESK handling."""
    if _is_spotlight_gaming_mode_active():
        return None
    result: Dict[str, Any] = {"image": None}

    def _grab():
        _attach_thread_to_input_desktop()
        try:
            from PIL import ImageGrab

            result["image"] = ImageGrab.grab(bbox=bbox)
            return
        except Exception:
            pass
        try:
            import mss
            from PIL import Image

            l, t, r, b = bbox
            with mss.MSS() as sct:
                raw = sct.grab({"left": l, "top": t, "width": r - l, "height": b - t})
                result["image"] = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        except Exception:
            result["image"] = None

    th = threading.Thread(target=_grab, daemon=True, name="SpotlightWindowGrab")
    th.start()
    th.join(timeout=1.5)
    return result.get("image")


def _exclude_window_from_capture(hwnd: int, u32=None) -> bool:
    """Marks `hwnd` with WDA_EXCLUDEFROMCAPTURE (0x11) so screenshots never capture Spotlight itself."""
    if sys.platform != "win32" or not hwnd:
        return False
    u32 = u32 or ctypes.windll.user32
    try:
        return bool(u32.SetWindowDisplayAffinity(int(hwnd), WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


def _get_window_metadata(hwnd: Optional[int], u32=None) -> Tuple[str, str]:
    """Lightweight metadata-only lookup returning `(app_name, window_title)` for `hwnd` (never captures pixels)."""
    if sys.platform != "win32" or not hwnd:
        return "", ""
    u32 = u32 or ctypes.windll.user32
    title = ""
    try:
        length = int(u32.GetWindowTextLengthW(hwnd))
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            u32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
    except Exception:
        title = ""

    app_name = ""
    try:
        pid = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            from tools.window_context import APP_FRIENDLY_NAMES, _get_safe_process_name

            proc_name = _get_safe_process_name(int(pid.value))
            if proc_name:
                friendly = APP_FRIENDLY_NAMES.get(proc_name.lower())
                app_name = friendly[0] if friendly else proc_name.removesuffix(".exe")
    except Exception:
        app_name = ""

    return app_name, title


def _is_window_cloaked(hwnd: int, dwmapi=None) -> bool:
    """Returns True if a UWP/modern Windows window is DWM-cloaked (hidden on another virtual desktop)."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        dwm = dwmapi or ctypes.windll.dwmapi
        cloaked = wintypes.DWORD(0)
        hr = dwm.DwmGetWindowAttribute(
            int(hwnd),
            DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return int(hr) == 0 and bool(cloaked.value)
    except Exception:
        return False


def _get_window_behind_spotlight(
    spotlight_hwnd: Optional[int],
    *,
    u32=None,
    dwmapi=None,
    max_walk: int = 256,
) -> Optional[int]:
    """
    Walks the Win32 Z-order (`GetWindow(hwnd, GW_HWNDNEXT)`) starting from `spotlight_hwnd`
    and returns the top visible, non-cloaked, non-tool, non-shell app window directly behind Spotlight.
    """
    if sys.platform != "win32" or not spotlight_hwnd:
        return None
    u32 = u32 or ctypes.windll.user32
    seen = {int(spotlight_hwnd)}
    try:
        cur = u32.GetWindow(int(spotlight_hwnd), GW_HWNDNEXT)
    except Exception:
        return None

    steps = 0
    while cur and steps < max_walk:
        steps += 1
        cur_int = int(cur)
        if cur_int in seen:
            break
        seen.add(cur_int)

        try:
            if not u32.IsWindowVisible(cur_int) or u32.IsIconic(cur_int):
                cur = u32.GetWindow(cur_int, GW_HWNDNEXT)
                continue

            try:
                ex_style = int(u32.GetWindowLongW(cur_int, GWL_EXSTYLE))
                if ex_style & WS_EX_TOOLWINDOW:
                    cur = u32.GetWindow(cur_int, GW_HWNDNEXT)
                    continue
            except Exception:
                pass

            if _is_window_cloaked(cur_int, dwmapi=dwmapi):
                cur = u32.GetWindow(cur_int, GW_HWNDNEXT)
                continue

            try:
                cls_buf = ctypes.create_unicode_buffer(128)
                if u32.GetClassNameW(cur_int, cls_buf, 128) > 0:
                    if cls_buf.value.strip().lower() in _SHELL_WINDOW_CLASSES:
                        cur = u32.GetWindow(cur_int, GW_HWNDNEXT)
                        continue
            except Exception:
                pass

            title_len = int(u32.GetWindowTextLengthW(cur_int))
            if title_len <= 0:
                cur = u32.GetWindow(cur_int, GW_HWNDNEXT)
                continue

            rect = _RECT()
            if u32.GetWindowRect(cur_int, ctypes.byref(rect)):
                if (rect.right - rect.left) < MIN_WINDOW_CAPTURE_DIM or (rect.bottom - rect.top) < MIN_WINDOW_CAPTURE_DIM:
                    cur = u32.GetWindow(cur_int, GW_HWNDNEXT)
                    continue

            return cur_int
        except Exception:
            pass

        try:
            cur = u32.GetWindow(cur_int, GW_HWNDNEXT)
        except Exception:
            break

    return None


def capture_window_context(
    hwnd: Optional[int],
    *,
    u32=None,
    screen_bounds: Optional[Tuple[int, int, int, int]] = None,
    capture_fn=None,
) -> Dict[str, Any]:
    """
    Captures window title, friendly app/process name, and a cropped in-memory screenshot
    of strictly `hwnd` (the window behind Spotlight) before Spotlight is shown.
    Handles minimized/invalid rects and Gaming Mode gracefully.
    """
    ctx: Dict[str, Any] = {
        "hwnd": int(hwnd) if hwnd else None,
        "app_name": "",
        "window_title": "",
        "bbox": None,
        "image_b64": "",
    }
    if sys.platform != "win32" or not hwnd:
        return ctx

    u32 = u32 or ctypes.windll.user32
    try:
        app_name, title = _get_window_metadata(hwnd, u32=u32)
        ctx["window_title"] = title
        ctx["app_name"] = app_name

        # 3. Skip screenshot if minimized or Gaming Mode is active
        try:
            if bool(u32.IsIconic(hwnd)):
                return ctx
        except Exception:
            pass

        if _is_spotlight_gaming_mode_active():
            return ctx

        # 4. Bounding rectangle clamped to screen bounds
        rect = _RECT()
        if not u32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return ctx
        bounds = screen_bounds if screen_bounds is not None else _get_screen_bounds(u32=u32)
        bbox = _clamp_window_bbox((rect.left, rect.top, rect.right, rect.bottom), bounds)
        if bbox is None:
            return ctx
        ctx["bbox"] = bbox

        # 5. In-memory cropped screenshot
        grabber = capture_fn if capture_fn is not None else _grab_bbox_in_memory
        img = grabber(bbox)
        if img is not None:
            ctx["image_b64"] = _encode_pil_image_to_b64(img)
    except Exception:
        pass
    return ctx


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
    stream_chunk_ready = pyqtSignal(str)
    error_ready = pyqtSignal(str)

    def __init__(self, orchestrator=None, theme: str = "dark", parent=None):
        super().__init__(parent)
        self.orchestrator = orchestrator
        self.theme = theme
        self.prev_hwnd: Optional[int] = None
        self._last_captured_hwnd: Optional[int] = None
        self._last_screenshot_hwnd: Optional[int] = None
        self._last_screenshot_title: str = ""
        self.active_selection: str = ""
        try:
            from core.model_manager import resolve_ollama_host

            self.ollama_url = resolve_ollama_host()
        except Exception:
            self.ollama_url = "http://127.0.0.1:11434"
        self._chat_history: List[Dict[str, str]] = []
        self._latest_reply: str = ""
        self._code_blocks: Dict[int, str] = {}
        self._vision_enabled: bool = True
        self._privacy_blocked: bool = False
        self._window_context: Dict[str, Any] = {
            "hwnd": None,
            "app_name": "",
            "window_title": "",
            "bbox": None,
            "image_b64": "",
        }
        self._window_image_sent: bool = False
        self._in_flight: bool = False

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedWidth(720)

        self.transform_ready.connect(self._on_transform_complete)
        self.explanation_ready.connect(self._on_explanation_complete)
        self.stream_chunk_ready.connect(self._on_stream_chunk)
        self.error_ready.connect(self._on_worker_error)

        self.init_ui()
        if sys.platform == "win32":
            try:
                _exclude_window_from_capture(int(self.winId()))
            except Exception:
                pass

        # Metadata-only timer (never captures screenshots) while Spotlight is visible
        self._window_poll_timer = QTimer(self)
        self._window_poll_timer.setInterval(450)
        self._window_poll_timer.timeout.connect(self._poll_behind_window_metadata)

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

        # 1. Fixed-height draggable header bar: Window badge + Vision toggle + Selection pill + New Chat + hint
        self.header_bar = _DraggableHeaderBar(self.container)
        self.header_bar.setFixedHeight(32)
        self.header_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.top_row = QHBoxLayout(self.header_bar)
        self.top_row.setContentsMargins(0, 0, 0, 0)
        self.top_row.setSpacing(6)

        self.window_pill = QLabel("", self.header_bar)
        self.window_pill.setFixedHeight(24)
        self.window_pill.setWordWrap(False)
        self.window_pill.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.window_pill.hide()
        self.top_row.addWidget(self.window_pill, 0, Qt.AlignmentFlag.AlignVCenter)

        self.vision_btn = QPushButton("Vision: ON", self.header_bar)
        self.vision_btn.setFixedHeight(24)
        self.vision_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.vision_btn.setToolTip("Toggle behind-window screen vision (Ctrl+Shift+V)")
        self.vision_btn.clicked.connect(self.toggle_vision)
        self.top_row.addWidget(self.vision_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.pill_btn = QPushButton("", self.header_bar)
        self.pill_btn.setFixedHeight(24)
        self.pill_btn.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.pill_btn.setToolTip("Click to remove captured selection context")
        self.pill_btn.clicked.connect(self.clear_selection)
        self.pill_btn.hide()
        self.top_row.addWidget(self.pill_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.top_row.addStretch(1)

        self.new_chat_btn = QPushButton("New Chat", self.header_bar)
        self.new_chat_btn.setFixedHeight(24)
        self.new_chat_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.new_chat_btn.setToolTip("Clear Spotlight conversation and re-capture active window (Ctrl+L)")
        self.new_chat_btn.clicked.connect(self.new_chat)
        self.top_row.addWidget(self.new_chat_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.esc_hint = QLabel("Esc · Ctrl+L", self.header_bar)
        self.esc_hint.setFixedHeight(24)
        self.esc_hint.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.top_row.addWidget(self.esc_hint, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addWidget(self.header_bar, stretch=0)

        # 2. Input Box
        input_row = QHBoxLayout()
        input_row.setSpacing(10)

        self.icon_lbl = QLabel("›")
        self.icon_lbl.setFont(QFont("Georgia", 16, QFont.Weight.Bold))
        input_row.addWidget(self.icon_lbl)

        self.input_field = QLineEdit()
        self.input_box = self.input_field
        self.input_field.setPlaceholderText(
            "Ask Libra, or try /fix · /explain · /summarize..."
        )
        self.input_field.setFont(QFont("Segoe UI", 11))
        self.input_field.returnPressed.connect(self.on_submit)
        input_row.addWidget(self.input_field, stretch=1)

        layout.addLayout(input_row, stretch=0)

        # 3. Scrollable Rich-Markdown Multi-Turn Chat Transcript (QTextBrowser, zero QtWebEngine)
        self.output_box = QTextBrowser()
        self.output_box.setReadOnly(True)
        self.output_box.setOpenExternalLinks(False)
        self.output_box.setOpenLinks(False)
        self.output_box.anchorClicked.connect(self._on_transcript_anchor_clicked)
        self.output_box.setMinimumHeight(180)
        self.output_box.setMaximumHeight(280)
        self.output_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.output_box.hide()
        layout.addWidget(self.output_box, stretch=1)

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

        layout.addLayout(self.action_row, stretch=0)
        root_layout.addWidget(self.container)

        self.apply_theme(self.theme)
        self._resize_compact()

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
        self.window_pill.setStyleSheet(
            f"""
            QLabel {{
                background: {p['bg_surface']};
                color: {p['text_secondary']};
                border: 1px solid {p['border_subtle']};
                border-radius: 6px;
                padding: 3px 8px;
                font-size: 11px;
                font-weight: 500;
            }}
            """
        )
        self.new_chat_btn.setStyleSheet(
            f"""
            QPushButton {{
                background: {p['bg_surface']};
                color: {p['text_secondary']};
                border: 1px solid {p['border_default']};
                border-radius: 6px;
                padding: 2px 8px;
                font-size: 11px;
            }}
            QPushButton:hover {{
                background: {p['bg_hover']};
                color: {p['text_primary']};
                border-color: {p['border_strong']};
            }}
            """
        )
        self._style_vision_button(p)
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
            QTextBrowser {{
                background-color: {p['bg_input']};
                color: {p['text_primary']};
                border: 1px solid {p['border_subtle']};
                border-radius: 8px;
                padding: 10px;
                font-family: "Segoe UI", sans-serif;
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

    def _resolve_ollama_model_and_options(self, *, use_vision: bool = False) -> tuple[str, dict]:
        """
        Respects Gaming Shield VRAMAutoGovernor so Spotlight never wakes GPU VRAM during games.
        Routes image-attached turns to Libra's configured local vision model (`qwen2.5vl:7b` from
        `MODEL_PROFILES["vision"]`), and text-only turns to `qwen3:8b`.
        """
        from core.model_manager import MODEL_PROFILES, get_model_num_ctx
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
        if use_vision:
            vision_model = str(MODEL_PROFILES.get("vision", {}).get("model") or "qwen2.5vl:7b")
            return vision_model, {
                "temperature": 0.2,
                "num_ctx": get_model_num_ctx(vision_model),
                "num_predict": SPOTLIGHT_NUM_PREDICT,
            }
        chat_model = str(MODEL_PROFILES.get("fast_chat", {}).get("model") or "qwen3:8b")
        return chat_model, {
            "temperature": 0.2,
            "num_ctx": get_model_num_ctx(chat_model),
            "num_predict": SPOTLIGHT_NUM_PREDICT,
        }

    @staticmethod
    def _resolve_ollama_keep_alive(model_name: str, use_vision: bool = False) -> Optional[Any]:
        """
        Matches the user's `OLLAMA_KEEP_ALIVE` env var (e.g. `-1` for Forever) so Spotlight
        never shortens or forces eviction/reload of a pinned GPU model.
        """
        env_ka = os.environ.get("OLLAMA_KEEP_ALIVE", "").strip()
        if env_ka:
            try:
                return int(env_ka)
            except ValueError:
                return env_ka
        from core.model_manager import MODEL_PROFILES

        prof_key = "vision" if use_vision else "fast_chat"
        return MODEL_PROFILES.get(prof_key, {}).get("keep_alive")

    def _resize_compact(self) -> None:
        """Collapses Spotlight cleanly to its compact height whenever the transcript is hidden."""
        self.container.adjustSize()
        self.adjustSize()
        sh = self.sizeHint()
        if sh.height() > 0:
            self.resize(self.width(), sh.height())

    def _resolve_behind_window_hwnd(self) -> Optional[int]:
        """Returns the real visible app window directly behind Spotlight right now."""
        if sys.platform != "win32":
            return self.prev_hwnd
        try:
            self_hwnd = int(self.winId())
        except Exception:
            self_hwnd = 0
        behind = _get_window_behind_spotlight(self_hwnd)
        return behind if behind else self.prev_hwnd

    def _style_vision_button(self, p: Optional[Dict[str, str]] = None) -> None:
        pal = p or get_palette(self.theme)
        if self._vision_enabled:
            self.vision_btn.setText("Vision: ON")
            self.vision_btn.setStyleSheet(
                f"""
                QPushButton {{
                    background: {pal['accent_soft']};
                    color: {pal['accent']};
                    border: 1px solid {pal['accent_border']};
                    border-radius: 6px;
                    padding: 2px 8px;
                    font-size: 11px;
                    font-weight: 600;
                }}
                QPushButton:hover {{ background: {pal['bg_hover']}; }}
                """
            )
        else:
            self.vision_btn.setText("Vision: OFF")
            self.vision_btn.setStyleSheet(
                f"""
                QPushButton {{
                    background: {pal['bg_surface']};
                    color: {pal['text_dim']};
                    border: 1px solid {pal['border_subtle']};
                    border-radius: 6px;
                    padding: 2px 8px;
                    font-size: 11px;
                }}
                QPushButton:hover {{ color: {pal['text_primary']}; }}
                """
            )

    def toggle_vision(self) -> None:
        """Toggles screen vision capture ON/OFF (Ctrl+Shift+V)."""
        self._vision_enabled = not self._vision_enabled
        if not self._vision_enabled:
            self._window_context["image_b64"] = ""
            self._window_image_sent = False
        self._style_vision_button()
        self._update_window_pill()

    def _trim_chat_history(self) -> None:
        """Sliding-window cap keeping at most `MAX_CHAT_TURNS` (20 user/assistant messages)."""
        if len(self._chat_history) <= MAX_CHAT_HISTORY_MESSAGES:
            return
        trimmed = self._chat_history[-MAX_CHAT_HISTORY_MESSAGES:]
        while trimmed and trimmed[0].get("role") != "user":
            trimmed = trimmed[1:]
        self._chat_history = trimmed

    def _on_transcript_anchor_clicked(self, url: QUrl) -> None:
        raw_url = url.toString() if hasattr(url, "toString") else str(url)
        scheme = url.scheme() if hasattr(url, "scheme") else ""
        if scheme != "copy-code" and not raw_url.startswith("copy-code://"):
            return
        token = (url.host() if hasattr(url, "host") else "") or raw_url.split("copy-code://", 1)[-1].strip("/")
        try:
            if token.isdigit():
                idx = int(token)
            else:
                import ipaddress

                # Qt QUrl normalizes numeric hosts like "0" or "1" to IPv4 ("0.0.0.0", "0.0.0.1")
                idx = int(ipaddress.IPv4Address(token))
        except Exception:
            return
        code_text = self._code_blocks.get(idx)
        if code_text is None:
            return
        clipboard = QApplication.clipboard()
        if clipboard:
            clipboard.setText(code_text)
        prev_label = self.copy_btn.text()
        self.copy_btn.setText("Copied code")
        self.copy_btn.show()
        QTimer.singleShot(1500, lambda: self.copy_btn.setText(prev_label if prev_label != "Copied code" else "Copy"))

    def _position_on_active_monitor(self) -> None:
        """Positions Spotlight centered on the monitor containing `prev_hwnd` (fallback: cursor -> primary)."""
        target_screen = None
        if sys.platform == "win32" and self.prev_hwnd:
            try:
                rect = _RECT()
                if ctypes.windll.user32.GetWindowRect(int(self.prev_hwnd), ctypes.byref(rect)):
                    cx = (int(rect.left) + int(rect.right)) // 2
                    cy = (int(rect.top) + int(rect.bottom)) // 2
                    target_screen = QGuiApplication.screenAt(QPoint(cx, cy))
            except Exception:
                target_screen = None
        if target_screen is None:
            try:
                target_screen = QGuiApplication.screenAt(QCursor.pos())
            except Exception:
                target_screen = None
        if target_screen is None:
            target_screen = QGuiApplication.primaryScreen()
        if target_screen is None:
            return
        avail = target_screen.availableGeometry()
        win_h = max(self.height(), self.sizeHint().height(), 120)
        nx, ny = compute_spotlight_position(
            (self.width(), win_h),
            (avail.left(), avail.top(), avail.width(), avail.height()),
        )
        self.move(nx, ny)

    def _poll_behind_window_metadata(self) -> None:
        """Lightweight metadata-only poll (never takes screenshots) while Spotlight is visible."""
        if not self.isVisible() or sys.platform != "win32":
            return
        behind_hwnd = self._resolve_behind_window_hwnd()
        if not behind_hwnd:
            return
        app_nm, win_ttl = _get_window_metadata(behind_hwnd)
        sensitive = is_sensitive_window(app_nm, win_ttl)
        prev_hwnd = self._window_context.get("hwnd")
        prev_title = self._window_context.get("window_title", "")
        prev_app = self._window_context.get("app_name", "")
        if behind_hwnd != prev_hwnd or win_ttl != prev_title or app_nm != prev_app or sensitive != self._privacy_blocked:
            self.prev_hwnd = behind_hwnd
            self._privacy_blocked = sensitive
            self._window_context["hwnd"] = behind_hwnd
            self._window_context["app_name"] = app_nm
            self._window_context["window_title"] = win_ttl
            if sensitive or not self._vision_enabled:
                self._window_context["image_b64"] = ""
            self._update_window_pill()

    def _update_window_pill(self) -> None:
        app_nm = str(self._window_context.get("app_name") or "").strip()
        win_ttl = str(self._window_context.get("window_title") or "").strip()
        self._privacy_blocked = is_sensitive_window(app_nm, win_ttl)
        if self._privacy_blocked:
            self.window_pill.setText("Privacy Protected (Vision Paused)")
            self.window_pill.show()
            return
        if app_nm and win_ttl:
            label = f"{app_nm} — {win_ttl}"
        else:
            label = app_nm or win_ttl
        if label:
            short = label if len(label) <= 36 else (label[:33] + "...")
            suffix = " (Vision Off)" if not self._vision_enabled else ""
            self.window_pill.setText(f"Viewing: {short}{suffix}")
            self.window_pill.show()
        elif not self._vision_enabled:
            self.window_pill.setText("Viewing: (Vision Off)")
            self.window_pill.show()
        else:
            self.window_pill.hide()

    def _build_window_system_prompt(self) -> str:
        app_nm = str(self._window_context.get("app_name") or "").strip()
        win_ttl = str(self._window_context.get("window_title") or "").strip()
        if app_nm and win_ttl:
            win_desc = f"{app_nm} - {win_ttl}"
        else:
            win_desc = app_nm or win_ttl or "the active desktop window"
        return (
            f"You are Libra, a local desktop Spotlight overlay looking at the user's active window ({win_desc}). "
            "Answer questions directly and concisely about what is on that window or in the conversation. "
            "Never hallucinate text you cannot clearly read."
        )

    def _should_attach_window_image(self, prompt: str, *, force_vision: bool = False) -> bool:
        if not self._vision_enabled or self._privacy_blocked:
            return False
        if not self._window_context.get("image_b64"):
            return False
        if _is_spotlight_gaming_mode_active():
            return False
        if force_vision or not self._window_image_sent:
            return True
        return bool(_VISUAL_FOLLOWUP_RE.search(prompt or ""))

    def _render_chat_transcript(self, *, pending_status: str = "", streaming_reply: str = "") -> None:
        """
        Renders finalized assistant turns as clean Markdown HTML (with per-block
        `[Copy code]` anchors) and streaming partial text safely without jitter.
        """
        p = get_palette(self.theme)
        self._code_blocks = {}
        next_id = [0]
        blocks: List[str] = []
        for turn in self._chat_history:
            role = turn.get("role", "assistant")
            raw_content = str(turn.get("content") or "")
            if role == "user":
                escaped_u = html.escape(raw_content).replace("\n", "<br>")
                blocks.append(
                    f'<div style="margin-bottom:8px;">'
                    f'<span style="color:{p["accent"]}; font-weight:600;">You:</span> '
                    f'<span style="color:{p["text_primary"]};">{escaped_u}</span>'
                    f'</div>'
                )
            else:
                rendered_md = render_markdown_to_html(
                    raw_content,
                    code_blocks=self._code_blocks,
                    palette=p,
                    next_id=next_id,
                )
                blocks.append(
                    f'<div style="margin-bottom:10px; padding-left:6px; border-left:2px solid {p["border_default"]};">'
                    f'<span style="color:{p["text_secondary"]}; font-weight:600;">Libra:</span> '
                    f'<div style="color:{p["text_primary"]}; margin-top:2px;">{rendered_md}</div>'
                    f'</div>'
                )
        if streaming_reply:
            # Safe plain incremental rendering during streaming (avoids partial-Markdown jitter)
            esc_stream = html.escape(streaming_reply).replace("\n", "<br>")
            blocks.append(
                f'<div style="margin-bottom:10px; padding-left:6px; border-left:2px solid {p["accent_border"]};">'
                f'<span style="color:{p["text_secondary"]}; font-weight:600;">Libra:</span> '
                f'<span style="color:{p["text_primary"]};">{esc_stream}</span>'
                f'</div>'
            )
        elif pending_status:
            esc_status = html.escape(pending_status)
            blocks.append(
                f'<div style="color:{p["text_dim"]}; font-style:italic;">{esc_status}</div>'
            )

        self.output_box.setHtml("".join(blocks))
        was_hidden = not self.output_box.isVisible()
        self.output_box.show()
        if was_hidden:
            self.container.adjustSize()
            self.adjustSize()
        sb = self.output_box.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def _on_stream_chunk(self, partial_text: str):
        clean = strip_think_tags(partial_text)
        if clean:
            self._render_chat_transcript(streaming_reply=clean)

    def new_chat(self):
        """Clears Spotlight chat history and refreshes the behind-window capture for the active window behind Spotlight."""
        self._chat_history = []
        self._latest_reply = ""
        self._code_blocks = {}
        self._window_image_sent = False
        self._last_screenshot_hwnd = None
        self._last_screenshot_title = ""
        self._in_flight = False
        self.output_box.clear()
        self.output_box.hide()
        self.replace_btn.hide()
        self.copy_btn.hide()
        self._resize_compact()

        if sys.platform == "win32":
            target_hwnd = self._resolve_behind_window_hwnd()
            if target_hwnd:
                self.prev_hwnd = target_hwnd
                app_nm, win_ttl = _get_window_metadata(target_hwnd)
                self._privacy_blocked = is_sensitive_window(app_nm, win_ttl)
                if self._vision_enabled and not self._privacy_blocked:
                    self._window_context = capture_window_context(target_hwnd)
                    self._last_screenshot_hwnd = target_hwnd
                    self._last_screenshot_title = str(self._window_context.get("window_title") or "")
                else:
                    self._window_context = {
                        "hwnd": target_hwnd,
                        "app_name": app_nm,
                        "window_title": win_ttl,
                        "bbox": None,
                        "image_b64": "",
                    }
                self._last_captured_hwnd = target_hwnd
                self._update_window_pill()

        self.input_field.clear()
        self.input_field.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _dismiss_spotlight(self, restore_focus: bool = True):
        """Hides the Spotlight HUD, stops metadata polling, and optionally restores focus to `prev_hwnd`."""
        if getattr(self, "_window_poll_timer", None):
            self._window_poll_timer.stop()
        self.hide()
        if restore_focus and sys.platform == "win32" and self.prev_hwnd:
            try:
                _force_foreground_window(int(self.prev_hwnd))
            except Exception:
                pass

    def hideEvent(self, event):
        if getattr(self, "_window_poll_timer", None):
            self._window_poll_timer.stop()
        super().hideEvent(event)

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

        # Capture strictly prev_hwnd window metadata + cropped screenshot BEFORE showing Spotlight
        # (skipping screenshot when Vision is muted or window matches the privacy blocklist).
        switched_window = bool(self.prev_hwnd and self.prev_hwnd != self._last_captured_hwnd)
        app_nm, win_ttl = _get_window_metadata(self.prev_hwnd) if self.prev_hwnd else ("", "")
        self._privacy_blocked = is_sensitive_window(app_nm, win_ttl)
        if self._vision_enabled and not self._privacy_blocked:
            self._window_context = capture_window_context(self.prev_hwnd)
            self._last_screenshot_hwnd = self.prev_hwnd
            self._last_screenshot_title = str(self._window_context.get("window_title") or "")
        else:
            self._window_context = {
                "hwnd": int(self.prev_hwnd) if self.prev_hwnd else None,
                "app_name": app_nm,
                "window_title": win_ttl,
                "bbox": None,
                "image_b64": "",
            }
            self._last_screenshot_hwnd = None
            self._last_screenshot_title = ""
        if switched_window:
            self._window_image_sent = False
        self._last_captured_hwnd = self.prev_hwnd
        self._update_window_pill()

        self.active_selection = self._capture_active_selection()
        if self.active_selection:
            snippet = self.active_selection.strip().replace("\n", " ")[:30]
            self.pill_btn.setText(f'[Selection: {len(self.active_selection)} chars — "{snippet}..."] ✕')
            self.pill_btn.show()
        else:
            self.pill_btn.hide()

        self.input_field.clear()
        if self._chat_history:
            self._render_chat_transcript()
            if self._latest_reply:
                self.copy_btn.show()
        else:
            self.output_box.clear()
            self.output_box.hide()
            self.replace_btn.hide()
            self.copy_btn.hide()
            self._resize_compact()

        self._position_on_active_monitor()

        self.show()
        self.raise_()
        self.activateWindow()

        if sys.platform == "win32":
            try:
                hwnd = int(self.winId())
                _exclude_window_from_capture(hwnd)
                _force_foreground_window(hwnd, prev_hwnd=self.prev_hwnd)
            except Exception:
                pass

        if getattr(self, "_window_poll_timer", None):
            self._window_poll_timer.start()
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
        if getattr(self, "_window_poll_timer", None):
            self._window_poll_timer.stop()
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
        mods = event.modifiers()
        if event.key() == Qt.Key.Key_Escape:
            self._dismiss_spotlight(restore_focus=True)
        elif (
            event.key() == Qt.Key.Key_V
            and bool(mods & Qt.KeyboardModifier.ControlModifier)
            and bool(mods & Qt.KeyboardModifier.ShiftModifier)
        ):
            self.toggle_vision()
        elif (
            event.key() == Qt.Key.Key_L
            and bool(mods & Qt.KeyboardModifier.ControlModifier)
        ):
            self.new_chat()
        else:
            super().keyPressEvent(event)

    def on_submit(self):
        prompt = self.input_field.text().strip()
        if not prompt or self._in_flight:
            return
        self.input_field.clear()

        cmd, expanded_prompt, prefer_vision = parse_slash_command(prompt)
        if cmd == "fix" and self.active_selection:
            self._execute_transformation(expanded_prompt, self.active_selection)
            return
        if cmd in ("fix", "explain", "summarize"):
            self._execute_explanation(
                expanded_prompt,
                self.active_selection,
                force_vision=prefer_vision,
                display_prompt=prompt,
            )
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
        self._in_flight = True
        self._chat_history.append({"role": "user", "content": prompt})
        self._trim_chat_history()
        self._render_chat_transcript(pending_status="Processing inline transformation...")
        self.replace_btn.show()
        self.copy_btn.show()

        model_name, opts = self._resolve_ollama_model_and_options(use_vision=False)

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
                ka = self._resolve_ollama_keep_alive(model_name, use_vision=False)
                if ka is not None:
                    payload["keep_alive"] = ka
                if "qwen3" in model_name.lower():
                    payload["think"] = False
                resp = requests.post(
                    f"{self.ollama_url}/api/chat",
                    json=payload,
                    timeout=SPOTLIGHT_OLLAMA_TIMEOUT,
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
        self._in_flight = False
        clean = strip_think_tags(replacement)
        self._latest_reply = clean
        self._chat_history.append({"role": "assistant", "content": clean})
        self._trim_chat_history()
        self._render_chat_transcript()
        self.replace_btn.show()
        self.copy_btn.show()
        self.replace_btn.setFocus()

    def _on_explanation_complete(self, text: str):
        self._in_flight = False
        clean = strip_think_tags(text)
        self._latest_reply = clean
        self._chat_history.append({"role": "assistant", "content": clean})
        self._trim_chat_history()
        self._render_chat_transcript()
        self.copy_btn.show()
        self.input_field.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _on_worker_error(self, message: str):
        self._in_flight = False
        clean = strip_think_tags(message)
        self._latest_reply = clean
        self._chat_history.append({"role": "assistant", "content": clean})
        self._trim_chat_history()
        self._render_chat_transcript()
        self.input_field.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _execute_explanation(
        self,
        prompt: Optional[str] = None,
        selection: Optional[str] = None,
        *,
        force_vision: bool = False,
        display_prompt: Optional[str] = None,
    ):
        prompt = self.input_field.text().strip() if prompt is None else prompt
        selection = self.active_selection if selection is None else selection
        if not prompt:
            return

        # Resolve current window behind Spotlight & refresh cropped 896px screenshot if allowed
        # (blocked automatically when Vision is OFF or behind-window matches privacy blocklist).
        visual_cue = bool(force_vision or _VISUAL_FOLLOWUP_RE.search(prompt or ""))
        behind_hwnd = self._resolve_behind_window_hwnd()
        if behind_hwnd and sys.platform == "win32" and not _is_spotlight_gaming_mode_active():
            cur_app, cur_title = _get_window_metadata(behind_hwnd)
            if cur_app or cur_title:
                self._window_context["hwnd"] = behind_hwnd
                self._window_context["app_name"] = cur_app
                self._window_context["window_title"] = cur_title
            self._privacy_blocked = is_sensitive_window(
                self._window_context.get("app_name"),
                self._window_context.get("window_title"),
            )
            if self._privacy_blocked or not self._vision_enabled:
                self._window_context["image_b64"] = ""
                self._update_window_pill()
            else:
                self._update_window_pill()
                target_changed = (
                    behind_hwnd != self._last_screenshot_hwnd
                    or (bool(cur_title) and cur_title != self._last_screenshot_title)
                )
                if target_changed or (not self._window_image_sent and not self._window_context.get("image_b64")) or visual_cue:
                    fresh = capture_window_context(behind_hwnd)
                    if fresh.get("image_b64"):
                        self._window_context = fresh
                        self.prev_hwnd = behind_hwnd
                        self._last_captured_hwnd = behind_hwnd
                        self._last_screenshot_hwnd = behind_hwnd
                        self._last_screenshot_title = str(fresh.get("window_title") or "")
                        self._window_image_sent = False
                        self._update_window_pill()

        attach_image = self._should_attach_window_image(prompt, force_vision=force_vision)
        image_b64 = str(self._window_context.get("image_b64") or "") if attach_image else ""
        if attach_image and image_b64:
            self._window_image_sent = True

        self._in_flight = True
        self._chat_history.append({"role": "user", "content": display_prompt or prompt})
        self._trim_chat_history()
        self._render_chat_transcript(
            pending_status="Analyzing window..." if image_b64 else "Libra is thinking..."
        )
        self.copy_btn.show()

        model_name, opts = self._resolve_ollama_model_and_options(use_vision=bool(image_b64))
        keep_alive = self._resolve_ollama_keep_alive(model_name, use_vision=bool(image_b64))
        sys_prompt = self._build_window_system_prompt()

        # Build multi-turn messages snapshot from trimmed history (attaching image strictly to latest user turn)
        self._trim_chat_history()
        messages: List[Dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        history_snapshot = list(self._chat_history)
        for idx, turn in enumerate(history_snapshot):
            msg_content = turn["content"]
            if idx == len(history_snapshot) - 1 and turn["role"] == "user":
                msg_content = prompt
                if selection:
                    msg_content = f"{prompt}\n\nSelected Text:\n{selection}"
            msg: Dict[str, Any] = {
                "role": turn["role"],
                "content": msg_content,
            }
            if idx == len(history_snapshot) - 1 and turn["role"] == "user" and image_b64:
                msg["images"] = [image_b64]
            messages.append(msg)

        def _worker():
            resp = None
            try:
                import json

                payload: Dict[str, Any] = {
                    "model": model_name,
                    "messages": messages,
                    "stream": True,
                    "options": opts,
                }
                if keep_alive is not None:
                    payload["keep_alive"] = keep_alive
                if "qwen3" in model_name.lower() and "vl" not in model_name.lower():
                    payload["think"] = False
                resp = requests.post(
                    f"{self.ollama_url}/api/chat",
                    json=payload,
                    timeout=SPOTLIGHT_OLLAMA_TIMEOUT,
                    stream=True,
                )
                if getattr(resp, "status_code", None) != 200:
                    self.error_ready.emit(f"Inference error: HTTP {getattr(resp, 'status_code', 'unknown')}")
                    return

                raw_parts: List[str] = []
                used_stream = False
                if hasattr(resp, "iter_lines"):
                    try:
                        lines_iter = resp.iter_lines(decode_unicode=True)
                    except TypeError:
                        lines_iter = resp.iter_lines()
                    for raw_line in lines_iter:
                        if not raw_line:
                            continue
                        used_stream = True
                        line_str = (
                            raw_line.decode("utf-8", errors="replace").strip()
                            if isinstance(raw_line, bytes)
                            else str(raw_line).strip()
                        )
                        if not line_str:
                            continue
                        try:
                            chunk = json.loads(line_str)
                        except Exception:
                            continue
                        if isinstance(chunk, dict):
                            msg_obj = chunk.get("message")
                            piece = ""
                            if isinstance(msg_obj, dict) and msg_obj.get("content"):
                                piece = str(msg_obj.get("content"))
                            elif chunk.get("response"):
                                piece = str(chunk.get("response"))
                            if piece:
                                raw_parts.append(piece)
                                self.stream_chunk_ready.emit("".join(raw_parts))
                            if chunk.get("done"):
                                break

                if used_stream:
                    out = strip_think_tags("".join(raw_parts))
                else:
                    raw_out = resp.json().get("message", {}).get("content", "")
                    out = strip_think_tags(raw_out)
                self.explanation_ready.emit(out)
            except Exception as exc:
                self.error_ready.emit(f"Error: {exc}")
            finally:
                if resp is not None and hasattr(resp, "close"):
                    try:
                        resp.close()
                    except Exception:
                        pass

        threading.Thread(target=_worker, daemon=True, name="SpotlightExplain").start()

    def inject_replacement(self, async_dispatch: bool = False):
        """
        Restores foreground focus to target window and injects sanitized replacement via Ctrl + V
        without blocking the Qt UI thread on `time.sleep`.
        """
        raw_text = self._latest_reply if self._latest_reply else self.output_box.toPlainText()
        replacement = strip_think_tags(raw_text)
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
        raw_text = self._latest_reply if self._latest_reply else self.output_box.toPlainText()
        text = strip_think_tags(raw_text)
        if text:
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(text)
            self.copy_btn.setText("Copied")
            QTimer.singleShot(1500, lambda: self.copy_btn.setText("Copy"))
