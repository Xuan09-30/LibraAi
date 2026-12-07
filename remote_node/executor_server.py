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
import io
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator

try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    Image = None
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

class MoveRequest(BaseModel):
    x: int = Field(..., ge=0)
    y: int = Field(..., ge=0)
    duration: float = Field(0.0, ge=0.0, le=3.0)


class ClickRequest(BaseModel):
    x: Optional[int] = Field(None, ge=0)
    y: Optional[int] = Field(None, ge=0)
    button: str = Field("left")
    clicks: int = Field(1, ge=1, le=3)
    verify_change: bool = Field(True)

    @field_validator("button")
    @classmethod
    def validate_button(cls, v: str) -> str:
        low = (v or "left").strip().lower()
        if low not in ALLOWED_BUTTONS:
            raise ValueError(f"Unsupported mouse button '{v}'. Must be one of {sorted(ALLOWED_BUTTONS)}.")
        return low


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
                    return int(coords["X"]), int(coords["Y"])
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
        pg = self._get_pyautogui()
        if pg is not None:
            pg.moveTo(cx, cy, duration=duration)
            return {"status": "success", "action": "move", "x": cx, "y": cy}
        if self.has_xdotool():
            subprocess.run(
                ["xdotool", "mousemove", str(cx), str(cy)],
                env=self._x11_env(),
                check=True,
                timeout=3.0,
            )
            return {"status": "success", "action": "move", "x": cx, "y": cy}
        raise RuntimeError("Neither pyautogui nor xdotool is available.")

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        clicks: int = 1,
        verify_change: bool = True,
    ) -> Dict[str, Any]:
        cx, cy = (None, None)
        if x is not None and y is not None:
            cx, cy = self.clamp_coordinates(x, y)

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
        pg = self._get_pyautogui()
        if pg is not None:
            pg.write(text, interval=interval)
            return {"status": "success", "action": "type_text", "voice_response": "Typed text."}
        if self.has_xdotool():
            delay_ms = max(1, int(interval * 1000))
            subprocess.run(
                ["xdotool", "type", "--clearmodifiers", "--delay", str(delay_ms), "--", text],
                env=self._x11_env(),
                check=True,
                timeout=max(5.0, len(text) * max(interval, 0.02) + 3.0),
            )
            return {"status": "success", "action": "type_text", "voice_response": "Typed text."}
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

    def launch_browser(self, url: Optional[str] = None, cdp_port: Optional[int] = None) -> Dict[str, Any]:
        port = int(cdp_port or self.default_cdp_port)
        status = self.get_browser_status(cdp_port=port)
        if status.get("running"):
            self.focus_window("Chrome") or self.focus_window("Chromium")
            return {
                "status": "success",
                "already_running": True,
                "cdp_port": port,
                "tabs_count": status.get("tabs_count", 0),
            }

        binary = self.find_browser_binary()
        if not binary:
            raise RuntimeError("No Chrome or Chromium binary found on the remote Ubuntu host.")

        os.makedirs(self.browser_profile_dir, exist_ok=True)
        cmd = [
            binary,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.browser_profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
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

    def get_capabilities(self) -> Dict[str, Any]:
        """Returns structured node capabilities for Desktop GUI and RemoteTaskClient."""
        w, h = self.get_screen_size()
        browser = self.get_browser_status()
        return {
            "node_version": "1.1.0",
            "protocol_version": 1,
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
                "mss": MSS_AVAILABLE,
                "pillow": PIL_AVAILABLE,
            },
            "ollama_installed": shutil.which("ollama") is not None,
            "task_offload_ready": True,
            "supported_targets": ["gui_automation", "browser_cdp"],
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
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
    )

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

    @app.get("/health", dependencies=[Depends(require_auth)])
    def health() -> Dict[str, Any]:
        w, h = exec_backend.get_screen_size()
        browser = exec_backend.get_browser_status()
        return {
            "status": "ok",
            "display": exec_backend.display,
            "screen_size": [w, h],
            "mss_available": MSS_AVAILABLE,
            "pillow_available": PIL_AVAILABLE,
            "xdotool_available": exec_backend.has_xdotool(),
            "wmctrl_available": exec_backend.has_wmctrl(),
            "browser_running": bool(browser.get("running")),
            "cdp_port": browser.get("cdp_port", exec_backend.default_cdp_port),
        }

    @app.get("/screen_size", dependencies=[Depends(require_auth)])
    def screen_size() -> Dict[str, Any]:
        w, h = exec_backend.get_screen_size()
        return {"width": w, "height": h, "display": exec_backend.display}

    @app.get("/mouse_position", dependencies=[Depends(require_auth)])
    def mouse_position() -> Dict[str, Any]:
        x, y = exec_backend.get_mouse_position()
        return {"x": x, "y": y}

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
    ) -> Response:
        try:
            bbox = (x, y, w, h) if None not in (x, y, w, h) else None
            img = exec_backend.capture_image(bbox=bbox)
            orig_w, orig_h = img.size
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
                    "X-Screen-Width": str(orig_w),
                    "X-Screen-Height": str(orig_h),
                },
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Screenshot failed: {e}")

    @app.post("/move", dependencies=[Depends(require_auth)])
    def move(req: MoveRequest) -> Dict[str, Any]:
        try:
            return exec_backend.move(req.x, req.y, duration=req.duration)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/click", dependencies=[Depends(require_auth)])
    def click(req: ClickRequest) -> Dict[str, Any]:
        try:
            return exec_backend.click(
                x=req.x,
                y=req.y,
                button=req.button,
                clicks=req.clicks,
                verify_change=req.verify_change,
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/scroll", dependencies=[Depends(require_auth)])
    def scroll(req: ScrollRequest) -> Dict[str, Any]:
        try:
            return exec_backend.scroll(req.clicks, x=req.x, y=req.y)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/press", dependencies=[Depends(require_auth)])
    def press(req: PressRequest) -> Dict[str, Any]:
        try:
            return exec_backend.press_key(req.key)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/hotkey", dependencies=[Depends(require_auth)])
    def hotkey(req: HotkeyRequest) -> Dict[str, Any]:
        try:
            return exec_backend.hotkey(req.keys)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/type", dependencies=[Depends(require_auth)])
    def type_text(req: TypeRequest) -> Dict[str, Any]:
        try:
            return exec_backend.type_text(req.text, interval=req.interval)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/focus_window", dependencies=[Depends(require_auth)])
    def focus_window(req: FocusWindowRequest) -> Dict[str, Any]:
        try:
            focused = exec_backend.focus_window(req.title)
            return {"status": "success" if focused else "not_found", "focused": focused, "title": req.title}
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/browser/launch", dependencies=[Depends(require_auth)])
    def launch_browser(req: BrowserLaunchRequest) -> Dict[str, Any]:
        try:
            return exec_backend.launch_browser(url=req.url, cdp_port=req.cdp_port)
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

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    bind_host = os.environ.get("EXECUTOR_BIND_HOST", "127.0.0.1").strip() or "127.0.0.1"
    bind_port = int(os.environ.get("EXECUTOR_PORT", "8790"))
    token_env = os.environ.get("EXECUTOR_TOKEN", "")
    if not is_valid_server_token(token_env):
        print(
            "[Libra Remote Executor WARNING] EXECUTOR_TOKEN is missing or too short (<16 chars). "
            "All API endpoints will return HTTP 503 until a valid EXECUTOR_TOKEN is provided."
        )
    uvicorn.run(app, host=bind_host, port=bind_port, log_level="info")
