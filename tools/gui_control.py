import ctypes
import os
import sys
import time
from typing import Dict, Any, Optional, Tuple

try:
    import pyautogui
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.05
    PYAUTOGUI_AVAILABLE = True
except ImportError:
    PYAUTOGUI_AVAILABLE = False

try:
    import pygetwindow as gw
    PYGETWINDOW_AVAILABLE = True
except ImportError:
    PYGETWINDOW_AVAILABLE = False


def _attach_thread_desktop():
    """Attaches the current calling thread to the interactive user input desktop on Windows."""
    if sys.platform == "win32" and hasattr(ctypes, "windll"):
        try:
            user32 = ctypes.windll.user32
            hdesk = user32.OpenInputDesktop(0, False, 0x01FF)
            if hdesk:
                user32.SetThreadDesktop(hdesk)
        except Exception:
            pass


class GUIControlAgent:
    """
    Direct Desktop UI Automation Agent for Project Libra.
    Provides safe, programmatic mouse, keyboard, and window interaction:
      - Clicking & double-clicking screen coordinates or active UI elements
      - Keystroke execution, typing, hotkeys, and window focusing
      - Chrome profile selection & application navigation
    """

    def __init__(self):
        _attach_thread_desktop()

    @staticmethod
    def _is_anticheat_active() -> bool:
        try:
            from core.vram_governor import get_vram_governor
            gov = get_vram_governor()
            return bool(gov and gov.is_gaming_lite_mode())
        except Exception:
            return False

    @staticmethod
    def is_available() -> bool:
        return PYAUTOGUI_AVAILABLE

    def get_screen_size(self) -> Tuple[int, int]:
        if self._is_anticheat_active():
            return 1920, 1080
        _attach_thread_desktop()
        if PYAUTOGUI_AVAILABLE:
            sz = pyautogui.size()
            return sz.width, sz.height
        return 1920, 1080

    def get_mouse_position(self) -> Tuple[int, int]:
        if self._is_anticheat_active():
            return 0, 0
        _attach_thread_desktop()
        if PYAUTOGUI_AVAILABLE:
            pos = pyautogui.position()
            return pos.x, pos.y
        return 0, 0

    def silent_ui_click(self, control_name_or_id: str, dry_run: bool = False) -> Dict[str, Any]:
        """
        UFO-Style Background UI Automation Dispatch (Phase 9).
        Attempts to click or invoke a control programmatically via Windows UIAutomation
        without moving the physical mouse cursor. Disabled in Gaming Mode.
        """
        if dry_run:
            return {"status": "success", "action": "silent_ui_click", "target": control_name_or_id, "dry_run": True, "voice_response": f"Prepared silent click on {control_name_or_id}."}
        if self._is_anticheat_active():
            return {
                "status": "paused_for_anticheat",
                "action": "silent_ui_click",
                "target": control_name_or_id,
                "voice_response": "I'll handle that after your game.",
            }

        try:
            import uiautomation as auto
            fg = auto.GetForegroundControl()
            target_clean = control_name_or_id.lower().strip()
            if fg:
                for ctrl in fg.GetChildren():
                    name = (ctrl.Name or "").lower().strip()
                    auto_id = (ctrl.AutomationId or "").lower().strip()
                    if (target_clean in name) or (target_clean in auto_id):
                        try:
                            pat = ctrl.GetPattern(auto.PatternId.InvokePattern)
                            if pat:
                                pat.Invoke()
                                return {"status": "success", "action": "silent_ui_click", "method": "InvokePattern", "voice_response": f"Triggered {ctrl.Name} in background."}
                        except Exception:
                            pass
                        try:
                            leg = ctrl.GetPattern(auto.PatternId.LegacyIAccessiblePattern)
                            if leg:
                                leg.DoDefaultAction()
                                return {"status": "success", "action": "silent_ui_click", "method": "LegacyIAccessible", "voice_response": f"Triggered {ctrl.Name} in background."}
                        except Exception:
                            pass
        except Exception:
            pass

        return {"status": "fallback_needed", "message": "Background invocation unavailable, cursor dispatch required."}

    def move(self, x: int, y: int, duration: float = 0.0, dry_run: bool = False) -> Dict[str, Any]:
        """Moves the cursor smoothly to (x, y)."""
        if dry_run:
            return {"status": "success", "action": "move", "x": x, "y": y, "dry_run": True}
        if self._is_anticheat_active():
            return {
                "status": "paused_for_anticheat",
                "action": "move",
                "x": x,
                "y": y,
                "voice_response": "Anti-Cheat Safe Mode active: PyAutoGUI synthetic input is disabled while a protected game is running.",
            }
        if not PYAUTOGUI_AVAILABLE:
            return {"status": "error", "action": "move", "message": "pyautogui not installed"}
        _attach_thread_desktop()
        try:
            pyautogui.moveTo(int(x), int(y), duration=max(0.0, float(duration)))
            return {"status": "success", "action": "move", "x": int(x), "y": int(y)}
        except Exception as e:
            return {"status": "error", "action": "move", "message": str(e)}

    def hover(self, x: int, y: int, duration: float = 0.35, dwell_sec: float = 0.25, dry_run: bool = False) -> Dict[str, Any]:
        """Moves smoothly to (x, y) and dwells briefly so hover tooltips/menus activate."""
        if dry_run:
            return {"status": "success", "action": "hover", "x": x, "y": y, "dry_run": True}
        res = self.move(x=int(x), y=int(y), duration=duration, dry_run=False)
        if res.get("status") != "success":
            return res
        if dwell_sec > 0:
            time.sleep(min(2.0, float(dwell_sec)))
        return {"status": "ok", "action": "hover", "x": int(x), "y": int(y), "duration": float(duration), "dwell_sec": float(dwell_sec)}

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        clicks: int = 1,
        dry_run: bool = False,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
    ) -> Dict[str, Any]:
        """Performs single or multiple mouse clicks at (x, y) or current position."""
        if dry_run:
            return {"status": "success", "action": "click", "x": x, "y": y, "button": button, "dry_run": True, "verified_change": True, "voice_response": f"Prepared {button} click at {x or 'current'}, {y or 'current'}."}
        if self._is_anticheat_active():
            return {"status": "paused_for_anticheat", "action": "click", "x": x, "y": y, "verified_change": False, "voice_response": "Anti-Cheat Safe Mode active: PyAutoGUI synthetic input is disabled while a protected game is running."}

        if not PYAUTOGUI_AVAILABLE:
            return {"status": "error", "message": "pyautogui not installed", "voice_response": "Desktop automation module is unavailable."}

        _attach_thread_desktop()

        # Pre-action 8x8 perceptual state snapshot (Phase 9 action verification)
        pre_pixels = []
        box = None
        try:
            from PIL import ImageGrab
            if x is not None and y is not None:
                box = (max(0, x - 16), max(0, y - 16), x + 16, y + 16)
                img = ImageGrab.grab(bbox=box).convert("L").resize((8, 8))
                pre_pixels = list(img.getdata())
        except Exception:
            pass

        try:
            if x is not None and y is not None and float(move_duration or 0.0) > 0.0:
                pyautogui.moveTo(x, y, duration=float(move_duration))
                if float(hover_delay or 0.0) > 0.0:
                    time.sleep(min(2.0, float(hover_delay)))
            if x is not None and y is not None:
                pyautogui.click(x=x, y=y, button=button, clicks=clicks)
            else:
                pyautogui.click(button=button, clicks=clicks)

            verified_change = False
            if pre_pixels and box:
                try:
                    time.sleep(0.06)
                    from PIL import ImageGrab
                    img_post = ImageGrab.grab(bbox=box).convert("L").resize((8, 8))
                    post_pixels = list(img_post.getdata())
                    diff_count = sum(1 for a, b in zip(pre_pixels, post_pixels) if abs(a - b) > 15)
                    verified_change = diff_count >= 4
                except Exception:
                    pass

            return {"status": "success", "action": "click", "x": x, "y": y, "button": button, "verified_change": verified_change, "voice_response": "Clicked."}
        except Exception as e:
            return {"status": "error", "message": str(e), "voice_response": f"Failed to click: {e}"}

    def double_click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        dry_run: bool = False,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
    ) -> Dict[str, Any]:
        return self.click(x=x, y=y, button="left", clicks=2, dry_run=dry_run, move_duration=move_duration, hover_delay=hover_delay)

    def right_click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        dry_run: bool = False,
        move_duration: float = 0.0,
        hover_delay: float = 0.0,
    ) -> Dict[str, Any]:
        return self.click(x=x, y=y, button="right", clicks=1, dry_run=dry_run, move_duration=move_duration, hover_delay=hover_delay)

    def press_key(self, key_name: str, dry_run: bool = False) -> Dict[str, Any]:
        """Presses a single keyboard key (e.g., 'enter', 'esc', 'tab', 'space', 'win')."""
        clean_key = (key_name or "").lower().strip()
        if dry_run:
            return {"status": "success", "action": "press_key", "key": clean_key, "dry_run": True, "voice_response": f"Prepared key press: {clean_key}."}
        if self._is_anticheat_active():
            return {"status": "paused_for_anticheat", "action": "press_key", "key": clean_key, "verified_change": False, "voice_response": "Anti-Cheat Safe Mode active: PyAutoGUI synthetic input is disabled while a protected game is running."}

        if not PYAUTOGUI_AVAILABLE:
            return {"status": "error", "message": "pyautogui not installed", "voice_response": "Desktop automation module is unavailable."}

        _attach_thread_desktop()
        try:
            pyautogui.press(clean_key)
            return {"status": "success", "action": "press_key", "key": clean_key, "voice_response": f"Pressed {clean_key}."}
        except Exception as e:
            return {"status": "error", "message": str(e), "voice_response": f"Failed to press key {clean_key}: {e}"}

    def hotkey(self, *keys, dry_run: bool = False) -> Dict[str, Any]:
        """Executes a key combination (e.g. ['ctrl', 'c'], ['alt', 'tab'], ['win', 'd'])."""
        clean_keys = [str(k).lower().strip() for k in keys if k]
        if dry_run:
            return {"status": "success", "action": "hotkey", "keys": clean_keys, "dry_run": True, "voice_response": f"Prepared hotkey: {'+'.join(clean_keys)}."}
        if self._is_anticheat_active():
            return {"status": "paused_for_anticheat", "action": "hotkey", "keys": clean_keys, "verified_change": False, "voice_response": "Anti-Cheat Safe Mode active: PyAutoGUI synthetic input is disabled while a protected game is running."}

        if not PYAUTOGUI_AVAILABLE:
            return {"status": "error", "message": "pyautogui not installed", "voice_response": "Desktop automation module is unavailable."}

        _attach_thread_desktop()
        try:
            pyautogui.hotkey(*clean_keys)
            return {"status": "success", "action": "hotkey", "keys": clean_keys, "voice_response": f"Executed {'+'.join(clean_keys)}."}
        except Exception as e:
            return {"status": "error", "message": str(e), "voice_response": f"Failed to execute hotkey: {e}"}

    def type_text(self, text: str, interval: float = 0.01, dry_run: bool = False) -> Dict[str, Any]:
        """Types arbitrary text string into the currently focused window."""
        if dry_run:
            return {"status": "success", "action": "type_text", "text": text, "dry_run": True, "voice_response": f"Prepared to type: {text[:20]}."}
        if self._is_anticheat_active():
            return {"status": "paused_for_anticheat", "action": "type_text", "verified_change": False, "voice_response": "Anti-Cheat Safe Mode active: PyAutoGUI synthetic input is disabled while a protected game is running."}

        if not PYAUTOGUI_AVAILABLE:
            return {"status": "error", "message": "pyautogui not installed", "voice_response": "Desktop automation module is unavailable."}

        _attach_thread_desktop()
        try:
            pyautogui.write(text, interval=interval)
            return {"status": "success", "action": "type_text", "voice_response": "Typed text."}
        except Exception as e:
            return {"status": "error", "message": str(e), "voice_response": f"Failed to type text: {e}"}

    def focus_window_by_title(self, title_substring: str) -> bool:
        """Finds a window by title substring and restores/activates it."""
        if self._is_anticheat_active():
            return False
        _attach_thread_desktop()
        if not PYGETWINDOW_AVAILABLE:
            return False
        try:
            matches = [w for w in gw.getAllWindows() if title_substring.lower() in (w.title or "").lower()]
            if matches:
                target = matches[0]
                if target.isMinimized:
                    target.restore()
                target.activate()
                time.sleep(0.1)
                return True
        except Exception as e:
            print(f"[GUIControl Focus Warning]: {e}")
        return False

    def select_chrome_profile_ui(self, profile_index: int = 0, dry_run: bool = False) -> Dict[str, Any]:
        """
        Interacts with the Chrome profile selection window:
        Brings Chrome to focus, and if the profile picker is active,
        navigates to the requested profile (0 for first, 1 for second) and selects it.
        """
        if dry_run:
            return {"status": "success", "action": "select_chrome_profile", "index": profile_index, "dry_run": True, "voice_response": f"Selecting account {profile_index + 1} in Chrome."}
        if self._is_anticheat_active():
            return {
                "status": "paused_for_anticheat",
                "action": "select_chrome_profile",
                "index": profile_index,
                "voice_response": "I'll handle that after your game.",
            }

        _attach_thread_desktop()
        self.focus_window_by_title("Google Chrome")
        time.sleep(0.15)

        if PYAUTOGUI_AVAILABLE:
            try:
                # If first account: Enter selects default focused account tile immediately
                if profile_index == 0:
                    pyautogui.press("enter")
                else:
                    # Tab to subsequent profile tiles and press enter
                    for _ in range(profile_index):
                        pyautogui.press("tab")
                        time.sleep(0.05)
                    pyautogui.press("enter")
                return {"status": "success", "action": "select_chrome_profile", "index": profile_index, "voice_response": f"Selected account {profile_index + 1} in Chrome."}
            except Exception as e:
                return {"status": "error", "message": str(e), "voice_response": f"Failed to select profile: {e}"}
        return {"status": "error", "voice_response": "Desktop automation module is unavailable."}

    def click_mark(
        self,
        mark_id: int,
        mark_dict: Dict[int, Dict[str, Any]],
        button: str = "left",
        clicks: int = 1,
        dry_run: bool = False
    ) -> Dict[str, Any]:
        """
        Maps mark_id from Set-of-Mark index directly to native screen coordinates
        and executes mouse click.
        """
        if mark_id not in mark_dict:
            return {
                "status": "error",
                "message": f"Mark [{mark_id}] not found in Set-of-Mark index.",
                "voice_response": f"I could not locate element {mark_id} on your screen."
            }
        target = mark_dict[mark_id]
        cx = target.get("center_x")
        cy = target.get("center_y")
        name = target.get("name") or f"element [{mark_id}]"

        res = self.click(x=cx, y=cy, button=button, clicks=clicks, dry_run=dry_run)
        res["mark_id"] = mark_id
        res["target_name"] = name
        if res.get("status") == "success":
            res["voice_response"] = f"Clicked {name}."
        return res

