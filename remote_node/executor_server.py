"""
Project Libra — Remote Ubuntu Execution Node (Part B)

Lightweight, token-authenticated FastAPI server intended to run inside a dedicated
Linux X11 desktop (e.g., TigerVNC + XFCE on DISPLAY=:1) on a separate host over
Tailscale. Exposes bounded screen capture, mouse/keyboard input, window focus,
and Chromium/Chrome CDP launch endpoints for Project Libra's RemoteGUIControlAgent.

Security model:
  - Bind strictly to your Tailscale IP via EXECUTOR_BIND_HOST (defaults to 127.0.0.1).
  - Requires EXECUTOR_TOKEN (>= 16 characters, non-placeholder) on EVERY request via
    `Authorization: Bearer <token>` or `X-Executor-Token: <token>`.
  - Never expose port 8790 or noVNC port 6080 to the public internet or untrusted peers.
"""

from __future__ import annotations

import hmac
import inspect
import io
import ipaddress
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

try:
    from PIL import Image, ImageDraw
    PIL_AVAILABLE = True
except ImportError:
    Image = None
    ImageDraw = None
    PIL_AVAILABLE = False

try:
    import mss
    MSS_AVAILABLE = True
except ImportError:
    mss = None
    MSS_AVAILABLE = False

try:
    import psutil  # type: ignore
    PSUTIL_AVAILABLE = True
except ImportError:
    psutil = None
    PSUTIL_AVAILABLE = False

_SERVER_START_TIME = time.monotonic()

EXECUTOR_PROTOCOL_VERSION = 2
EXECUTOR_BUILD_ID = "2026-12-15-v2.3"


_TAILSCALE_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

_DISALLOWED_LAUNCH_BINARIES = frozenset({
    "sh", "bash", "zsh", "dash", "fish", "csh", "ksh",
    "python", "python3", "perl", "ruby", "node", "php", "lua",
    "curl", "wget", "nc", "ncat", "netcat", "socat", "ssh", "scp",
    "sudo", "su", "pkexec", "rm", "dd", "mkfs", "chmod", "chown", "kill", "killall",
})

GUI_APP_ALLOWLIST = frozenset({
    "chrome", "chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
    "browser", "firefox",
    "discord", "discord-canary",
    "whatsapp", "whatsapp-for-linux", "whatsapp-desktop",
    "spotify",
    "vscode", "code",
    "terminal", "xfce4-terminal", "x-terminal-emulator", "gnome-terminal", "konsole", "xterm",
    "files", "file manager", "file system", "thunar", "nautilus", "dolphin", "pcmanfm",
    "text editor", "editor", "mousepad", "gedit", "xed", "kate",
    "gmail", "youtube", "telegram", "slack", "libreoffice", "vlc", "calculator", "gnome-calculator",
})


def is_allowed_gui_app(app_name: str) -> bool:
    """
    S1 Safety Invariant: `POST /apps/launch` accepts only apps in the explicit GUI allowlist
    (plus optional non-shell `EXECUTOR_EXTRA_ALLOWED_APPS`), never arbitrary binaries or paths.
    """
    clean = str(app_name or "").strip().lower()
    if not clean or "/" in clean or "\\" in clean:
        return False
    if clean in _DISALLOWED_LAUNCH_BINARIES:
        return False
    if clean in GUI_APP_ALLOWLIST:
        return True
    extra_raw = os.environ.get("EXECUTOR_EXTRA_ALLOWED_APPS", "")
    if extra_raw:
        extras = {
            item.strip().lower()
            for item in extra_raw.split(",")
            if item.strip() and item.strip().lower() not in _DISALLOWED_LAUNCH_BINARIES
        }
        if clean in extras:
            return True
    return False


def is_allowed_executor_bind_host(host: str) -> bool:
    """
    S3 Safety Invariant: Executor binds strictly to loopback (`127.0.0.1`, `::1`, `localhost`)
    or a Tailscale CGNAT address (`100.64.0.0/10`), never `0.0.0.0` or LAN/public interfaces
    unless `EXECUTOR_ALLOW_UNSAFE_BIND=1` is explicitly set.
    """
    if os.environ.get("EXECUTOR_ALLOW_UNSAFE_BIND", "0").strip() == "1":
        return True
    clean = str(host or "").strip().lower()
    if not clean:
        return False
    if clean in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(clean)
        if ip.is_loopback:
            return True
        if isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT_NET:
            return True
    except ValueError:
        return False
    return False


class AppNotFoundError(RuntimeError):
    """Raised when a requested application binary cannot be resolved on the node."""

    def __init__(self, app: str, tried: Optional[List[str]] = None, message: Optional[str] = None):
        self.app = str(app or "")
        self.tried = list(tried or [])
        tried_txt = ", ".join(self.tried) if self.tried else self.app
        super().__init__(message or f"Application '{self.app}' not found (tried: {tried_txt}).")


PLACEHOLDER_TOKENS = frozenset({
    "",
    "YOUR_REMOTE_EXECUTOR_TOKEN",
    "CHANGE_ME",
    "REPLACE_ME",
    "TOKEN",
    "SECRET",
})
MIN_TOKEN_LENGTH = 16

VALID_KEY_RE = re.compile(r"^[a-zA-Z0-9_+\-]{1,24}$")
ALLOWED_BUTTONS = frozenset({"left", "right", "middle"})

# Map common PyAutoGUI key names to X11 keysyms for xdotool fallback
XDOTOOL_KEY_MAP = {
    "ctrl": "Control_L",
    "control": "Control_L",
    "alt": "Alt_L",
    "shift": "Shift_L",
    "win": "Super_L",
    "lwin": "Super_L",
    "rwin": "Super_R",
    "super": "Super_L",
    "meta": "Meta_L",
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
    "pgup": "Prior",
    "pgdn": "Next",
    **{f"f{i}": f"F{i}" for i in range(1, 13)},
}


def is_valid_server_token(token: Optional[str]) -> bool:
    """Returns True if the configured server token meets minimum strength requirements."""
    if not token or not isinstance(token, str):
        return False
    cleaned = token.strip()
    if len(cleaned) < MIN_TOKEN_LENGTH:
        return False
    if cleaned.upper() in PLACEHOLDER_TOKENS or cleaned.upper().startswith("YOUR_"):
        return False
    return True


# ---------------------------------------------------------------------------
# Pydantic Request Models
# ---------------------------------------------------------------------------

def _reject_bool_coord(v: Any) -> Any:
    if isinstance(v, bool):
        raise ValueError("Boolean is not a valid coordinate")
    return v


class MoveRequest(BaseModel):
    x: Optional[int] = Field(None, ge=0)
    y: Optional[int] = Field(None, ge=0)
    duration: float = Field(0.0, ge=0.0, le=3.0)
    at_current: bool = Field(False)

    @field_validator("x", "y", mode="before")
    @classmethod
    def reject_bool_coords(cls, v: Any) -> Any:
        return _reject_bool_coord(v)


class HoverRequest(BaseModel):
    x: Optional[int] = Field(None, ge=0)
    y: Optional[int] = Field(None, ge=0)
    duration: float = Field(0.35, ge=0.0, le=3.0)
    dwell_sec: float = Field(0.25, ge=0.0, le=5.0)
    at_current: bool = Field(False)

    @field_validator("x", "y", mode="before")
    @classmethod
    def reject_bool_coords(cls, v: Any) -> Any:
        return _reject_bool_coord(v)


class ClickRequest(BaseModel):
    x: Optional[int] = Field(None, ge=0)
    y: Optional[int] = Field(None, ge=0)
    button: str = Field("left")
    clicks: int = Field(1, ge=1, le=3)
    verify_change: bool = Field(True)
    move_duration: float = Field(0.0, ge=0.0, le=3.0)
    hover_delay: float = Field(0.0, ge=0.0, le=5.0)
    at_current: bool = Field(False)

    @field_validator("x", "y", mode="before")
    @classmethod
    def reject_bool_coords(cls, v: Any) -> Any:
        return _reject_bool_coord(v)

    @field_validator("button")
    @classmethod
    def validate_button(cls, v: str) -> str:
        low = (v or "left").strip().lower()
        if low not in ALLOWED_BUTTONS:
            raise ValueError(f"Unsupported mouse button '{v}'. Must be one of {sorted(ALLOWED_BUTTONS)}.")
        return low


class DoubleClickRequest(BaseModel):
    x: Optional[int] = Field(None, ge=0)
    y: Optional[int] = Field(None, ge=0)
    button: str = Field("left")
    verify_change: bool = Field(True)
    move_duration: float = Field(0.0, ge=0.0, le=3.0)
    hover_delay: float = Field(0.0, ge=0.0, le=5.0)
    at_current: bool = Field(False)

    @field_validator("x", "y", mode="before")
    @classmethod
    def reject_bool_coords(cls, v: Any) -> Any:
        return _reject_bool_coord(v)

    @field_validator("button")
    @classmethod
    def validate_dc_button(cls, v: str) -> str:
        low = (v or "left").strip().lower()
        if low not in ALLOWED_BUTTONS:
            raise ValueError(f"Unsupported mouse button '{v}'. Must be one of {sorted(ALLOWED_BUTTONS)}.")
        return low


class DragRequest(BaseModel):
    x1: Optional[int] = Field(None, ge=0)
    y1: Optional[int] = Field(None, ge=0)
    x2: Optional[int] = Field(None, ge=0)
    y2: Optional[int] = Field(None, ge=0)
    duration: float = Field(0.3, ge=0.0, le=5.0)
    button: str = Field("left")
    at_current: bool = Field(False)

    @field_validator("x1", "y1", "x2", "y2", mode="before")
    @classmethod
    def reject_bool_coords(cls, v: Any) -> Any:
        return _reject_bool_coord(v)

    @field_validator("button")
    @classmethod
    def validate_drag_button(cls, v: str) -> str:
        low = (v or "left").strip().lower()
        if low not in ALLOWED_BUTTONS:
            raise ValueError(f"Unsupported mouse button '{v}'. Must be one of {sorted(ALLOWED_BUTTONS)}.")
        return low


class BrowserNavigateRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)

    @field_validator("url")
    @classmethod
    def validate_nav_url(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise ValueError("URL must start with http:// or https://")
        return cleaned


class ScrollRequest(BaseModel):
    clicks: int = Field(..., ge=-50, le=50)
    x: Optional[int] = Field(None, ge=0)
    y: Optional[int] = Field(None, ge=0)


class PressRequest(BaseModel):
    key: str = Field(..., min_length=1, max_length=24)

    @field_validator("key")
    @classmethod
    def validate_key(cls, v: str) -> str:
        cleaned = (v or "").strip().lower()
        if not VALID_KEY_RE.match(cleaned):
            raise ValueError(f"Invalid key name: {v!r}")
        return cleaned


class HotkeyRequest(BaseModel):
    keys: List[str] = Field(..., min_length=1, max_length=5)

    @field_validator("keys")
    @classmethod
    def validate_keys(cls, values: List[str]) -> List[str]:
        cleaned: List[str] = []
        for k in values:
            c = (k or "").strip().lower()
            if not VALID_KEY_RE.match(c):
                raise ValueError(f"Invalid hotkey token: {k!r}")
            cleaned.append(c)
        return cleaned


class TypeRequest(BaseModel):
    text: str = Field(..., min_length=0, max_length=2000)
    interval: float = Field(0.01, ge=0.0, le=0.5)


class FocusWindowRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)


class BrowserLaunchRequest(BaseModel):
    url: Optional[str] = Field(None, max_length=2048)
    cdp_port: int = Field(9222, ge=1024, le=65535)

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise ValueError("Browser launch URL must start with http:// or https://")
        return cleaned


class AppLaunchRequest(BaseModel):
    app: str = Field(..., min_length=1, max_length=120)
    args: List[str] = Field(default_factory=list)
    url: Optional[str] = Field(None, max_length=2048)
    focus_if_running: bool = Field(True)
    dry_run: bool = Field(False)

    @field_validator("url")
    @classmethod
    def validate_app_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise ValueError("App launch URL must start with http:// or https://")
        return cleaned


class ClipboardSetRequest(BaseModel):
    text: str = Field(..., max_length=65536)


class ShellExecRequest(BaseModel):
    command: str = Field(..., min_length=1, max_length=2000)
    cwd: Optional[str] = Field(None, max_length=512)
    timeout_sec: float = Field(15.0, ge=0.5, le=60.0)


class TaskSubmitRequest(BaseModel):
    job_id: Optional[str] = Field(None, max_length=100)
    title: str = Field("Untitled Task", max_length=200)
    goal: str = Field("", max_length=2000)
    kind: str = Field("autonomous_gui", max_length=64)
    payload: Dict[str, Any] = Field(default_factory=dict)
    max_steps: int = Field(20, ge=1, le=100)
    pause_after_step: bool = Field(False)


class TaskPauseRequest(BaseModel):
    after_current_step: bool = Field(False)
    reason: str = Field("", max_length=400)


class TaskResumeRequest(BaseModel):
    instruction: Optional[str] = Field(None, max_length=1000)


class TaskTakeoverRequest(BaseModel):
    active: bool = Field(True)
    handoff_note: str = Field("", max_length=400)


class TaskApproveRequest(BaseModel):
    approval_id: str = Field(..., min_length=1, max_length=120)
    approved: bool = Field(...)


# ---------------------------------------------------------------------------
# Pluggable X11 Execution Backend
# ---------------------------------------------------------------------------

class ExecutorBackend:
    """
    Encapsulates OS-level X11 capture, mouse/keyboard actuation, window focus,
    and Chromium/Chrome CDP management. Easily replaceable with a mock in tests.
    """

    def __init__(
        self,
        display: Optional[str] = None,
        cdp_port: int = 9222,
        browser_profile_dir: Optional[str] = None,
    ):
        self.display = display or os.environ.get("DISPLAY") or ":1"
        self.default_cdp_port = int(os.environ.get("EXECUTOR_CDP_PORT", str(cdp_port)))
        self.browser_profile_dir = (
            browser_profile_dir
            or os.environ.get("EXECUTOR_BROWSER_PROFILE_DIR")
            or os.path.expanduser("~/.local/share/libra-executor-chrome")
        )
        self._pyautogui = None
        self._pyautogui_checked = False
        self._browser_proc: Optional[subprocess.Popen] = None

    def _x11_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env["DISPLAY"] = self.display
        return env

    def _get_pyautogui(self):
        if not self._pyautogui_checked:
            self._pyautogui_checked = True
            os.environ.setdefault("DISPLAY", self.display)
            try:
                import pyautogui
                pyautogui.FAILSAFE = False
                pyautogui.PAUSE = 0.02
                self._pyautogui = pyautogui
            except Exception:
                self._pyautogui = None
        return self._pyautogui

    @staticmethod
    def has_xdotool() -> bool:
        return shutil.which("xdotool") is not None

    @staticmethod
    def has_wmctrl() -> bool:
        return shutil.which("wmctrl") is not None

    @staticmethod
    def find_browser_binary() -> Optional[str]:
        explicit = os.environ.get("EXECUTOR_BROWSER_BIN")
        if explicit and shutil.which(explicit):
            return explicit
        for cand in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
            path = shutil.which(cand)
            if path:
                return path
        return None

    def get_screen_size(self) -> Tuple[int, int]:
        if MSS_AVAILABLE:
            try:
                with mss.mss() as sct:
                    mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                    return int(mon["width"]), int(mon["height"])
            except Exception:
                pass
        pg = self._get_pyautogui()
        if pg is not None:
            try:
                sz = pg.size()
                return int(sz.width), int(sz.height)
            except Exception:
                pass
        if self.has_xdotool():
            try:
                out = subprocess.check_output(
                    ["xdotool", "getdisplaygeometry"],
                    env=self._x11_env(),
                    text=True,
                    timeout=2.0,
                ).strip()
                parts = out.split()
                if len(parts) == 2:
                    return int(parts[0]), int(parts[1])
            except Exception:
                pass
        return 1280, 720

    def get_mouse_position(self) -> Tuple[int, int]:
        pg = self._get_pyautogui()
        if pg is not None:
            try:
                pos = pg.position()
                return int(pos.x), int(pos.y)
            except Exception:
                pass
        if self.has_xdotool():
            try:
                out = subprocess.check_output(
                    ["xdotool", "getmouselocation", "--shell"],
                    env=self._x11_env(),
                    text=True,
                    timeout=2.0,
                )
                coords = {}
                for line in out.splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        coords[k.strip()] = v.strip()
                if "X" in coords and "Y" in coords:
                    return int(float(coords["X"])), int(float(coords["Y"]))
            except Exception:
                pass
        return 0, 0

    def capture_image(self, bbox: Optional[Tuple[int, int, int, int]] = None) -> Any:
        """Captures full X11 display or (x, y, w, h) region as a PIL RGB Image."""
        if not PIL_AVAILABLE:
            raise RuntimeError("Pillow is not installed on the remote executor node.")
        if not MSS_AVAILABLE:
            raise RuntimeError("mss is not installed on the remote executor node.")

        os.environ["DISPLAY"] = self.display
        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            if bbox is not None:
                rx, ry, rw, rh = bbox
                region = {
                    "left": max(int(mon["left"]), int(mon["left"]) + int(rx)),
                    "top": max(int(mon["top"]), int(mon["top"]) + int(ry)),
                    "width": max(1, int(rw)),
                    "height": max(1, int(rh)),
                }
            else:
                region = mon
            raw = sct.grab(region)
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    def _sample_patch_8x8(self, x: int, y: int) -> List[int]:
        try:
            sw, sh = self.get_screen_size()
            left = max(0, min(x - 16, sw - 2))
            top = max(0, min(y - 16, sh - 2))
            w = min(32, max(2, sw - left))
            h = min(32, max(2, sh - top))
            img = self.capture_image(bbox=(left, top, w, h)).convert("L").resize((8, 8))
            get_data = getattr(img, "get_flattened_data", img.getdata)
            return [int(p) for p in get_data()]
        except Exception:
            return []

    def clamp_coordinates(self, x: int, y: int) -> Tuple[int, int]:
        sw, sh = self.get_screen_size()
        cx = max(0, min(int(x), max(0, sw - 1)))
        cy = max(0, min(int(y), max(0, sh - 1)))
        return cx, cy

    def move(self, x: int, y: int, duration: float = 0.0) -> Dict[str, Any]:
        cx, cy = self.clamp_coordinates(x, y)
        dur = max(0.0, min(3.0, float(duration or 0.0)))
        pg = self._get_pyautogui()
        if pg is not None:
            pg.moveTo(cx, cy, duration=dur)
            return {"status": "success", "action": "move", "x": cx, "y": cy, "duration": dur}
        if self.has_xdotool():
            if dur > 0.02:
                try:
                    sx, sy = self.get_mouse_position()
                except Exception:
                    sx, sy = cx, cy
                steps = max(4, min(36, int(round(dur / 0.025))))
                t0 = time.monotonic()
                for idx in range(1, steps + 1):
                    t = idx / float(steps)
                    s = t * t * (3.0 - 2.0 * t)  # smoothstep ease-in-out
                    ix = int(round(sx + (cx - sx) * s))
                    iy = int(round(sy + (cy - sy) * s))
                    subprocess.run(
                        ["xdotool", "mousemove", str(ix), str(iy)],
                        env=self._x11_env(),
                        check=False,
                        timeout=1.5,
                    )
                    target_elapsed = t * dur
                    rem = target_elapsed - (time.monotonic() - t0)
                    if rem > 0.002:
                        time.sleep(min(0.08, rem))
            subprocess.run(
                ["xdotool", "mousemove", "--sync", str(cx), str(cy)],
                env=self._x11_env(),
                check=True,
                timeout=3.0,
            )
            return {"status": "success", "action": "move", "x": cx, "y": cy, "duration": dur}
        raise RuntimeError("Neither pyautogui nor xdotool is available.")

    def hover(self, x: int, y: int, duration: float = 0.35, dwell_sec: float = 0.25) -> Dict[str, Any]:
        dur = max(0.0, min(3.0, float(duration or 0.0)))
        dwell = max(0.0, min(5.0, float(dwell_sec or 0.0)))
        move_res = self.move(x, y, duration=dur)
        if dwell > 0.0:
            time.sleep(dwell)
        return {
            "status": "ok",
            "action": "hover",
            "x": move_res.get("x", int(x)),
            "y": move_res.get("y", int(y)),
            "duration": dur,
            "dwell_sec": dwell,
        }

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        clicks: int = 1,
        verify_change: bool = True,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
    ) -> Dict[str, Any]:
        cx, cy = (None, None)
        if x is not None and y is not None:
            cx, cy = self.clamp_coordinates(x, y)

        if cx is not None and cy is not None and float(move_duration or 0.0) > 0.0:
            self.move(cx, cy, duration=float(move_duration))
            if float(hover_delay or 0.0) > 0.0:
                time.sleep(min(5.0, float(hover_delay)))

        pre_pixels: List[int] = []
        if verify_change and cx is not None and cy is not None:
            pre_pixels = self._sample_patch_8x8(cx, cy)

        pg = self._get_pyautogui()
        if pg is not None:
            if cx is not None and cy is not None:
                pg.click(x=cx, y=cy, button=button, clicks=clicks)
            else:
                pg.click(button=button, clicks=clicks)
        elif self.has_xdotool():
            btn_num = {"left": "1", "middle": "2", "right": "3"}.get(button, "1")
            if cx is not None and cy is not None:
                subprocess.run(
                    ["xdotool", "mousemove", "--sync", str(cx), str(cy)],
                    env=self._x11_env(),
                    check=True,
                    timeout=3.0,
                )
            subprocess.run(
                ["xdotool", "click", "--repeat", str(clicks), btn_num],
                env=self._x11_env(),
                check=True,
                timeout=3.0,
            )
        else:
            raise RuntimeError("Neither pyautogui nor xdotool is available.")

        verified_change = False
        if verify_change and pre_pixels and cx is not None and cy is not None:
            time.sleep(0.06)
            post_pixels = self._sample_patch_8x8(cx, cy)
            if len(post_pixels) == len(pre_pixels):
                diff_count = sum(1 for a, b in zip(pre_pixels, post_pixels) if abs(a - b) > 15)
                verified_change = diff_count >= 4

        return {
            "status": "success",
            "action": "click",
            "x": cx,
            "y": cy,
            "button": button,
            "clicks": clicks,
            "verified_change": verified_change,
            "voice_response": "Clicked.",
        }

    def double_click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        verify_change: bool = True,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
    ) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {
            "x": x,
            "y": y,
            "button": button,
            "clicks": 2,
            "verify_change": verify_change,
        }
        try:
            sig = inspect.signature(self.click)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_var_kw or "move_duration" in sig.parameters:
                kwargs["move_duration"] = move_duration
            if has_var_kw or "hover_delay" in sig.parameters:
                kwargs["hover_delay"] = hover_delay
        except Exception:
            pass
        return self.click(**kwargs)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration: float = 0.3,
        button: str = "left",
    ) -> Dict[str, Any]:
        sx, sy = self.clamp_coordinates(x1, y1)
        ex, ey = self.clamp_coordinates(x2, y2)
        dur = max(0.05, min(5.0, float(duration or 0.3)))
        pg = self._get_pyautogui()
        if pg is not None:
            pg.moveTo(sx, sy)
            pg.dragTo(ex, ey, duration=dur, button=button)
            return {"status": "success", "action": "drag", "x1": sx, "y1": sy, "x2": ex, "y2": ey, "button": button}
        if self.has_xdotool():
            btn_num = {"left": "1", "middle": "2", "right": "3"}.get(button, "1")
            subprocess.run(["xdotool", "mousemove", "--sync", str(sx), str(sy)], env=self._x11_env(), check=True, timeout=3.0)
            subprocess.run(["xdotool", "mousedown", btn_num], env=self._x11_env(), check=True, timeout=3.0)
            try:
                self.move(ex, ey, duration=dur)
            finally:
                subprocess.run(["xdotool", "mouseup", btn_num], env=self._x11_env(), check=False, timeout=3.0)
            return {"status": "success", "action": "drag", "x1": sx, "y1": sy, "x2": ex, "y2": ey, "button": button}
        raise RuntimeError("Neither pyautogui nor xdotool is available.")

    def scroll(self, clicks: int, x: Optional[int] = None, y: Optional[int] = None) -> Dict[str, Any]:
        cx, cy = (None, None)
        if x is not None and y is not None:
            cx, cy = self.clamp_coordinates(x, y)
        pg = self._get_pyautogui()
        if pg is not None:
            if cx is not None and cy is not None:
                pg.scroll(clicks, x=cx, y=cy)
            else:
                pg.scroll(clicks)
            return {"status": "success", "action": "scroll", "clicks": clicks, "x": cx, "y": cy}
        if self.has_xdotool():
            if cx is not None and cy is not None:
                subprocess.run(
                    ["xdotool", "mousemove", "--sync", str(cx), str(cy)],
                    env=self._x11_env(),
                    check=True,
                    timeout=3.0,
                )
            btn = "4" if clicks > 0 else "5"
            subprocess.run(
                ["xdotool", "click", "--repeat", str(abs(clicks)), btn],
                env=self._x11_env(),
                check=True,
                timeout=3.0,
            )
            return {"status": "success", "action": "scroll", "clicks": clicks, "x": cx, "y": cy}
        raise RuntimeError("Neither pyautogui nor xdotool is available.")

    def press_key(self, key: str) -> Dict[str, Any]:
        pg = self._get_pyautogui()
        if pg is not None:
            pg.press(key)
            return {"status": "success", "action": "press_key", "key": key, "voice_response": f"Pressed {key}."}
        if self.has_xdotool():
            xkey = XDOTOOL_KEY_MAP.get(key, key)
            subprocess.run(
                ["xdotool", "key", "--clearmodifiers", xkey],
                env=self._x11_env(),
                check=True,
                timeout=3.0,
            )
            return {"status": "success", "action": "press_key", "key": key, "voice_response": f"Pressed {key}."}
        raise RuntimeError("Neither pyautogui nor xdotool is available.")

    def hotkey(self, keys: List[str]) -> Dict[str, Any]:
        pg = self._get_pyautogui()
        if pg is not None:
            pg.hotkey(*keys)
            return {
                "status": "success",
                "action": "hotkey",
                "keys": keys,
                "voice_response": f"Executed {'+'.join(keys)}.",
            }
        if self.has_xdotool():
            chord = "+".join(XDOTOOL_KEY_MAP.get(k, k) for k in keys)
            subprocess.run(
                ["xdotool", "key", "--clearmodifiers", chord],
                env=self._x11_env(),
                check=True,
                timeout=3.0,
            )
            return {
                "status": "success",
                "action": "hotkey",
                "keys": keys,
                "voice_response": f"Executed {'+'.join(keys)}.",
            }
        raise RuntimeError("Neither pyautogui nor xdotool is available.")

    def type_text(self, text: str, interval: float = 0.01) -> Dict[str, Any]:
        clean = str(text or "")
        if not clean:
            return {"status": "success", "action": "type_text", "length": 0, "voice_response": "Typed text."}
        pg = self._get_pyautogui()
        if pg is not None:
            pg.write(clean, interval=interval)
            return {"status": "success", "action": "type_text", "length": len(clean), "voice_response": "Typed text."}
        if self.has_xdotool():
            delay_ms = max(1, int(interval * 1000))
            subprocess.run(
                ["xdotool", "type", "--clearmodifiers", "--delay", str(delay_ms), "--", clean],
                env=self._x11_env(),
                check=True,
                timeout=max(5.0, len(clean) * max(interval, 0.02) + 3.0),
            )
            return {"status": "success", "action": "type_text", "length": len(clean), "voice_response": "Typed text."}
        raise RuntimeError("Neither pyautogui nor xdotool is available.")

    def focus_window(self, title: str) -> bool:
        if self.has_wmctrl():
            try:
                res = subprocess.run(
                    ["wmctrl", "-a", title],
                    env=self._x11_env(),
                    capture_output=True,
                    timeout=3.0,
                )
                if res.returncode == 0:
                    time.sleep(0.1)
                    return True
            except Exception:
                pass
        if self.has_xdotool():
            try:
                out = subprocess.check_output(
                    ["xdotool", "search", "--name", title],
                    env=self._x11_env(),
                    text=True,
                    timeout=3.0,
                ).strip()
                win_ids = [w.strip() for w in out.splitlines() if w.strip()]
                if win_ids:
                    subprocess.run(
                        ["xdotool", "windowactivate", "--sync", win_ids[0]],
                        env=self._x11_env(),
                        check=False,
                        timeout=3.0,
                    )
                    time.sleep(0.1)
                    return True
            except Exception:
                pass
        return False

    def get_active_window_title(self) -> str:
        if self.has_xdotool():
            try:
                out = subprocess.check_output(
                    ["xdotool", "getactivewindow", "getwindowname"],
                    env=self._x11_env(),
                    text=True,
                    timeout=2.0,
                ).strip()
                return out
            except Exception:
                pass
        return ""

    def get_browser_status(self, cdp_port: Optional[int] = None) -> Dict[str, Any]:
        port = int(cdp_port or self.default_cdp_port)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                tabs = [t for t in data if isinstance(t, dict) and t.get("type") == "page"]
                return {"running": True, "cdp_port": port, "tabs_count": len(tabs)}
        except Exception:
            proc_alive = bool(self._browser_proc is not None and self._browser_proc.poll() is None)
            return {"running": proc_alive, "cdp_port": port, "tabs_count": 0}

    def navigate_browser(self, url: str, cdp_port: Optional[int] = None) -> Dict[str, Any]:
        """Navigates an open Chrome/Chromium browser to `url` (or launches Chrome to `url`)."""
        clean_url = str(url or "").strip()
        if not (clean_url.startswith("http://") or clean_url.startswith("https://")):
            raise ValueError("URL must start with http:// or https://")

        status = self.get_browser_status(cdp_port=cdp_port)
        if not status.get("running"):
            res = self.launch_browser(url=clean_url, cdp_port=cdp_port)
            res["action"] = "browser_navigate"
            res["url"] = clean_url
            return res

        self.focus_window("Chrome") or self.focus_window("Chromium")
        binary = self.find_browser_binary()
        if binary:
            try:
                subprocess.Popen(
                    [binary, f"--user-data-dir={self.browser_profile_dir}", clean_url],
                    env=self._x11_env(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                time.sleep(0.35)
                return {"status": "success", "action": "browser_navigate", "url": clean_url, "method": "open_tab"}
            except Exception:
                pass

        # Fallback: Ctrl+L -> paste/type URL -> Enter
        self.hotkey(["ctrl", "l"])
        time.sleep(0.08)
        self.set_clipboard(clean_url)
        self.hotkey(["ctrl", "v"])
        time.sleep(0.05)
        self.press_key("enter")
        return {"status": "success", "action": "browser_navigate", "url": clean_url, "method": "address_bar"}

    @staticmethod
    def _chrome_launch_flags() -> List[str]:
        """
        Builds Chrome/Chromium launch flags to avoid interactive GNOME Keyring prompts
        (configurable via EXECUTOR_CHROME_PASSWORD_STORE and EXECUTOR_CHROME_EXTRA_FLAGS).
        """
        flags: List[str] = []
        pw_store = os.environ.get("EXECUTOR_CHROME_PASSWORD_STORE", "basic").strip().lower()
        if pw_store not in ("", "none", "default", "system"):
            flags.append(f"--password-store={pw_store}")
        flags.extend(["--no-first-run", "--no-default-browser-check"])
        extra = os.environ.get("EXECUTOR_CHROME_EXTRA_FLAGS", "").strip()
        if extra:
            try:
                for tok in shlex.split(extra):
                    if tok and tok not in flags:
                        flags.append(tok)
            except Exception:
                pass
        return flags

    def launch_browser(self, url: Optional[str] = None, cdp_port: Optional[int] = None) -> Dict[str, Any]:
        port = int(cdp_port or self.default_cdp_port)
        status = self.get_browser_status(cdp_port=port)
        if status.get("running"):
            self.focus_window("Chrome") or self.focus_window("Chromium")
            nav_info = {}
            if url:
                try:
                    nav_info = self.navigate_browser(url, cdp_port=port)
                except Exception:
                    pass
            return {
                "status": "success",
                "already_running": True,
                "cdp_port": port,
                "tabs_count": status.get("tabs_count", 0),
                "navigated_url": url or "",
                "method": nav_info.get("method", "focus"),
            }

        binary = self.find_browser_binary()
        if not binary:
            raise RuntimeError("No Chrome or Chromium binary found on the remote Ubuntu host.")

        os.makedirs(self.browser_profile_dir, exist_ok=True)
        cmd = [
            binary,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.browser_profile_dir}",
            *self._chrome_launch_flags(),
            "--disable-dev-shm-usage",
            "--start-maximized",
        ]
        cdp_bind = os.environ.get("EXECUTOR_CDP_BIND_HOST", "").strip()
        if cdp_bind:
            cmd.append(f"--remote-debugging-address={cdp_bind}")
        if url:
            cmd.append(url)

        self._browser_proc = subprocess.Popen(
            cmd,
            env=self._x11_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        time.sleep(0.8)
        return {
            "status": "success",
            "already_running": False,
            "pid": self._browser_proc.pid,
            "binary": os.path.basename(binary),
            "cdp_port": port,
        }

    # ------------------------------------------------------------------
    # Protocol v2: General OS Windows, App Launcher, Clipboard & Shell
    # ------------------------------------------------------------------

    _SHELL_BLOCKLIST_PATTERNS = (
        r"\brm\s+-[^\s]*r[^\s]*f[^\s]*\s+/(?:\s|$)",
        r"\bmkfs\b",
        r"\bdd\s+if=",
        r"\b(?:shutdown|reboot|poweroff|halt)\b",
        r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
        r"\bchmod\s+-R\s+777\s+/(?:\s|$)",
        r">\s*/dev/sd[a-z]",
    )

    _FRIENDLY_APP_MAP: Dict[str, List[str]] = {
        "chrome": ["google-chrome-stable", "google-chrome", "chromium", "chromium-browser"],
        "browser": ["google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "firefox"],
        "firefox": ["firefox"],
        "discord": ["discord", "discord-canary"],
        "whatsapp": ["whatsapp-for-linux", "whatsapp-desktop"],
        "spotify": ["spotify"],
        "vscode": ["code"],
        "code": ["code"],
        "terminal": ["xfce4-terminal", "x-terminal-emulator", "gnome-terminal", "konsole", "xterm"],
        "files": ["thunar", "nautilus", "dolphin", "pcmanfm"],
        "file manager": ["thunar", "nautilus", "dolphin", "pcmanfm"],
        "file system": ["thunar", "nautilus", "dolphin", "pcmanfm"],
        "text editor": ["mousepad", "gedit", "xed", "kate", "nano"],
        "editor": ["mousepad", "gedit", "xed", "code"],
    }

    _WEB_APP_FALLBACK_URLS: Dict[str, str] = {
        "whatsapp": "https://web.whatsapp.com",
        "discord": "https://discord.com/app",
        "spotify": "https://open.spotify.com",
        "gmail": "https://mail.google.com",
        "youtube": "https://www.youtube.com",
    }

    def list_windows(self) -> List[Dict[str, Any]]:
        """Lists open X11 desktop windows with PID, wm_class, title, and active flag."""
        active_title = self.get_active_window_title()
        windows: List[Dict[str, Any]] = []
        if self.has_wmctrl():
            try:
                out = subprocess.check_output(
                    ["wmctrl", "-lpGx"],
                    env=self._x11_env(),
                    text=True,
                    timeout=3.0,
                )
                for line in out.splitlines():
                    parts = line.split(None, 8)
                    if len(parts) < 9:
                        continue
                    wid, desk, pid_s, _x, _y, _w, _h, wm_cls, title = parts
                    windows.append({
                        "id": wid,
                        "desktop": int(desk) if desk.lstrip("-").isdigit() else 0,
                        "pid": int(pid_s) if pid_s.isdigit() else 0,
                        "wm_class": wm_cls,
                        "title": title.strip(),
                        "active": bool(active_title and title.strip() == active_title),
                    })
                return windows
            except Exception:
                pass
        if active_title:
            windows.append({
                "id": "0x0",
                "desktop": 0,
                "pid": 0,
                "wm_class": "",
                "title": active_title,
                "active": True,
            })
        return windows

    def list_installed_apps(self) -> List[Dict[str, Any]]:
        """Discovers installed GUI applications from .desktop entries and PATH binaries."""
        apps: List[Dict[str, Any]] = []
        seen_ids: set = set()
        desktop_dirs = [
            "/usr/share/applications",
            os.path.expanduser("~/.local/share/applications"),
        ]
        for d in desktop_dirs:
            if not os.path.isdir(d):
                continue
            try:
                for fname in sorted(os.listdir(d)):
                    if not fname.endswith(".desktop"):
                        continue
                    fpath = os.path.join(d, fname)
                    name = ""
                    exec_cmd = ""
                    no_display = False
                    try:
                        with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                            for raw in f:
                                line = raw.strip()
                                if line.startswith("Name=") and not name:
                                    name = line.split("=", 1)[1].strip()
                                elif line.startswith("Exec=") and not exec_cmd:
                                    exec_cmd = re.sub(r"\s+%[fFuUdDnNickvm]", "", line.split("=", 1)[1]).strip()
                                elif line.lower() == "nodisplay=true":
                                    no_display = True
                    except Exception:
                        continue
                    if no_display or not name or not exec_cmd:
                        continue
                    app_id = fname[:-8].lower()
                    if app_id in seen_ids:
                        continue
                    seen_ids.add(app_id)
                    apps.append({"id": app_id, "name": name, "exec": exec_cmd, "source": "desktop"})
            except Exception:
                pass

        for friendly, bins in self._FRIENDLY_APP_MAP.items():
            if friendly in seen_ids:
                continue
            for b in bins:
                resolved = shutil.which(b)
                if resolved:
                    seen_ids.add(friendly)
                    apps.append({"id": friendly, "name": friendly.title(), "exec": resolved, "source": "path"})
                    break
        return apps[:250]

    def launch_app(
        self,
        app: str,
        *,
        args: Optional[List[str]] = None,
        url: Optional[str] = None,
        focus_if_running: bool = True,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Launches or focuses any installed Linux GUI application or web app cleanly (no shell=True)."""
        clean = str(app or "").strip()
        if not clean or any(ch in clean for ch in (";", "|", "&", "`", "$", "\n", "\r")):
            raise ValueError(f"Unsafe or empty application name: {app!r}")
        if not is_allowed_gui_app(clean):
            raise PermissionError(f"Application '{clean}' is not in the GUI launch allowlist.")
        low = clean.lower()
        tried: List[str] = []

        # 1. Focus existing window if already running
        if focus_if_running:
            for win in self.list_windows():
                w_title = str(win.get("title") or "")
                w_cls = str(win.get("wm_class") or "")
                if low in w_title.lower() or low in w_cls.lower():
                    cmd_desc = [w_title or clean]
                    if dry_run:
                        return {
                            "status": "success",
                            "dry_run": True,
                            "already_running": True,
                            "pid": win.get("pid", 0),
                            "app": clean,
                            "command": cmd_desc,
                            "window_title": w_title,
                            "navigated_url": url or "",
                            "method": "focus",
                        }
                    self.focus_window(w_title or clean)
                    nav_info: Dict[str, Any] = {}
                    if url and low in ("chrome", "chromium", "google-chrome", "browser"):
                        try:
                            nav_info = self.navigate_browser(url)
                        except Exception:
                            pass
                    return {
                        "status": "success",
                        "already_running": True,
                        "pid": win.get("pid", 0),
                        "app": clean,
                        "command": cmd_desc,
                        "window_title": w_title,
                        "navigated_url": url or "",
                        "method": nav_info.get("method", "focus"),
                    }

        # 2. Browser special-case (keeps CDP debug port)
        if low in ("chrome", "chromium", "google-chrome", "browser"):
            if dry_run:
                status = self.get_browser_status()
                binary = self.find_browser_binary()
                if not binary and low == "browser":
                    for cand in self._FRIENDLY_APP_MAP["browser"]:
                        if cand not in tried:
                            tried.append(cand)
                        found = shutil.which(cand)
                        if found:
                            binary = found
                            break
                elif not binary:
                    for cand in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
                        if cand not in tried:
                            tried.append(cand)
                if status.get("running") or binary:
                    extra_flags = self._chrome_launch_flags() if (binary and ("chrome" in os.path.basename(binary).lower() or "chromium" in os.path.basename(binary).lower())) else self._chrome_launch_flags()
                    cmd = [binary or clean] + extra_flags + ([str(url)] if url else [])
                    return {
                        "status": "success",
                        "dry_run": True,
                        "already_running": bool(status.get("running")),
                        "app": clean,
                        "command": cmd,
                        "window_title": "Chrome",
                    }
                raise AppNotFoundError(clean, tried)

            try:
                res = self.launch_browser(url=url)
            except RuntimeError as exc:
                for cand in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
                    if cand not in tried:
                        tried.append(cand)
                if low == "browser":
                    if "firefox" not in tried:
                        tried.append("firefox")
                    ff = shutil.which("firefox")
                    if ff:
                        cmd = [ff] + [str(a) for a in (args or [])] + ([str(url)] if url else [])
                        proc = subprocess.Popen(
                            cmd,
                            env=self._x11_env(),
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        time.sleep(0.4)
                        return {
                            "status": "success",
                            "already_running": False,
                            "pid": proc.pid,
                            "app": clean,
                            "command": cmd,
                            "window_title": self.get_active_window_title() or "Firefox",
                        }
                raise AppNotFoundError(clean, tried, str(exc)) from exc
            res.setdefault("app", clean)
            res.setdefault("window_title", "Chrome")
            res.setdefault("command", [res.get("binary") or clean] + self._chrome_launch_flags() + ([str(url)] if url else []))
            return res

        # 3. Resolve binary from friendly map, PATH, or web-app fallback
        candidates = list(self._FRIENDLY_APP_MAP.get(low, [clean] if clean == low else [clean, low]))
        resolved_bin: Optional[str] = None
        for cand in candidates:
            if cand not in tried:
                tried.append(cand)
            found = shutil.which(cand)
            if found:
                resolved_bin = found
                break

        if not resolved_bin:
            web_url = url or self._WEB_APP_FALLBACK_URLS.get(low)
            if web_url:
                if dry_run:
                    browser_bin = self.find_browser_binary()
                    status = self.get_browser_status()
                    if browser_bin or status.get("running"):
                        return {
                            "status": "success",
                            "dry_run": True,
                            "app": clean,
                            "command": [browser_bin or "chrome", web_url],
                            "fallback_web_app": web_url,
                            "window_title": clean.title(),
                        }
                    for cand in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
                        if cand not in tried:
                            tried.append(cand)
                    raise AppNotFoundError(clean, tried)
                try:
                    res = self.launch_browser(url=web_url)
                except RuntimeError as exc:
                    for cand in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
                        if cand not in tried:
                            tried.append(cand)
                    raise AppNotFoundError(clean, tried, str(exc)) from exc
                res["app"] = clean
                res["fallback_web_app"] = web_url
                res.setdefault("window_title", clean.title())
                res.setdefault("command", [res.get("binary") or "chrome", web_url])
                return res
            raise AppNotFoundError(clean, tried)

        base_flags: List[str] = []
        bin_base = os.path.basename(resolved_bin).lower()
        if "chrome" in bin_base or "chromium" in bin_base:
            base_flags = self._chrome_launch_flags()
        cmd = [resolved_bin] + base_flags + [str(a) for a in (args or [])]
        if url:
            cmd.append(str(url))
        if dry_run:
            return {
                "status": "success",
                "dry_run": True,
                "already_running": False,
                "app": clean,
                "command": cmd,
                "window_title": clean.title(),
            }
        proc = subprocess.Popen(
            cmd,
            env=self._x11_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        time.sleep(0.4)
        return {
            "status": "success",
            "already_running": False,
            "pid": proc.pid,
            "app": clean,
            "command": cmd,
            "window_title": self.get_active_window_title() or clean.title(),
        }

    def get_clipboard(self) -> str:
        """Reads X11 clipboard text via xclip/xsel with in-memory fallback."""
        if shutil.which("xclip"):
            try:
                return subprocess.check_output(
                    ["xclip", "-selection", "clipboard", "-o"],
                    env=self._x11_env(),
                    text=True,
                    timeout=2.0,
                )
            except Exception:
                pass
        if shutil.which("xsel"):
            try:
                return subprocess.check_output(
                    ["xsel", "--clipboard", "--output"],
                    env=self._x11_env(),
                    text=True,
                    timeout=2.0,
                )
            except Exception:
                pass
        return str(getattr(self, "_clipboard_fallback", ""))

    def set_clipboard(self, text: str) -> int:
        """Writes Unicode text to X11 clipboard via xclip/xsel with in-memory fallback."""
        val = str(text or "")
        self._clipboard_fallback = val
        if shutil.which("xclip"):
            try:
                subprocess.run(
                    ["xclip", "-selection", "clipboard", "-i"],
                    input=val,
                    env=self._x11_env(),
                    text=True,
                    check=True,
                    timeout=2.0,
                )
                return len(val)
            except Exception:
                pass
        if shutil.which("xsel"):
            try:
                subprocess.run(
                    ["xsel", "--clipboard", "--input"],
                    input=val,
                    env=self._x11_env(),
                    text=True,
                    check=True,
                    timeout=2.0,
                )
                return len(val)
            except Exception:
                pass
        return len(val)

    def release_all_inputs(self) -> Dict[str, Any]:
        """Releases any held modifier keys or mouse buttons cleanly on pause/takeover/stop."""
        if self.has_xdotool():
            for key_sym in ("Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R", "Super_L"):
                try:
                    subprocess.run(["xdotool", "keyup", key_sym], env=self._x11_env(), timeout=1.0, check=False)
                except Exception:
                    pass
            for btn in ("1", "2", "3"):
                try:
                    subprocess.run(["xdotool", "mouseup", btn], env=self._x11_env(), timeout=1.0, check=False)
                except Exception:
                    pass
        else:
            pg = self._get_pyautogui()
            if pg is not None:
                for k in ("ctrl", "shift", "alt"):
                    try:
                        pg.keyUp(k)
                    except Exception:
                        pass
        return {"status": "success"}

    def exec_shell(self, command: str, *, cwd: Optional[str] = None, timeout_sec: float = 15.0) -> Dict[str, Any]:
        """Executes a bounded shell command when EXECUTOR_ALLOW_SHELL=1, enforcing blocklist & audit log."""
        cmd_str = str(command or "").strip()
        for pat in self._SHELL_BLOCKLIST_PATTERNS:
            if re.search(pat, cmd_str, flags=re.IGNORECASE):
                raise PermissionError(f"Blocked destructive shell command matching safety policy.")

        max_bytes = 65536
        t0 = time.monotonic()
        proc = subprocess.run(
            ["/bin/bash", "-lc", cmd_str],
            cwd=cwd or None,
            env=self._x11_env(),
            capture_output=True,
            text=True,
            timeout=float(timeout_sec),
        )
        stdout = (proc.stdout or "")[:max_bytes]
        stderr = (proc.stderr or "")[:max_bytes]
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)

        try:
            log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
            os.makedirs(log_dir, exist_ok=True)
            with open(os.path.join(log_dir, "executor_shell_audit.jsonl"), "a", encoding="utf-8") as af:
                af.write(json.dumps({
                    "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "command": cmd_str[:500],
                    "cwd": cwd or "",
                    "returncode": proc.returncode,
                    "elapsed_ms": elapsed_ms,
                }) + "\n")
        except Exception:
            pass

        return {
            "status": "success" if proc.returncode == 0 else "error",
            "returncode": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "elapsed_ms": elapsed_ms,
        }

    def get_capabilities(self) -> Dict[str, Any]:
        """Returns structured node capabilities (Protocol v2) for Desktop GUI and RemoteTaskClient."""
        w, h = self.get_screen_size()
        browser = self.get_browser_status()
        shell_enabled = os.environ.get("EXECUTOR_ALLOW_SHELL", "0").strip() == "1"
        targets = ["gui_automation", "browser_cdp", "app_control", "clipboard", "task_lifecycle"]
        if shell_enabled:
            targets.append("shell_exec")
        return {
            "node_version": "2.0.0",
            "protocol_version": 2,
            "display": self.display,
            "screen_size": [w, h],
            "gui_control": True,
            "screenshot": bool(PIL_AVAILABLE and MSS_AVAILABLE),
            "browser_cdp": {
                "available": bool(self.find_browser_binary() or browser.get("running")),
                "running": bool(browser.get("running", False)),
                "cdp_port": int(browser.get("cdp_port", self.default_cdp_port)),
                "tabs_count": int(browser.get("tabs_count", 0)),
            },
            "input_backends": {
                "xdotool": self.has_xdotool(),
                "wmctrl": self.has_wmctrl(),
                "xclip": shutil.which("xclip") is not None,
                "xsel": shutil.which("xsel") is not None,
                "mss": MSS_AVAILABLE,
                "pillow": PIL_AVAILABLE,
            },
            "ollama_installed": shutil.which("ollama") is not None,
            "shell_exec_enabled": shell_enabled,
            "pause_gate_supported": True,
            "task_offload_ready": True,
            "smooth_move": True,
            "hover": True,
            "double_click": True,
            "smooth_click": True,
            "drag": True,
            "browser_navigate": True,
            "strict_pointer_coords": True,
            "cursor_readback": True,
            "cursor_endpoint": True,
            "screenshot_cursor_overlay": True,
            "chrome_basic_password_store": True,
            "supported_targets": targets,
        }

    @staticmethod
    def _read_proc_meminfo_gb() -> Tuple[Optional[float], Optional[float], Optional[float]]:
        """Linux `/proc/meminfo` fallback when `psutil` is not installed on the node."""
        if not os.path.isfile("/proc/meminfo"):
            return None, None, None
        mem_kb: Dict[str, int] = {}
        try:
            with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    parts = line.split(":", 1)
                    if len(parts) != 2:
                        continue
                    key = parts[0].strip()
                    val_tokens = parts[1].strip().split()
                    if val_tokens and val_tokens[0].isdigit():
                        mem_kb[key] = int(val_tokens[0])
            total_kb = mem_kb.get("MemTotal")
            if not total_kb or total_kb <= 0:
                return None, None, None
            avail_kb = mem_kb.get("MemAvailable")
            if avail_kb is None:
                avail_kb = mem_kb.get("MemFree", 0) + mem_kb.get("Buffers", 0) + mem_kb.get("Cached", 0)
            used_kb = max(0, total_kb - avail_kb)
            gb_div = 1024.0 * 1024.0
            total_gb = round(total_kb / gb_div, 2)
            used_gb = round(used_kb / gb_div, 2)
            pct = round((used_kb / float(total_kb)) * 100.0, 1)
            return total_gb, used_gb, pct
        except Exception:
            return None, None, None

    def get_system_info(self) -> Dict[str, Any]:
        """Returns host OS, CPU, RAM, disk, load average, and server uptime metadata."""
        cpu_percent: Optional[float] = None
        ram_total_gb: Optional[float] = None
        ram_used_gb: Optional[float] = None
        ram_percent: Optional[float] = None

        if PSUTIL_AVAILABLE and psutil is not None:
            try:
                cpu_percent = round(float(psutil.cpu_percent(interval=None)), 1)
            except Exception:
                cpu_percent = None
            try:
                vm = psutil.virtual_memory()
                ram_total_gb = round(vm.total / (1024.0 ** 3), 2)
                ram_used_gb = round(vm.used / (1024.0 ** 3), 2)
                ram_percent = round(float(vm.percent), 1)
            except Exception:
                ram_total_gb, ram_used_gb, ram_percent = self._read_proc_meminfo_gb()
        else:
            ram_total_gb, ram_used_gb, ram_percent = self._read_proc_meminfo_gb()

        disk_total_gb: Optional[float] = None
        disk_free_gb: Optional[float] = None
        try:
            disk_root = (os.path.splitdrive(os.getcwd())[0] + "\\") if os.name == "nt" else "/"
            if os.name == "nt" and disk_root == "\\":
                disk_root = "C:\\"
            total_d, _used_d, free_d = shutil.disk_usage(disk_root)
            disk_total_gb = round(total_d / (1024.0 ** 3), 2)
            disk_free_gb = round(free_d / (1024.0 ** 3), 2)
        except Exception:
            pass

        load_avg: Optional[List[float]] = None
        if hasattr(os, "getloadavg"):
            try:
                load_avg = [round(float(x), 2) for x in os.getloadavg()]
            except Exception:
                load_avg = None

        return {
            "hostname": socket.gethostname(),
            "os": platform.system(),
            "os_release": platform.release(),
            "platform": platform.platform(),
            "arch": platform.machine(),
            "python_version": platform.python_version(),
            "cpu_count": int(os.cpu_count() or 1),
            "cpu_percent": cpu_percent,
            "ram_total_gb": ram_total_gb,
            "ram_used_gb": ram_used_gb,
            "ram_percent": ram_percent,
            "disk_total_gb": disk_total_gb,
            "disk_free_gb": disk_free_gb,
            "load_avg": load_avg,
            "uptime_sec": round(max(0.0, time.monotonic() - _SERVER_START_TIME), 2),
            "psutil_available": bool(PSUTIL_AVAILABLE and psutil is not None),
        }


# ---------------------------------------------------------------------------
# FastAPI Application Factory
# ---------------------------------------------------------------------------

def create_app(
    token: Optional[str] = None,
    backend: Optional[ExecutorBackend] = None,
    display: Optional[str] = None,
) -> FastAPI:
    """Creates a configured FastAPI remote executor server application."""
    expected_token = token if token is not None else os.environ.get("EXECUTOR_TOKEN", "")
    exec_backend = backend or ExecutorBackend(display=display)

    app = FastAPI(
        title="Project Libra Remote Executor Node",
        version="2.0.0",
        docs_url=None,
        redoc_url=None,
    )

    # Thread-safe Task Registry for Protocol v2 lifecycle & cooperative pause gating
    task_lock = threading.RLock()
    tasks_store: Dict[str, Dict[str, Any]] = {}
    task_order: List[str] = []
    emergency_stop_state: Dict[str, bool] = {"active": False}
    PAUSED_GATE_STATES = frozenset({"paused", "user_takeover", "waiting_approval", "cancelled"})

    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def _record_task_event(job: Dict[str, Any], event_type: str, detail: Dict[str, Any]) -> None:
        ev = {"type": event_type, "timestamp": _utc_now(), **detail}
        job.setdefault("events", []).append(ev)
        if len(job["events"]) > 200:
            job["events"] = job["events"][-200:]
        job["updated_at"] = ev["timestamp"]

    def require_auth(
        authorization: Optional[str] = Header(None),
        x_executor_token: Optional[str] = Header(None, alias="X-Executor-Token"),
    ) -> None:
        if not is_valid_server_token(expected_token):
            raise HTTPException(
                status_code=503,
                detail="Remote executor token is not configured. Set EXECUTOR_TOKEN (>= 16 chars).",
            )
        provided = ""
        if authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        elif x_executor_token:
            provided = x_executor_token.strip()

        if not provided or not hmac.compare_digest(provided, expected_token.strip()):
            raise HTTPException(status_code=401, detail="Unauthorized: invalid or missing executor token.")

    def check_job_gate(
        x_libra_job_id: Optional[str] = Header(None, alias="X-Libra-Job-Id"),
    ) -> Optional[str]:
        """Cooperative pause & global emergency-stop gate: blocks mutating input when locked."""
        jid = (x_libra_job_id or "").strip()
        with task_lock:
            if jid:
                job = tasks_store.get(jid)
                if job is not None and job.get("status") in PAUSED_GATE_STATES:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "detail": "job_paused_or_takeover",
                            "job_id": jid,
                            "status": job.get("status"),
                        },
                    )
            if emergency_stop_state["active"]:
                raise HTTPException(
                    status_code=423,
                    detail={
                        "detail": "emergency_stop_active",
                        "message": "Global emergency stop is active. Reset via POST /tasks/emergency_stop/reset.",
                    },
                )
        return jid or None

    def _registered_routes() -> List[str]:
        return sorted(
            {
                r.path
                for r in app.routes
                if hasattr(r, "methods") and not str(getattr(r, "path", "")).startswith("/openapi")
            }
        )

    @app.get("/health", dependencies=[Depends(require_auth)])
    def health() -> Dict[str, Any]:
        w, h = exec_backend.get_screen_size()
        browser = exec_backend.get_browser_status()
        return {
            "status": "ok",
            "protocol_version": EXECUTOR_PROTOCOL_VERSION,
            "protocol": EXECUTOR_PROTOCOL_VERSION,
            "build": EXECUTOR_BUILD_ID,
            "routes": _registered_routes(),
            "launch_dry_run": True,
            "display": exec_backend.display,
            "screen_size": [w, h],
            "mss_available": MSS_AVAILABLE,
            "pillow_available": PIL_AVAILABLE,
            "xdotool_available": exec_backend.has_xdotool(),
            "wmctrl_available": exec_backend.has_wmctrl(),
            "browser_running": bool(browser.get("running")),
            "cdp_port": browser.get("cdp_port", exec_backend.default_cdp_port),
        }

    @app.get("/version", dependencies=[Depends(require_auth)])
    def version() -> Dict[str, Any]:
        return {
            "protocol": EXECUTOR_PROTOCOL_VERSION,
            "build": EXECUTOR_BUILD_ID,
            "routes": _registered_routes(),
            "launch_dry_run": True,
            "capabilities": [
                "strict_pointer_coords",
                "cursor_readback",
                "cursor_endpoint",
                "screenshot_cursor_overlay",
                "chrome_basic_password_store",
            ],
        }

    @app.get("/screen_size", dependencies=[Depends(require_auth)])
    def screen_size() -> Dict[str, Any]:
        w, h = exec_backend.get_screen_size()
        return {"width": w, "height": h, "display": exec_backend.display}

    @app.get("/mouse_position", dependencies=[Depends(require_auth)])
    def mouse_position() -> Dict[str, Any]:
        x, y = exec_backend.get_mouse_position()
        return {"x": x, "y": y}

    @app.get("/cursor", dependencies=[Depends(require_auth)])
    def cursor_position() -> Dict[str, Any]:
        cx, cy = exec_backend.get_mouse_position()
        return {"x": cx, "y": cy, "cursor_x": cx, "cursor_y": cy}

    @app.get("/active_window", dependencies=[Depends(require_auth)])
    def active_window() -> Dict[str, Any]:
        return {"title": exec_backend.get_active_window_title()}

    @app.get("/screenshot", dependencies=[Depends(require_auth)])
    def screenshot(
        fmt: str = Query("png", pattern="^(png|jpeg|jpg)$"),
        quality: int = Query(80, ge=20, le=95),
        max_width: int = Query(0, ge=0, le=4096),
        x: Optional[int] = Query(None, ge=0),
        y: Optional[int] = Query(None, ge=0),
        w: Optional[int] = Query(None, ge=1),
        h: Optional[int] = Query(None, ge=1),
        cursor: bool = Query(False),
        include_cursor: Optional[bool] = Query(None),
    ) -> Response:
        try:
            bbox = (x, y, w, h) if None not in (x, y, w, h) else None
            img = exec_backend.capture_image(bbox=bbox)
            orig_w, orig_h = img.size
            if bbox is not None:
                screen_w, screen_h = exec_backend.get_screen_size()
            else:
                screen_w, screen_h = orig_w, orig_h

            draw_cursor = bool(cursor or include_cursor)
            if draw_cursor and PIL_AVAILABLE and ImageDraw is not None:
                try:
                    px, py = exec_backend.get_mouse_position()
                    cx = int(px) - int(bbox[0]) if bbox is not None else int(px)
                    cy = int(py) - int(bbox[1]) if bbox is not None else int(py)
                    if 0 <= cx < orig_w and 0 <= cy < orig_h:
                        if getattr(img, "mode", "RGB") not in ("RGB", "RGBA"):
                            img = img.convert("RGB")
                        draw = ImageDraw.Draw(img)
                        r_outer = 5
                        r_inner = 4
                        draw.line(
                            [(max(0, cx - r_outer), cy), (min(orig_w - 1, cx + r_outer), cy)],
                            fill=(16, 16, 16),
                            width=1,
                        )
                        draw.line(
                            [(cx, max(0, cy - r_outer)), (cx, min(orig_h - 1, cy + r_outer))],
                            fill=(16, 16, 16),
                            width=1,
                        )
                        draw.line(
                            [(max(0, cx - r_inner), cy), (min(orig_w - 1, cx + r_inner), cy)],
                            fill=(255, 200, 0),
                            width=1,
                        )
                        draw.line(
                            [(cx, max(0, cy - r_inner)), (cx, min(orig_h - 1, cy + r_inner))],
                            fill=(255, 200, 0),
                            width=1,
                        )
                        draw.point((cx, cy), fill=(255, 255, 255))
                except Exception:
                    pass

            if max_width > 0 and orig_w > max_width:
                scale = max_width / float(orig_w)
                new_h = max(1, int(orig_h * scale))
                resample_cls = getattr(Image, "Resampling", None)
                resample = resample_cls.LANCZOS if resample_cls else Image.LANCZOS
                img = img.resize((max_width, new_h), resample)

            buf = io.BytesIO()
            if fmt in ("jpeg", "jpg"):
                img.convert("RGB").save(buf, format="JPEG", quality=quality)
                media_type = "image/jpeg"
            else:
                img.save(buf, format="PNG")
                media_type = "image/png"

            return Response(
                content=buf.getvalue(),
                media_type=media_type,
                headers={
                    "X-Screen-Width": str(screen_w),
                    "X-Screen-Height": str(screen_h),
                },
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Screenshot failed: {e}")

    def _missing_coords_response(action: str, detail: str) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={
                "error": "missing_coordinates",
                "action": action,
                "detail": detail,
            },
        )

    def _attach_cursor_readback(res: Any) -> Dict[str, Any]:
        out = dict(res) if isinstance(res, dict) else {"status": "success", "result": res}
        cx, cy = exec_backend.get_mouse_position()
        out["cursor_x"] = int(cx)
        out["cursor_y"] = int(cy)
        out["cursor"] = {"x": int(cx), "y": int(cy)}
        return out

    @app.post("/move", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def move(req: MoveRequest):
        if req.x is None or req.y is None:
            if req.at_current:
                tx, ty = exec_backend.get_mouse_position()
            else:
                return _missing_coords_response("move", "x and y coordinates are required unless at_current=true.")
        else:
            tx, ty = req.x, req.y
        try:
            res = exec_backend.move(tx, ty, duration=req.duration)
            if isinstance(res, dict):
                if res.get("x") is None:
                    res["x"] = tx
                if res.get("y") is None:
                    res["y"] = ty
            return _attach_cursor_readback(res)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/hover", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def hover(req: HoverRequest):
        if req.x is None or req.y is None:
            if req.at_current:
                tx, ty = exec_backend.get_mouse_position()
            else:
                return _missing_coords_response("hover", "x and y coordinates are required unless at_current=true.")
        else:
            tx, ty = req.x, req.y
        try:
            res = exec_backend.hover(tx, ty, duration=req.duration, dwell_sec=req.dwell_sec)
            if isinstance(res, dict):
                if res.get("x") is None:
                    res["x"] = tx
                if res.get("y") is None:
                    res["y"] = ty
            return _attach_cursor_readback(res)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    def _call_backend_click(
        *,
        x: Optional[int],
        y: Optional[int],
        button: str,
        clicks: int,
        verify_change: bool,
        move_duration: float,
        hover_delay: float,
    ) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {
            "x": x,
            "y": y,
            "button": button,
            "clicks": clicks,
            "verify_change": verify_change,
        }
        try:
            sig = inspect.signature(exec_backend.click)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_var_kw or "move_duration" in sig.parameters:
                kwargs["move_duration"] = move_duration
            if has_var_kw or "hover_delay" in sig.parameters:
                kwargs["hover_delay"] = hover_delay
        except Exception:
            pass
        return exec_backend.click(**kwargs)

    @app.post("/click", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def click(req: ClickRequest):
        if req.x is None or req.y is None:
            if req.at_current:
                tx, ty = exec_backend.get_mouse_position()
            else:
                return _missing_coords_response("click", "x and y coordinates are required unless at_current=true.")
        else:
            tx, ty = req.x, req.y
        try:
            res = _call_backend_click(
                x=tx,
                y=ty,
                button=req.button,
                clicks=req.clicks,
                verify_change=req.verify_change,
                move_duration=req.move_duration,
                hover_delay=req.hover_delay,
            )
            if isinstance(res, dict):
                if res.get("x") is None:
                    res["x"] = tx
                if res.get("y") is None:
                    res["y"] = ty
            return _attach_cursor_readback(res)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/double_click", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def double_click(req: DoubleClickRequest):
        if req.x is None or req.y is None:
            if req.at_current:
                tx, ty = exec_backend.get_mouse_position()
            else:
                return _missing_coords_response(
                    "double_click",
                    "x and y coordinates are required unless at_current=true.",
                )
        else:
            tx, ty = req.x, req.y
        try:
            if hasattr(exec_backend, "double_click"):
                sig = inspect.signature(exec_backend.double_click)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                dc_kwargs: Dict[str, Any] = {
                    "x": tx,
                    "y": ty,
                    "button": req.button,
                    "verify_change": req.verify_change,
                }
                if has_var_kw or "move_duration" in sig.parameters:
                    dc_kwargs["move_duration"] = req.move_duration
                if has_var_kw or "hover_delay" in sig.parameters:
                    dc_kwargs["hover_delay"] = req.hover_delay
                res = exec_backend.double_click(**dc_kwargs)
            else:
                res = _call_backend_click(
                    x=tx,
                    y=ty,
                    button=req.button,
                    clicks=2,
                    verify_change=req.verify_change,
                    move_duration=req.move_duration,
                    hover_delay=req.hover_delay,
                )
            if isinstance(res, dict):
                if res.get("x") is None:
                    res["x"] = tx
                if res.get("y") is None:
                    res["y"] = ty
            return _attach_cursor_readback(res)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/drag", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def drag(req: DragRequest):
        if None in (req.x1, req.y1, req.x2, req.y2):
            if req.at_current and req.x1 is None and req.y1 is None and req.x2 is not None and req.y2 is not None:
                sx, sy = exec_backend.get_mouse_position()
                ex, ey = req.x2, req.y2
            else:
                return _missing_coords_response("drag", "x1, y1, x2, and y2 coordinates are required.")
        else:
            sx, sy, ex, ey = req.x1, req.y1, req.x2, req.y2
        try:
            res = exec_backend.drag(sx, sy, ex, ey, duration=req.duration, button=req.button)
            return _attach_cursor_readback(res)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/scroll", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def scroll(req: ScrollRequest) -> Dict[str, Any]:
        try:
            return exec_backend.scroll(req.clicks, x=req.x, y=req.y)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/press", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def press(req: PressRequest) -> Dict[str, Any]:
        try:
            return exec_backend.press_key(req.key)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/hotkey", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def hotkey(req: HotkeyRequest) -> Dict[str, Any]:
        try:
            return exec_backend.hotkey(req.keys)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/type", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def type_text(req: TypeRequest) -> Dict[str, Any]:
        try:
            return exec_backend.type_text(req.text, interval=req.interval)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/focus_window", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def focus_window(req: FocusWindowRequest) -> Dict[str, Any]:
        try:
            focused = exec_backend.focus_window(req.title)
            return {"status": "success" if focused else "not_found", "focused": focused, "title": req.title}
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/browser/launch", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def launch_browser(req: BrowserLaunchRequest) -> Dict[str, Any]:
        try:
            return exec_backend.launch_browser(url=req.url, cdp_port=req.cdp_port)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/browser/navigate", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def navigate_browser(req: BrowserNavigateRequest) -> Dict[str, Any]:
        try:
            return exec_backend.navigate_browser(url=req.url)
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/browser/status", dependencies=[Depends(require_auth)])
    def browser_status(cdp_port: Optional[int] = Query(None, ge=1024, le=65535)) -> Dict[str, Any]:
        return exec_backend.get_browser_status(cdp_port=cdp_port)

    @app.get("/capabilities", dependencies=[Depends(require_auth)])
    def capabilities() -> Dict[str, Any]:
        return exec_backend.get_capabilities()

    @app.get("/system", dependencies=[Depends(require_auth)])
    def system_info() -> Dict[str, Any]:
        return exec_backend.get_system_info()

    # ------------------------------------------------------------------
    # Protocol v2: General OS, App, Clipboard, Input Release & Shell
    # ------------------------------------------------------------------

    @app.get("/windows", dependencies=[Depends(require_auth)])
    def list_windows() -> Dict[str, Any]:
        return {"windows": exec_backend.list_windows()}

    @app.get("/apps/installed", dependencies=[Depends(require_auth)])
    def list_installed_apps() -> Dict[str, Any]:
        return {"apps": exec_backend.list_installed_apps()}

    @app.post("/apps/launch", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def launch_app(req: AppLaunchRequest):
        clean_app = str(req.app or "").strip()
        if not clean_app or any(ch in clean_app for ch in (";", "|", "&", "`", "$", "\n", "\r")):
            raise HTTPException(status_code=400, detail=f"Unsafe or empty application name: {req.app!r}")
        if not is_allowed_gui_app(clean_app):
            raise HTTPException(
                status_code=403,
                detail=f"Forbidden: application '{clean_app}' is outside the GUI allowlist.",
            )
        try:
            kwargs: Dict[str, Any] = {
                "args": req.args,
                "url": req.url,
                "focus_if_running": req.focus_if_running,
            }
            try:
                sig = inspect.signature(exec_backend.launch_app)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_var_kw or "dry_run" in sig.parameters:
                    kwargs["dry_run"] = req.dry_run
            except Exception:
                pass
            return exec_backend.launch_app(clean_app, **kwargs)
        except PermissionError as pe:
            raise HTTPException(status_code=403, detail=str(pe))
        except AppNotFoundError as exc:
            return JSONResponse(
                status_code=404,
                content={
                    "error": "app_not_found",
                    "app": exc.app,
                    "tried": exc.tried,
                    "detail": f"Application '{exc.app}' not found (tried: {', '.join(exc.tried) or exc.app})",
                },
            )
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/clipboard", dependencies=[Depends(require_auth)])
    def get_clipboard() -> Dict[str, Any]:
        return {"text": exec_backend.get_clipboard()}

    @app.post("/clipboard", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def set_clipboard(req: ClipboardSetRequest) -> Dict[str, Any]:
        length = exec_backend.set_clipboard(req.text)
        return {"status": "success", "length": length}

    @app.post("/input/release_all", dependencies=[Depends(require_auth)])
    def release_all_inputs() -> Dict[str, Any]:
        return exec_backend.release_all_inputs()

    @app.post("/shell/exec", dependencies=[Depends(require_auth), Depends(check_job_gate)])
    def exec_shell(req: ShellExecRequest) -> Dict[str, Any]:
        if os.environ.get("EXECUTOR_ALLOW_SHELL", "0").strip() != "1":
            raise HTTPException(
                status_code=403,
                detail="Shell execution is disabled on this Ubuntu node (set EXECUTOR_ALLOW_SHELL=1 to opt in).",
            )
        try:
            return exec_backend.exec_shell(req.command, cwd=req.cwd, timeout_sec=req.timeout_sec)
        except PermissionError as pe:
            raise HTTPException(status_code=403, detail=str(pe))
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    # ------------------------------------------------------------------
    # Protocol v2: Task Lifecycle, Pause/Resume/Takeover/Approve & SSE
    # ------------------------------------------------------------------

    @app.post("/tasks/submit", dependencies=[Depends(require_auth)])
    def submit_task(req: TaskSubmitRequest) -> Dict[str, Any]:
        now = _utc_now()
        jid = (req.job_id or "").strip() or f"job_{uuid.uuid4().hex[:10]}"
        job: Dict[str, Any] = {
            "id": jid,
            "job_id": jid,
            "title": req.title,
            "goal": req.goal or req.title,
            "kind": req.kind,
            "payload": dict(req.payload or {}),
            "status": "running",
            "steps": [],
            "current_step": 0,
            "max_steps": int(req.max_steps),
            "pause_after_step": bool(req.pause_after_step),
            "pending_approval": None,
            "steering_instructions": [],
            "summary": f"Accepted task: {req.title}",
            "result_artifacts": [],
            "error": "",
            "created_at": now,
            "updated_at": now,
            "events": [],
        }
        _record_task_event(job, "submitted", {"status": "running", "title": req.title})
        with task_lock:
            tasks_store[jid] = job
            if jid not in task_order:
                task_order.append(jid)
            while len(task_order) > 100:
                old = task_order.pop(0)
                tasks_store.pop(old, None)
        return dict(job)

    @app.get("/tasks", dependencies=[Depends(require_auth)])
    def list_tasks() -> Dict[str, Any]:
        with task_lock:
            items = [dict(tasks_store[jid]) for jid in reversed(task_order) if jid in tasks_store]
        return {"tasks": items}

    @app.post("/tasks/emergency_stop", dependencies=[Depends(require_auth)])
    def emergency_stop_tasks() -> Dict[str, Any]:
        cancelled: List[str] = []
        with task_lock:
            emergency_stop_state["active"] = True
            for jid, job in tasks_store.items():
                if job.get("status") not in ("completed", "failed", "cancelled"):
                    job["status"] = "cancelled"
                    job["pending_approval"] = None
                    job["summary"] = "Cancelled by emergency stop."
                    _record_task_event(job, "emergency_stop", {"status": "cancelled"})
                    cancelled.append(jid)
        exec_backend.release_all_inputs()
        return {"status": "stopped", "emergency_stop_active": True, "cancelled_ids": cancelled}

    @app.post("/tasks/emergency_stop/reset", dependencies=[Depends(require_auth)])
    def reset_emergency_stop() -> Dict[str, Any]:
        with task_lock:
            emergency_stop_state["active"] = False
        return {"status": "ready", "emergency_stop_active": False}

    @app.get("/tasks/{job_id}", dependencies=[Depends(require_auth)])
    def get_task(job_id: str) -> Dict[str, Any]:
        with task_lock:
            job = tasks_store.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Task not found.")
            return dict(job)

    @app.get("/tasks/{job_id}/events", dependencies=[Depends(require_auth)])
    def stream_task_events(job_id: str):
        with task_lock:
            job = tasks_store.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Task not found.")
            snapshot_events = list(job.get("events") or [])
            snapshot_status = str(job.get("status") or "running")

        def _event_iter():
            for ev in snapshot_events:
                yield f"data: {json.dumps(ev)}\n\n"
            yield f"data: {json.dumps({'type': 'snapshot', 'job_id': job_id, 'status': snapshot_status})}\n\n"

        return StreamingResponse(_event_iter(), media_type="text/event-stream")

    @app.post("/tasks/{job_id}/pause", dependencies=[Depends(require_auth)])
    def pause_task(job_id: str, req: TaskPauseRequest = TaskPauseRequest()) -> Dict[str, Any]:
        should_release = False
        with task_lock:
            job = tasks_store.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Task not found.")
            if job["status"] in ("completed", "failed", "cancelled"):
                return dict(job)
            job["pause_after_step"] = bool(req.after_current_step)
            if not req.after_current_step or job["status"] != "running":
                job["status"] = "paused"
                should_release = True
            job["summary"] = req.reason or ("Will pause after the current step completes." if req.after_current_step and not should_release else "Paused.")
            _record_task_event(job, "paused", {"status": job["status"], "after_current_step": req.after_current_step, "reason": req.reason})
            out = dict(job)
        if should_release:
            exec_backend.release_all_inputs()
        return out

    @app.post("/tasks/{job_id}/resume", dependencies=[Depends(require_auth)])
    def resume_task(job_id: str, req: TaskResumeRequest = TaskResumeRequest()) -> Dict[str, Any]:
        with task_lock:
            job = tasks_store.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Task not found.")
            if job["status"] in ("completed", "failed", "cancelled"):
                return dict(job)
            job["status"] = "running"
            job["pause_after_step"] = False
            job["pending_approval"] = None
            if req.instruction:
                job.setdefault("steering_instructions", []).append(req.instruction)
                job["summary"] = f"Resumed with instruction: {req.instruction}"
            else:
                job["summary"] = "Resumed."
            _record_task_event(job, "resumed", {"status": "running", "instruction": req.instruction})
            return dict(job)

    @app.post("/tasks/{job_id}/takeover", dependencies=[Depends(require_auth)])
    def takeover_task(job_id: str, req: TaskTakeoverRequest = TaskTakeoverRequest()) -> Dict[str, Any]:
        with task_lock:
            job = tasks_store.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Task not found.")
            if job["status"] in ("completed", "failed", "cancelled"):
                return dict(job)
            if req.active:
                job["status"] = "user_takeover"
                job["summary"] = req.handoff_note or "User took manual control."
            else:
                job["status"] = "running"
                job["summary"] = req.handoff_note or "Manual control handed back to Libra."
            _record_task_event(job, "takeover", {"status": job["status"], "active": req.active, "handoff_note": req.handoff_note})
            out = dict(job)
        if req.active:
            exec_backend.release_all_inputs()
        return out

    @app.post("/tasks/{job_id}/approve", dependencies=[Depends(require_auth)])
    def approve_task(job_id: str, req: TaskApproveRequest) -> Dict[str, Any]:
        with task_lock:
            job = tasks_store.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Task not found.")
            if job["status"] in ("completed", "failed", "cancelled"):
                return dict(job)
            job["pending_approval"] = None
            job["status"] = "running" if req.approved else "paused"
            job["summary"] = f"Approval {req.approval_id} {'approved' if req.approved else 'rejected'}."
            _record_task_event(job, "approval_resolved", {"approval_id": req.approval_id, "approved": req.approved, "status": job["status"]})
            return dict(job)

    @app.post("/tasks/{job_id}/cancel", dependencies=[Depends(require_auth)])
    def cancel_task(job_id: str) -> Dict[str, Any]:
        with task_lock:
            job = tasks_store.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Task not found.")
            job["status"] = "cancelled"
            job["pending_approval"] = None
            job["summary"] = "Cancelled."
            _record_task_event(job, "cancelled", {"status": "cancelled"})
            out = dict(job)
        exec_backend.release_all_inputs()
        return out

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    bind_host = os.environ.get("EXECUTOR_BIND_HOST", "127.0.0.1").strip() or "127.0.0.1"
    if not is_allowed_executor_bind_host(bind_host):
        raise SystemExit(
            f"[Libra Remote Executor BLOCKED] Refusing to bind to non-loopback/non-Tailscale host '{bind_host}'. "
            "Use 127.0.0.1 or a Tailscale 100.64.0.0/10 IP (or set EXECUTOR_ALLOW_UNSAFE_BIND=1 to override)."
        )
    bind_port = int(os.environ.get("EXECUTOR_PORT", "8790"))
    token_env = os.environ.get("EXECUTOR_TOKEN", "")
    if not is_valid_server_token(token_env):
        print(
            "[Libra Remote Executor WARNING] EXECUTOR_TOKEN is missing or too short (<16 chars). "
            "All API endpoints will return HTTP 503 until a valid EXECUTOR_TOKEN is provided."
        )
    uvicorn.run(app, host=bind_host, port=bind_port, log_level="info")
