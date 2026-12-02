import os
import sys
import re
import subprocess
import webbrowser
import ctypes
from ctypes import wintypes
import psutil

PSUTIL_AVAILABLE = True

from core.game_discovery import GameDiscoveryEngine
from core.trust_guard import get_trust_guard, RiskTier
from core.app_audit import record_app_audit_event


class SafeOSDispatcher:
    """
    Safe allowlist and autonomous discovery operating system dispatcher for Libra AI.
    Strictly forbids arbitrary shell executions, injected keystrokes, and stored credentials.
    Enforces official protocol handlers, CLI parameters, and confirmation guards for destructive operations.
    """

    ALLOWLIST = {
        "valorant",
        "steam",
        "browser",
        "spotify",
        "discord",
        "roblox",
    }

    PROTECTED_SYSTEM_PROCESSES = {
        "explorer.exe",
        "svchost.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "lsass.exe",
        "system",
        "python.exe",
        "pythonw.exe",
        "smss.exe",
        "services.exe",
        "dwm.exe",
        "fontdrvhost.exe",
        "registry",
        "idle",
    }

    BLOCKED_BINARIES = {
        "cmd.exe", "powershell.exe", "pwsh.exe", "regedit.exe", "format.com",
        "cmd", "powershell", "pwsh", "regedit", "format", "malicious_app.exe"
    }

    def __init__(self, discovery: GameDiscoveryEngine | None = None, audit_log_path: str | None = None):
        self.discovery = discovery if discovery is not None else GameDiscoveryEngine()
        self.audit_log_path = audit_log_path
        self.last_launch_result: dict = {}

    @staticmethod
    def _find_riot_client() -> str:
        candidates = [
            r"C:\Riot Games\Riot Client\RiotClientServices.exe",
            os.path.expandvars(r"%PROGRAMFILES%\Riot Games\Riot Client\RiotClientServices.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Riot Games\Riot Client\RiotClientServices.exe"),
        ]
        for path in candidates:
            if os.path.exists(path):
                return path
        return "RiotClientServices.exe"

    def get_launch_spec(self, app_id: str) -> dict | None:
        """Returns the allowlisted or discovered execution specification without running the application."""
        norm = app_id.lower().strip()

        if norm == "valorant":
            return {
                "app_id": "valorant",
                "executable": self._find_riot_client(),
                "args": ["--launch-product=valorant", "--launch-patchline=live"],
                "type": "executable",
                "keystrokes_injected": False,
                "passwords_stored": False,
            }
        elif norm == "steam":
            return {
                "app_id": "steam",
                "uri": "steam://open/main",
                "type": "protocol",
                "keystrokes_injected": False,
                "passwords_stored": False,
            }
        elif norm == "browser":
            return {
                "app_id": "browser",
                "target": "https://www.google.com",
                "type": "browser",
                "keystrokes_injected": False,
                "passwords_stored": False,
            }
        elif norm == "roblox":
            discovered_roblox = self.discovery.resolve_app("roblox") if self.discovery else None
            if discovered_roblox:
                return {
                    "app_id": "roblox",
                    "name": discovered_roblox.get("name", "Roblox"),
                    "target": discovered_roblox.get("target", "RobloxPlayerBeta.exe"),
                    "launch_type": discovered_roblox.get("launch_type", "executable"),
                    "type": discovered_roblox.get("launch_type", "executable"),
                    "installed": True,
                    "keystrokes_injected": False,
                    "passwords_stored": False,
                }
            return {
                "app_id": "roblox",
                "name": "Roblox",
                "executable": r"AppData\Local\Roblox\Versions\RobloxPlayerBeta.exe",
                "target": r"AppData\Local\Roblox\Versions\RobloxPlayerBeta.exe",
                "launch_type": "executable",
                "type": "executable",
                "installed": False,
                "keystrokes_injected": False,
                "passwords_stored": False,
            }
        elif norm in ["spotify", "discord"]:
            discovered_app = self.discovery.resolve_app(norm) if self.discovery else None
            if discovered_app:
                return {
                    "app_id": norm,
                    "name": discovered_app.get("name", norm.title()),
                    "target": discovered_app.get("target"),
                    "args": discovered_app.get("args", []),
                    "launch_type": discovered_app.get("launch_type", "executable"),
                    "type": discovered_app.get("launch_type", "executable"),
                    "installed": True,
                    "keystrokes_injected": False,
                    "passwords_stored": False,
                }
            return {
                "app_id": norm,
                "uri": f"{norm}:",
                "type": "protocol",
                "keystrokes_injected": False,
                "passwords_stored": False,
            }

        if norm in self.ALLOWLIST:
            return {
                "app_id": norm,
                "type": "executable",
                "keystrokes_injected": False,
                "passwords_stored": False,
            }
        return None

    @staticmethod
    def _get_clean_env() -> dict:
        """Returns a sanitized environment with Python venv and CUDA hooks stripped."""
        clean = os.environ.copy()
        clean.pop("VIRTUAL_ENV", None)
        clean.pop("PYTHONHOME", None)
        clean.pop("PYTHONPATH", None)
        if "PATH" in clean:
            paths = clean["PATH"].split(os.pathsep)
            filtered = [
                p for p in paths
                if "venv" not in p.lower()
                and "libraai" not in p.lower()
                and "\\libra\\" not in p.lower()
            ]
            clean["PATH"] = os.pathsep.join(filtered)
        return clean

    def _execute_spec(self, norm: str, spec: dict) -> tuple[bool, str]:
        """Safely executes an allowlisted application spec outside venv."""
        try:
            clean_env = self._get_clean_env()
            creationflags = 0
            if sys.platform == "win32":
                creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

            if norm == "valorant":
                cmd = [spec["executable"]] + spec["args"]
                cwd = os.path.dirname(spec["executable"]) if os.path.exists(spec["executable"]) else None
                subprocess.Popen(cmd, cwd=cwd, env=clean_env, creationflags=creationflags, close_fds=True)
                return True, "Launching Valorant via Riot Client."
            elif norm == "steam":
                uri = spec["uri"]
                if sys.platform == "win32":
                    subprocess.Popen(["explorer.exe", uri], close_fds=True)
                else:
                    webbrowser.open(uri)
                return True, "Opening Steam."
            elif norm == "browser":
                webbrowser.open(spec["target"])
                return True, "Opening default browser."
            elif norm == "roblox":
                if not spec.get("installed", False):
                    return (
                        False,
                        "I searched your Start Menu, Steam, and AppData folders, but Roblox doesn't appear to be installed on this PC.",
                    )
                target = spec.get("target")
                l_type = spec.get("launch_type", "executable")
                if l_type == "uwp" or (target and target.startswith("shell:AppsFolder")):
                    subprocess.Popen(["explorer.exe", target], close_fds=True)
                elif l_type == "lnk" or (target and target.endswith(".lnk")):
                    subprocess.Popen(["explorer.exe", target], close_fds=True)
                else:
                    cwd = os.path.dirname(target) if target and os.path.exists(target) else None
                    subprocess.Popen([target], cwd=cwd, env=clean_env, creationflags=creationflags, close_fds=True)
                return True, "Launching Roblox."
            elif norm in ["spotify", "discord"]:
                if spec.get("target"):
                    target = spec["target"]
                    l_type = spec.get("launch_type", "executable")
                    args = spec.get("args", [])
                    if l_type == "uwp" or target.startswith("shell:AppsFolder"):
                        subprocess.Popen(["explorer.exe", target], close_fds=True)
                    elif l_type == "lnk" or target.endswith(".lnk"):
                        subprocess.Popen(["explorer.exe", target], close_fds=True)
                    else:
                        cwd = os.path.dirname(target) if os.path.exists(target) else None
                        subprocess.Popen([target] + args, cwd=cwd, env=clean_env, creationflags=creationflags, close_fds=True)
                    return True, f"Launching {norm.title()}."
                uri = spec["uri"]
                if sys.platform == "win32":
                    subprocess.Popen(["explorer.exe", uri], close_fds=True)
                else:
                    webbrowser.open(uri)
                return True, f"Launching {norm.title()}."
        except Exception as e:
            return False, f"Failed to launch {norm}: {e}"

        return False, f"Failed to dispatch {norm}."

    def launch_app(
        self,
        app_id: str,
        dry_run: bool = False,
        *,
        raw_trigger: str = "",
        route: str = "dispatcher.direct",
        allow_fuzzy: bool = True,
        confirmed: bool = False,
    ) -> tuple[bool, str]:
        """
        Launches an application or game.
        Checks static allowlist first, then queries the Autonomous Game & App Discovery Engine.
        Enforces security blocking on dangerous shell binaries, confirmation on low-score fuzzy
        or fuzzy game matches, audit logging on every attempt, and isolates processes outside venv.
        """
        norm = (app_id or "").lower().strip()
        trigger_text = raw_trigger or app_id or ""
        self.last_launch_result = {}

        def _finish(
            ok: bool,
            msg: str,
            *,
            event: str = "launch",
            outcome: str | None = None,
            resolved_app: str | None = None,
            resolved_target: str | None = None,
            match_type: str = "none",
            fuzzy_score: float = 0.0,
            is_game: bool = False,
            requires_confirmation: bool = False,
            suggested_key: str | None = None,
        ) -> tuple[bool, str]:
            final_outcome = outcome or (
                "confirmation_required"
                if requires_confirmation
                else ("dry_run" if (dry_run and ok) else ("success" if ok else "error"))
            )
            self.last_launch_result = {
                "ok": ok,
                "status": final_outcome,
                "message": msg,
                "requires_confirmation": requires_confirmation,
                "suggested_app": resolved_app if requires_confirmation else None,
                "suggested_key": suggested_key if requires_confirmation else None,
                "resolved_app": resolved_app,
                "match_type": match_type,
                "fuzzy_score": round(float(fuzzy_score or 0.0), 4),
                "is_game": bool(is_game),
                "route": route,
            }
            record_app_audit_event(
                event=event,
                outcome=final_outcome,
                raw_trigger=trigger_text,
                route=route,
                requested_target=app_id,
                resolved_app=resolved_app,
                resolved_target=resolved_target,
                match_type=match_type,
                fuzzy_score=fuzzy_score,
                is_game=is_game,
                dry_run=dry_run,
                detail=msg,
                audit_log_path=self.audit_log_path,
            )
            return ok, msg

        if not norm:
            return _finish(
                False,
                "No application name specified.",
                event="launch_blocked",
                outcome="blocked",
            )

        # Hard safety guard: close/negation strings must NEVER launch anything
        if GameDiscoveryEngine.CLOSE_OR_NEGATION_PREFIX_RE.match(norm):
            return _finish(
                False,
                f"Blocked launch for close or negated request '{app_id}'.",
                event="launch_blocked",
                outcome="blocked",
                match_type="blocked_close_or_negation",
            )

        # Blocked dangerous system binaries
        if any(norm == b or norm.endswith(f"\\{b}") or norm.endswith(f"/{b}") for b in self.BLOCKED_BINARIES):
            return _finish(
                False,
                f"Application '{app_id}' is not in the approved safety allowlist.",
                event="launch_blocked",
                outcome="blocked",
            )

        # 1. Check static ALLOWLIST first (exact match only)
        if norm in self.ALLOWLIST:
            spec = self.get_launch_spec(norm)
            if not spec:
                return _finish(
                    False,
                    f"Application '{app_id}' could not be resolved in the allowlist.",
                    event="launch_blocked",
                    outcome="not_found",
                    match_type="allowlist",
                    fuzzy_score=1.0,
                )

            app_display = spec.get("name") or norm.title()
            spec_target = spec.get("target") or spec.get("executable") or spec.get("uri")
            is_game = GameDiscoveryEngine.is_protected_game(norm, spec)

            if dry_run:
                return _finish(
                    True,
                    f"Allowlisted launch prepared for {norm}.",
                    event="launch",
                    outcome="dry_run",
                    resolved_app=app_display,
                    resolved_target=spec_target,
                    match_type="allowlist",
                    fuzzy_score=1.0,
                    is_game=is_game,
                )

            ok, msg = self._execute_spec(norm, spec)
            return _finish(
                ok,
                msg,
                event="launch",
                outcome="success" if ok else "error",
                resolved_app=app_display,
                resolved_target=spec_target,
                match_type="allowlist",
                fuzzy_score=1.0,
                is_game=is_game,
            )

        # 2. Check Autonomous Game & App Discovery Engine with match score metadata
        meta = self.discovery.resolve_app_with_metadata(norm, allow_fuzzy=allow_fuzzy)
        resolved = meta.get("app")
        match_type = meta.get("match_type", "none")
        fuzzy_score = float(meta.get("fuzzy_score", 0.0) or 0.0)
        is_game = bool(meta.get("is_game", False))
        requires_conf = bool(meta.get("requires_confirmation", False))
        matched_key = meta.get("matched_key")

        if resolved and requires_conf and not confirmed:
            app_name = resolved.get("name", (matched_key or norm).title())
            target = resolved.get("target")
            prompt_msg = f"Did you mean {app_name}? Say 'yes' if you want me to open {app_name}."
            return _finish(
                False,
                prompt_msg,
                event="launch_confirm_requested",
                outcome="confirmation_required",
                resolved_app=app_name,
                resolved_target=target,
                match_type=match_type,
                fuzzy_score=fuzzy_score,
                is_game=is_game,
                requires_confirmation=True,
                suggested_key=matched_key or app_name.lower(),
            )

        if resolved:
            app_name = resolved.get("name", norm.title())
            target = resolved.get("target")
            launch_type = resolved.get("launch_type", "uri")

            if target:
                t_lower = target.lower()
                if any(t_lower.endswith(b) for b in self.BLOCKED_BINARIES):
                    return _finish(
                        False,
                        f"Application '{app_id}' is not in the approved safety allowlist.",
                        event="launch_blocked",
                        outcome="blocked",
                        resolved_app=app_name,
                        resolved_target=target,
                        match_type=match_type,
                        fuzzy_score=fuzzy_score,
                        is_game=is_game,
                    )

            if dry_run:
                return _finish(
                    True,
                    f"Discovered launch prepared for {app_name} via {launch_type}.",
                    event="launch",
                    outcome="dry_run",
                    resolved_app=app_name,
                    resolved_target=target,
                    match_type=match_type,
                    fuzzy_score=fuzzy_score,
                    is_game=is_game,
                )

            try:
                clean_env = self._get_clean_env()
                creationflags = 0
                if sys.platform == "win32":
                    creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

                # 0. Windows UWP / shell:AppsFolder targets
                if launch_type == "uwp" or (target and target.startswith("shell:AppsFolder")):
                    if sys.platform == "win32":
                        subprocess.Popen(["explorer.exe", target], close_fds=True)
                        return _finish(
                            True,
                            f"Launching {app_name}.",
                            resolved_app=app_name,
                            resolved_target=target,
                            match_type=match_type,
                            fuzzy_score=fuzzy_score,
                            is_game=is_game,
                        )
                    return _finish(
                        False,
                        "UWP launch is only supported on Windows.",
                        resolved_app=app_name,
                        resolved_target=target,
                        match_type=match_type,
                        fuzzy_score=fuzzy_score,
                        is_game=is_game,
                    )

                # 1. Steam URI or URI protocols (Detached via explorer.exe)
                elif launch_type == "uri" or (target and target.startswith("steam://")) or (target and target.endswith(".url")):
                    uri_target = target
                    if target.endswith(".url") and os.path.isfile(target):
                        try:
                            with open(target, "r", encoding="utf-8", errors="ignore") as uf:
                                for line in uf:
                                    if line.startswith("URL="):
                                        uri_target = line.split("URL=", 1)[1].strip()
                                        break
                        except Exception:
                            pass

                    # Never launch broken ms-windows-store or bare roblox URIs
                    if uri_target.lower().startswith(("ms-windows-store:", "roblox:", "roblox-player:")):
                        return _finish(
                            False,
                            f"I searched your Start Menu, Steam, and AppData folders, but {app_name} doesn't appear to be installed on this PC.",
                            event="launch_blocked",
                            outcome="not_found",
                            resolved_app=app_name,
                            resolved_target=uri_target,
                            match_type=match_type,
                            fuzzy_score=fuzzy_score,
                            is_game=is_game,
                        )

                    if sys.platform == "win32":
                        subprocess.Popen(["explorer.exe", uri_target], close_fds=True)
                    else:
                        webbrowser.open(uri_target)
                    return _finish(
                        True,
                        f"Launching {app_name}.",
                        resolved_app=app_name,
                        resolved_target=uri_target,
                        match_type=match_type,
                        fuzzy_score=fuzzy_score,
                        is_game=is_game,
                    )

                # 2. Executable targets with CLI arguments
                elif launch_type == "executable" and resolved.get("args"):
                    cmd = [target] + resolved["args"]
                    cwd = os.path.dirname(target) if os.path.exists(target) else None
                    subprocess.Popen(cmd, cwd=cwd, env=clean_env, creationflags=creationflags, close_fds=True)
                    return _finish(
                        True,
                        f"Launching {app_name}.",
                        resolved_app=app_name,
                        resolved_target=target,
                        match_type=match_type,
                        fuzzy_score=fuzzy_score,
                        is_game=is_game,
                    )

                # 3. Direct .lnk shortcuts
                elif (target and target.endswith(".lnk")) or launch_type == "lnk":
                    if sys.platform == "win32":
                        subprocess.Popen(["explorer.exe", target], close_fds=True)
                    else:
                        cwd = os.path.dirname(target) if os.path.exists(target) else None
                        subprocess.Popen([target], cwd=cwd, env=clean_env, close_fds=True)
                    return _finish(
                        True,
                        f"Launching {app_name}.",
                        resolved_app=app_name,
                        resolved_target=target,
                        match_type=match_type,
                        fuzzy_score=fuzzy_score,
                        is_game=is_game,
                    )

                # 4. Direct .exe targets
                elif (target and target.endswith(".exe")) or launch_type == "executable":
                    cmd = [target]
                    cwd = os.path.dirname(target) if os.path.exists(target) else None
                    subprocess.Popen(cmd, cwd=cwd, env=clean_env, creationflags=creationflags, close_fds=True)
                    return _finish(
                        True,
                        f"Launching {app_name}.",
                        resolved_app=app_name,
                        resolved_target=target,
                        match_type=match_type,
                        fuzzy_score=fuzzy_score,
                        is_game=is_game,
                    )
                else:
                    return _finish(
                        False,
                        f"Unknown launch target for {app_name}.",
                        resolved_app=app_name,
                        resolved_target=target,
                        match_type=match_type,
                        fuzzy_score=fuzzy_score,
                        is_game=is_game,
                    )
            except Exception as e:
                return _finish(
                    False,
                    f"Failed to launch {app_name}: {e}",
                    resolved_app=app_name,
                    resolved_target=target,
                    match_type=match_type,
                    fuzzy_score=fuzzy_score,
                    is_game=is_game,
                )

        return _finish(
            False,
            f"Application '{app_id}' is not in the approved safety allowlist or was not found in your Start Menu, Steam, or AppData folders.",
            event="launch_blocked",
            outcome="not_found",
            match_type=match_type,
            fuzzy_score=fuzzy_score,
            is_game=is_game,
        )

    def close_active_window(self, dry_run: bool = False) -> tuple[bool, str]:
        """Safely closes or minimizes the foreground window using Win32 API."""
        if dry_run:
            return True, "Active window close signal prepared."

        try:
            if sys.platform == "win32":
                user32 = ctypes.windll.user32
                hwnd = user32.GetForegroundWindow()
                if not hwnd:
                    return False, "No active foreground window detected."

                # Check if foreground window is Libra herself; if so, resolve user workspace
                w_pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(w_pid))
                if w_pid.value == os.getpid():
                    from tools.window_context import ActiveWindowEngine
                    ext_hwnd = ActiveWindowEngine._find_top_external_window(user32, hwnd, os.getpid())
                    if ext_hwnd:
                        hwnd = ext_hwnd
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(w_pid))

                app_name = "active window"
                proc_name = ""
                if w_pid.value > 0 and PSUTIL_AVAILABLE:
                    try:
                        p = psutil.Process(w_pid.value)
                        proc_name = (p.name() or "").lower()
                        app_name = proc_name.replace(".exe", "").title()
                        if proc_name in self.PROTECTED_SYSTEM_PROCESSES:
                            return False, f"Process '{proc_name}' is a protected system process and cannot be closed."
                        # For stubborn tray apps like Discord or Spotify, force kill process via taskkill
                        if proc_name in ["discord.exe", "spotify.exe", "steam.exe"]:
                            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                            try:
                                subprocess.run(
                                    ["taskkill.exe", "/F", "/T", "/IM", proc_name],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    creationflags=creation_flags,
                                )
                            except Exception:
                                pass
                            try:
                                p.kill()
                            except Exception:
                                pass
                            return True, f"Closed {app_name}."
                    except Exception:
                        pass

                # WM_CLOSE = 0x0010
                user32.PostMessageW(hwnd, 0x0010, 0, 0)
                return True, f"Closed {app_name}."
            return False, "Active window close is only supported on Windows."
        except Exception as e:
            return False, f"Error closing active window: {e}"

    def close_app(
        self,
        target: str,
        dry_run: bool = False,
        *,
        raw_trigger: str = "",
        route: str = "dispatcher.direct",
    ) -> tuple[bool, str]:
        """
        Closes any named user application via psutil process matching or closes the active foreground window,
        while strictly protecting critical Windows and Python system processes.
        Never launches any application and records every close attempt to the local audit log.
        """
        raw_norm = (target or "").lower().strip()
        raw_norm = re.sub(r"^(?:my|the)\s+", "", raw_norm).strip()
        norm = raw_norm.replace(".exe", "").strip()
        trigger_text = raw_trigger or target or ""

        def _finish_close(
            ok: bool,
            msg: str,
            *,
            event: str = "close",
            outcome: str | None = None,
            resolved_app: str | None = None,
            resolved_target: str | None = None,
            match_type: str = "exact",
            fuzzy_score: float = 1.0,
        ) -> tuple[bool, str]:
            final_outcome = outcome or ("dry_run" if (dry_run and ok) else ("success" if ok else "not_found"))
            record_app_audit_event(
                event=event,
                outcome=final_outcome,
                raw_trigger=trigger_text,
                route=route,
                requested_target=target,
                resolved_app=resolved_app or (norm.title() if norm else None),
                resolved_target=resolved_target,
                match_type=match_type,
                fuzzy_score=fuzzy_score,
                is_game=GameDiscoveryEngine.is_protected_game(norm),
                dry_run=dry_run,
                detail=msg,
                audit_log_path=self.audit_log_path,
            )
            return ok, msg

        # Handle Whisper acoustic slip for Discord ("this card", "this cord")
        if norm in ["this card", "this cord", "dis card", "discord"]:
            norm = "discord"

        if norm in ["active", "close_active", "window", "it", "current window", "active window", "this", "this window", "this app"]:
            ok, msg = self.close_active_window(dry_run=dry_run)
            return _finish_close(
                ok,
                msg,
                outcome="dry_run" if (dry_run and ok) else ("success" if ok else "error"),
                resolved_app="Active Window",
                resolved_target="foreground_window",
                match_type="exact",
                fuzzy_score=1.0,
            )

        # Protect critical Windows & Python system processes
        candidate_exe = f"{norm}.exe"
        if raw_norm in self.PROTECTED_SYSTEM_PROCESSES or candidate_exe in self.PROTECTED_SYSTEM_PROCESSES or norm in self.PROTECTED_SYSTEM_PROCESSES:
            return _finish_close(
                False,
                f"Process '{target}' is a protected critical system process and cannot be terminated.",
                event="close_blocked",
                outcome="blocked",
                resolved_app=target,
                resolved_target=candidate_exe,
                match_type="exact",
                fuzzy_score=1.0,
            )

        if dry_run:
            return _finish_close(
                True,
                f"Termination signal prepared for {norm}.",
                outcome="dry_run",
                resolved_app=norm.title(),
                resolved_target=candidate_exe,
                match_type="exact",
                fuzzy_score=1.0,
            )

        aliases = {
            "valorant": ["valorant.exe", "valorant-win64-shipping.exe"],
            "steam": ["steam.exe"],
            "browser": ["chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"],
            "chrome": ["chrome.exe"],
            "spotify": ["spotify.exe"],
            "discord": ["discord.exe", "discordcanary.exe", "discordptb.exe"],
            "roblox": ["robloxplayerbeta.exe", "robloxplayerlauncher.exe", "windows10universal.exe"],
            "notepad": ["notepad.exe"],
            "vscode": ["code.exe"],
            "vs code": ["code.exe"],
            "calculator": ["calculatorapp.exe", "calc.exe"],
        }
        target_names = set(aliases.get(norm, [candidate_exe, norm]))
        resolved_app_name = norm.title() if norm else None
        resolved_exe_hint = candidate_exe
        close_match_type = "exact" if norm in aliases else "direct"
        close_score = 1.0 if norm in aliases else 0.0

        # Dynamically inspect discovery engine WITHOUT fuzzy matching (never guess unrelated apps on close)
        if self.discovery:
            try:
                meta = self.discovery.resolve_app_with_metadata(norm, allow_fuzzy=False)
                resolved = meta.get("app") if not meta.get("requires_confirmation") else None
                if resolved:
                    close_match_type = meta.get("match_type", "exact")
                    close_score = float(meta.get("fuzzy_score", 1.0) or 1.0)
                    t_path = resolved.get("target") or ""
                    if t_path.lower().endswith(".exe"):
                        exe_name = os.path.basename(t_path).lower()
                        target_names.add(exe_name)
                        target_names.add(exe_name.replace(".exe", ""))
                        resolved_exe_hint = exe_name
                    name_str = (resolved.get("name") or "").lower()
                    if name_str:
                        resolved_app_name = resolved.get("name")
                        target_names.add(f"{name_str}.exe")
                        target_names.add(name_str)
            except Exception:
                pass

        terminated_count = 0
        try:
            for proc in psutil.process_iter(["name", "pid"]):
                try:
                    pname = (proc.info.get("name") or "").lower().strip()
                    if not pname or pname in self.PROTECTED_SYSTEM_PROCESSES:
                        continue
                    pname_stem = pname.replace(".exe", "")
                    if (
                        pname in target_names
                        or pname_stem in target_names
                        or pname_stem == norm
                        or (len(norm) >= 4 and (norm in pname_stem or pname_stem in norm))
                    ):
                        try:
                            proc.kill()
                        except Exception:
                            proc.terminate()
                        terminated_count += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue

            # On Windows, run taskkill for stubborn tray apps or if psutil missed handles
            if sys.platform == "win32" and (norm in ["discord", "spotify", "steam"] or terminated_count == 0):
                for exe in list(target_names):
                    if exe.endswith(".exe") and exe not in self.PROTECTED_SYSTEM_PROCESSES:
                        try:
                            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                            res = subprocess.run(
                                ["taskkill.exe", "/F", "/T", "/IM", exe],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                creationflags=creation_flags,
                            )
                            if res.returncode == 0:
                                terminated_count += 1
                        except Exception:
                            pass
        except Exception as e:
            return _finish_close(
                False,
                f"Failed to close {target}: {e}",
                outcome="error",
                resolved_app=resolved_app_name,
                resolved_target=resolved_exe_hint,
                match_type=close_match_type,
                fuzzy_score=close_score,
            )

        if terminated_count > 0:
            return _finish_close(
                True,
                f"Closed {target.title()} ({terminated_count} process{'es' if terminated_count > 1 else ''} terminated).",
                outcome="success",
                resolved_app=resolved_app_name,
                resolved_target=resolved_exe_hint,
                match_type=close_match_type,
                fuzzy_score=close_score,
            )
        return _finish_close(
            False,
            f"No active running process found for {target.title()}.",
            outcome="not_found",
            resolved_app=resolved_app_name,
            resolved_target=resolved_exe_hint,
            match_type=close_match_type,
            fuzzy_score=close_score,
        )

    def terminate_app(
        self,
        target: str,
        dry_run: bool = False,
        *,
        raw_trigger: str = "",
        route: str = "dispatcher.terminate_app",
    ) -> tuple[bool, str]:
        """Backward-compatible alias for close_app()."""
        return self.close_app(target, dry_run=dry_run, raw_trigger=raw_trigger, route=route)

    def request_shutdown(self, confirmed: bool = False, dry_run: bool = False) -> tuple[bool, str]:
        """
        Guarded system shutdown.
        Requires explicit user confirmation before issuing the OS shutdown command.
        """
        if not confirmed:
            return False, "Confirmation required: Are you sure you want to shut down your PC?"

        if dry_run:
            return True, "[Dry Run] Scheduled shutdown."

        try:
            if sys.platform == "win32":
                subprocess.run(["shutdown", "/s", "/t", "60"], check=True)
                return True, "Shutting down the system in 60 seconds."
            return False, "Shutdown is only supported on Windows."
        except Exception as e:
            return False, f"Failed to schedule shutdown: {e}"

    def dispatch_weather(self, prompt: str, dry_run: bool = False, default_city: str = "Kuala Lumpur") -> dict:
        """Executes isolated weather telemetry directly via tools.weather."""
        return dispatch_weather(prompt, dry_run=dry_run, default_city=default_city)


# ---------------------------------------------------------------------------
# STRICT ROUTE ISOLATION: WEATHER ENGINE
# ---------------------------------------------------------------------------
def is_weather_intent(prompt: str) -> bool:
    """Determines if a prompt is an isolated weather or forecast query."""
    if not prompt or not str(prompt).strip():
        return False
    q_lower = str(prompt).lower().strip()
    if re.search(r"\b(?:can\s+you\s+predict|predict\s+the\s+weather|next\s+month|next\s+year)\b", q_lower):
        return False
    return bool(re.search(
        r"\b(?:weather|forecast|rain\s+forecast|rain\s+chance|raining|temperature|is\s+it\s+(?:going\s+to\s+)?rain|how\s+(?:hot|cold|warm)\s+is\s+it)\b",
        q_lower
    ))


def dispatch_weather(prompt: str, dry_run: bool = False, default_city: str = "Kuala Lumpur", context_city: str | None = None) -> dict:
    """
    Direct, strictly isolated weather dispatcher.
    Bypasses LLM planning, RAG pipelines, Wikipedia searches, and web search agents completely.
    Executes ONLY tools/weather.py and returns clean Open-Meteo telemetry immediately.
    """
    from tools.weather import get_weather, get_weekly_forecast, geocode_location, BUILT_IN_LOCATIONS
    q_lower = str(prompt).lower().strip()

    def _clean_loc_str(raw: str) -> str | None:
        s = re.sub(
            r"\b(?:today|tomorrow|right\s+now|now|this\s+weekend|weekend|this\s+week|weekly|7\s+days?|next\s+few\s+days|tonight|please|for\s+me)\b",
            "",
            raw,
            flags=re.IGNORECASE,
        ).strip(" ,.?!'")
        if s and s.lower() not in ["me", "here", "my area", "outside", "there"]:
            return s
        return None

    has_there = bool(re.search(r"\bthere\b", q_lower))

    # 1. Weekly / 7-day forecast request
    if re.search(r"\b(?:weekly|this\s+week|weekend|7\s+days?|next\s+few\s+days)\b", q_lower):
        loc = None
        loc_m = re.search(r"\b(?:in|for|at)\s+([a-zA-Z\s,]+?)[\.\?!]*$", q_lower)
        if loc_m:
            loc = _clean_loc_str(loc_m.group(1).strip())
        if not loc:
            for city_key in BUILT_IN_LOCATIONS:
                if re.search(rf"\b{re.escape(city_key)}\b", q_lower):
                    loc = city_key
                    break
        if not loc and has_there and context_city:
            loc = context_city
        target_loc = loc or default_city
        geo = geocode_location(target_loc)
        resolved_name = geo.get("name", target_loc) if geo else target_loc
        voice = get_weekly_forecast(location_query=target_loc)
        return {
            "action": "weather",
            "status": "success",
            "args": {"location": resolved_name},
            "location": resolved_name,
            "forecast_type": "weekly",
            "voice_response": voice,
            "isolated_route": True
        }

    # 2. Daily / current weather request
    loc_extracted = None
    loc_m = re.search(r"\b(?:in|for|at)\s+([a-zA-Z\s,]+?)[\.\?!]*$", q_lower)
    if loc_m:
        loc_extracted = _clean_loc_str(loc_m.group(1).strip())

    if not loc_extracted:
        for city_key in BUILT_IN_LOCATIONS:
            if re.search(rf"\b{re.escape(city_key)}\b", q_lower):
                loc_extracted = city_key
                break

    if not loc_extracted and has_there and context_city:
        loc_extracted = context_city

    target_loc = loc_extracted or default_city
    w_res = get_weather(location_query=target_loc, dry_run=dry_run)
    return {
        "action": "weather",
        "status": w_res.get("status", "success"),
        "args": {"location": w_res.get("location") or target_loc},
        "location": w_res.get("location"),
        "latitude": w_res.get("latitude"),
        "longitude": w_res.get("longitude"),
        "temperature_c": w_res.get("temperature_c"),
        "condition": w_res.get("condition"),
        "rain_chance": w_res.get("rain_chance"),
        "voice_response": w_res.get("voice_response"),
        "isolated_route": True
    }

