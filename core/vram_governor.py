import gc
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests

try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    psutil = None
    PSUTIL_AVAILABLE = False

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.telemetry import profiler


DEFAULT_GAMING_CONFIG: Dict[str, Any] = {
    "mode": "auto",  # "auto", "on", "off"
    "watched_processes": [
        "VALORANT-Win64-Shipping.exe",
        "VALORANT.exe",
    ],
    "pre_game_processes": [
        "RiotClientServices.exe",
    ],
    "cpu_model": "qwen3:1.7b",
    "cpu_model_keep_alive": "0s",
    "heavy_request_policy": "defer",
    "whisper_light_model": "small",
    "max_cpu_threads": 2,
    "allow_large_vram_bypass": False,
    "status_log_interval_sec": 30.0,
}

OLLAMA_PROCESS_NAMES: Set[str] = {
    "ollama.exe",
    "ollama app.exe",
    "ollama_llama_server.exe",
    "ollama",
    "llama-server",
    "llama-server.exe",
}

THREAD_ENV_KEYS = (
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)


def load_gaming_mode_config(project_root: str = PROJECT_ROOT) -> Dict[str, Any]:
    """Loads gaming_mode configuration from config.json with optional config.local.json overrides."""
    merged = dict(DEFAULT_GAMING_CONFIG)
    for fname in ("config.json", "config.local.json"):
        path = os.path.join(project_root, fname)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            gm = data.get("gaming_mode")
            if isinstance(gm, dict):
                merged.update(gm)
        except Exception as e:
            print(f"[VRAM Governor Config Warning] Could not read {fname}: {e}")
    return merged


def _safe_proc_exceptions() -> Tuple[type, ...]:
    base: List[type] = [PermissionError, OSError]
    if PSUTIL_AVAILABLE and psutil is not None:
        for attr in ("NoSuchProcess", "AccessDenied", "ZombieProcess"):
            exc = getattr(psutil, attr, None)
            if exc is not None:
                base.append(exc)
    return tuple(base)


class VRAMAutoGovernor:
    """
    VRAM Auto-Governor & 'Zero-Stutter Gaming Shield' (Phase 1 upgraded).
    Runs a 2.0-second background polling worker via psutil (zero hooks) checking for
    watched competitive game processes and pre-game launchers (e.g. RiotClientServices.exe).

    Pre-game launcher detected (no active game):
      - Unloads GPU Ollama models (keep_alive=0) to clear VRAM early without staying in light mode.

    Game detected (e.g. VALORANT-Win64-Shipping.exe or configured watch list):
      - Immediately notifies listeners (aborting in-flight GPU inference cleanly and switching
        STT/TTS to CPU light mode).
      - Unloads ALL Ollama models from VRAM (keep_alive=0 via /api/ps + /api/generate) unless
        opt-in config `allow_large_vram_bypass` is explicitly enabled.
      - Lowers process priority for Libra AND ollama.exe + runner processes to BELOW_NORMAL
        and caps CPU threads (default: 2).
      - Disables screen capture, GetAsyncKeyState polling, pyautogui, and uiautomation.

    When all game processes exit:
      - Restores normal process priority, CPU thread counts, and notifies listeners to
        restore GPU STT/TTS and warm up the primary Ollama model automatically.
    """

    TARGET_GAMES: Set[str] = {
        "valorant.exe",
        "valorant-win64-shipping.exe",
        "overwatch.exe",
        "overwatch 2.exe",
        "apex.exe",
        "r5apex.exe",
        "r5apex_dx12.exe",
        "start_protected_game.exe",
        "easyanticheat_eos.exe",
        "easyanticheat.exe",
        "cs2.exe",
        "csgo.exe",
        "league of legends.exe",
        "leagueclient.exe",
        "leagueclientux.exe",
        "dota2.exe",
        "dota.exe",
        "fortniteclient-win64-shipping.exe",
        "gta5.exe",
        "palworld-win64-shipping.exe",
        "genshinimpact.exe",
        "starrail.exe",
        "honkaistarrail.exe",
        "zenlesszonezero.exe",
        "robloxplayerbeta.exe",
        "minecraft.exe",
        "javaw.exe",
        "rainbowsix.exe",
        "r6.exe",
        "destiny2.exe",
        "warframe.x64.exe",
        "pubg.exe",
        "tslgame.exe",
        "helldivers2.exe",
        "eldenring.exe",
        "cyberpunk2077.exe",
    }

    PRE_GAME_PROCESSES: Set[str] = {
        "riotclientservices.exe",
    }

    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(VRAMAutoGovernor, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(
        self,
        ollama_url: str = "http://localhost:11434",
        poll_interval: float = 2.0,
        config_override: Optional[Dict[str, Any]] = None,
    ):
        if getattr(self, "_initialized", False):
            if config_override is not None:
                self.reload_config(config_override)
            return
        self.ollama_url = ollama_url.rstrip("/")
        self.poll_interval = poll_interval
        self.gaming_lite_mode = False
        self.pre_game_active = False
        self.override_mode = "auto"  # "auto", "on", "off"
        self.active_games: List[str] = []
        self.active_pre_games: List[str] = []
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._listeners: List[Callable[[str, Dict[str, Any]], None]] = []

        # Process priority & CPU thread restoration state
        self.current_priority_label: str = "NORMAL"
        self._saved_self_priority: Any = None
        self._saved_ollama_priorities: Dict[int, Any] = {}
        self._saved_torch_threads: Optional[int] = None
        self._saved_env_threads: Dict[str, Optional[str]] = {}
        self._limits_applied: bool = False
        self._last_status_log_ts: float = 0.0
        self._self_proc = psutil.Process(os.getpid()) if PSUTIL_AVAILABLE and psutil is not None else None
        if self._self_proc is not None:
            try:
                # Prime cpu_percent counter so subsequent reads are non-blocking
                self._self_proc.cpu_percent(interval=None)
            except Exception:
                pass

        self.config: Dict[str, Any] = {}
        self.watched_processes: Set[str] = set()
        self.explicit_watched_processes: Set[str] = set()
        self.pre_game_processes: Set[str] = set()
        self.cpu_model: str = DEFAULT_GAMING_CONFIG["cpu_model"]
        self.cpu_model_keep_alive: Any = DEFAULT_GAMING_CONFIG["cpu_model_keep_alive"]
        self.heavy_request_policy: str = DEFAULT_GAMING_CONFIG["heavy_request_policy"]
        self.whisper_light_model: str = DEFAULT_GAMING_CONFIG["whisper_light_model"]
        self.max_cpu_threads: int = int(DEFAULT_GAMING_CONFIG["max_cpu_threads"])
        self.allow_large_vram_bypass: bool = bool(DEFAULT_GAMING_CONFIG["allow_large_vram_bypass"])
        self.status_log_interval_sec: float = float(DEFAULT_GAMING_CONFIG["status_log_interval_sec"])

        self.reload_config(config_override)
        self._initialized = True

    def reload_config(self, config_override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Loads or refreshes gaming_mode settings from config.json + optional override dict."""
        cfg = load_gaming_mode_config()
        if isinstance(config_override, dict):
            cfg.update(config_override)

        with self._lock:
            self.config = cfg
            mode = str(cfg.get("mode", "auto")).lower().strip()
            if mode in ("auto", "on", "off"):
                self.override_mode = mode

            explicit_watched = {
                str(p).lower().strip()
                for p in (cfg.get("watched_processes") or [])
                if str(p).strip()
            }
            self.explicit_watched_processes = explicit_watched
            self.watched_processes = set(self.TARGET_GAMES) | explicit_watched

            pre_games = {
                str(p).lower().strip()
                for p in (cfg.get("pre_game_processes") or [])
                if str(p).strip()
            }
            self.pre_game_processes = set(self.PRE_GAME_PROCESSES) | pre_games
            # Never treat a configured pre-game process as a full game trigger unless explicitly in watched_processes
            self.watched_processes -= (self.pre_game_processes - explicit_watched)

            self.cpu_model = str(cfg.get("cpu_model", "qwen3:1.7b")).strip() or "qwen3:1.7b"
            self.cpu_model_keep_alive = cfg.get("cpu_model_keep_alive", "0s")
            self.heavy_request_policy = str(cfg.get("heavy_request_policy", "defer")).lower().strip()
            self.whisper_light_model = str(cfg.get("whisper_light_model", "small")).strip() or "small"
            try:
                self.max_cpu_threads = max(1, int(cfg.get("max_cpu_threads", 2)))
            except (TypeError, ValueError):
                self.max_cpu_threads = 2
            self.allow_large_vram_bypass = bool(cfg.get("allow_large_vram_bypass", False))
            try:
                self.status_log_interval_sec = max(5.0, float(cfg.get("status_log_interval_sec", 30.0)))
            except (TypeError, ValueError):
                self.status_log_interval_sec = 30.0

            if self.override_mode == "on":
                self.gaming_lite_mode = True
                if not self.active_games:
                    self.active_games = ["manual_game_mode"]
            elif self.override_mode == "off":
                self.gaming_lite_mode = False
                self.pre_game_active = False
                self.active_games = []
                self.active_pre_games = []

        return dict(self.config)

    def register_listener(self, callback: Callable[[str, Dict[str, Any]], None]):
        """Registers a transition listener invoked with (event_name, context_dict)."""
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def unregister_listener(self, callback: Callable[[str, Dict[str, Any]], None]):
        """Removes a previously registered transition listener."""
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def _notify_listeners(self, event: str, payload: Optional[Dict[str, Any]] = None):
        with self._lock:
            listeners = list(self._listeners)
        ctx = dict(payload or {})
        for cb in listeners:
            try:
                cb(event, ctx)
            except Exception as e:
                print(f"[VRAM Governor Listener Warning] ({event}): {e}")

    def start(self):
        """Starts the background 2.0s polling daemon."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True, name="VRAMGovernorWorker")
        self._thread.start()
        print(
            f"[VRAM Governor] Zero-Stutter Gaming Shield active "
            f"(poll={self.poll_interval}s, mode={self.override_mode}, max_cpu_threads={self.max_cpu_threads})."
        )

    def stop(self):
        """Stops the monitoring loop."""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def release_ephemeral_model(self, model_name: str, dry_run: bool = False) -> bool:
        """Immediately unloads model from VRAM by setting keep_alive: 0."""
        if dry_run:
            return True
        try:
            resp = requests.post(
                f"{self.ollama_url}/api/generate",
                json={"model": model_name, "keep_alive": 0},
                timeout=3.0,
            )
            return resp.status_code == 200
        except Exception as e:
            print(f"[VRAM Governor Evict Notice]: {e}")
            return False

    def get_keep_alive(self, model_name: str, purpose: str = "chat") -> Any:
        """
        Dynamic VRAM Keep-Alive Management:
        - In Gaming Light Mode or Pre-Game: ALWAYS return 0 / '0s' (never keep models resident).
        - Pass '15m' for primary conversational model (qwen3:8b) in normal mode.
        - Pass '0s' for ephemeral routing/classification queries or secondary models.
        """
        if self.is_gaming_lite_mode() or self.pre_game_active:
            return self.cpu_model_keep_alive
        clean_model = (model_name or "").lower().strip()
        clean_purpose = (purpose or "").lower().strip()
        if clean_purpose in ("routing", "classification", "ephemeral", "router", "classify"):
            return "0s"
        if any(sec in clean_model for sec in ["coder", "vl", "router"]):
            return "0s"
        if "qwen3:8b" in clean_model or clean_purpose == "chat":
            return "15m"
        return "0s"

    def is_gaming_lite_mode(self) -> bool:
        """Returns True if Gaming Lite Mode is currently active."""
        with self._lock:
            if getattr(self, "override_mode", "auto") == "off":
                return False
            if getattr(self, "override_mode", "auto") == "on":
                return True
            return self.gaming_lite_mode

    def is_pre_game_mode(self) -> bool:
        """Returns True when a pre-game launcher (e.g. RiotClientServices.exe) is active with no game running."""
        with self._lock:
            if self.is_gaming_lite_mode():
                return False
            return bool(self.pre_game_active)

    def get_mode_name(self) -> str:
        """Returns current mode label: GAMING_LIGHT, PRE_GAME, or NORMAL."""
        if self.is_gaming_lite_mode():
            return "GAMING_LIGHT"
        if self.is_pre_game_mode():
            return "PRE_GAME"
        return "NORMAL"

    def set_override_mode(self, mode: str, dry_run: bool = False):
        """Manually controls Gaming Shield mode: 'auto', 'on', or 'off'."""
        clean_mode = (mode or "auto").lower().strip()
        if clean_mode not in ("auto", "on", "off"):
            clean_mode = "auto"

        event_to_fire: Optional[str] = None
        event_payload: Dict[str, Any] = {}

        with self._lock:
            was_gaming = self.is_gaming_lite_mode()
            self.override_mode = clean_mode
            if clean_mode == "off":
                self.gaming_lite_mode = False
                self.pre_game_active = False
                self.active_games = []
                self.active_pre_games = []
                self._restore_normal_process_limits(dry_run=dry_run)
                if was_gaming:
                    event_to_fire = "exit_gaming"
                    event_payload = {"reason": "manual_off"}
                self.warmup_models_after_gaming(dry_run=dry_run)
            elif clean_mode == "on":
                self.gaming_lite_mode = True
                self.pre_game_active = False
                self.active_games = ["manual_game_mode"]
                event_to_fire = "enter_gaming"
                event_payload = {"games": list(self.active_games), "reason": "manual_on"}
            else:
                # 'auto': evaluate immediately on next step_cycle or right now
                if was_gaming:
                    self.gaming_lite_mode = False
                    self.active_games = []
                    self._restore_normal_process_limits(dry_run=dry_run)
                    event_to_fire = "exit_gaming"
                    event_payload = {"reason": "manual_auto"}

        # Notify listeners outside lock to avoid deadlocks with LLM/STT/TTS locks
        if event_to_fire == "enter_gaming":
            self._notify_listeners("enter_gaming", event_payload)
            self.flush_vram_for_gaming(dry_run=dry_run)
            self._apply_gaming_process_limits(dry_run=dry_run)
            self.log_status_line(force=True)
        elif event_to_fire == "exit_gaming":
            self._notify_listeners("exit_gaming", event_payload)
            self.log_status_line(force=True)

    def _scan_processes(self) -> Tuple[List[str], List[str]]:
        """
        Safely enumerates running processes via psutil (no hooks) and returns
        (active_games, active_pre_games). All psutil attribute calls are wrapped
        in try/except to tolerate anti-cheat AccessDenied cleanly.
        """
        if not PSUTIL_AVAILABLE or psutil is None:
            return [], []

        proc_excs = _safe_proc_exceptions()
        found_games: List[str] = []
        found_pre_games: List[str] = []
        crash_handlers: Set[str] = set()

        try:
            procs = list(psutil.process_iter(["pid", "name"]))
        except Exception as e:
            print(f"[VRAM Governor Scan Warning]: {e}")
            return [], []

        for proc in procs:
            try:
                cname = (proc.info.get("name") or "").lower().strip()
                if "crashhandler" in cname or "werfault" in cname:
                    crash_handlers.add(cname)
            except proc_excs:
                continue
            except Exception:
                continue

        with self._lock:
            watched = set(self.watched_processes)
            explicit_watched = set(self.explicit_watched_processes)
            pre_games = set(self.pre_game_processes)

        for proc in procs:
            try:
                pname = (proc.info.get("name") or "").lower().strip()
            except proc_excs:
                continue
            except Exception:
                continue

            if not pname:
                continue

            if pname in pre_games and pname not in explicit_watched:
                found_pre_games.append(pname)
                continue

            if pname in watched:
                # Ignore crashed lingering processes when their crash handler is present
                if "roblox" in pname and any("robloxcrash" in c for c in crash_handlers):
                    continue
                if any("crash" in c for c in crash_handlers) and pname.startswith(("palworld", "r5apex", "overwatch")):
                    continue

                # Explicit watch-list entries (e.g. VALORANT-Win64-Shipping.exe, VALORANT.exe)
                # always trigger immediately even if Vanguard denies memory_info().
                if pname not in explicit_watched:
                    try:
                        mem_info = proc.memory_info()
                        if mem_info and getattr(mem_info, "rss", 0) < 150 * 1024 * 1024:
                            continue
                    except proc_excs:
                        # Protected anti-cheat process denied memory_info -> treat as live game!
                        pass
                    except Exception:
                        pass

                found_games.append(pname)

        return sorted(set(found_games)), sorted(set(found_pre_games))

    def check_running_games(self) -> List[str]:
        """Scans system processes for target games, honoring override_mode."""
        if getattr(self, "override_mode", "auto") == "off":
            return []
        if getattr(self, "override_mode", "auto") == "on":
            return ["manual_game_mode"]
        if not PSUTIL_AVAILABLE:
            return []
        games, _ = self._scan_processes()
        return games

    def check_pre_game_processes(self) -> List[str]:
        """Scans system processes for pre-game launchers (e.g. RiotClientServices.exe)."""
        if getattr(self, "override_mode", "auto") != "auto" or not PSUTIL_AVAILABLE:
            return []
        _, pre_games = self._scan_processes()
        return pre_games

    def _get_loaded_ollama_models(self) -> List[str]:
        """Queries Ollama /api/ps for all models currently loaded in memory/VRAM."""
        loaded: List[str] = []
        try:
            resp = requests.get(f"{self.ollama_url}/api/ps", timeout=2.0)
            if resp.status_code == 200:
                for m in resp.json().get("models", []) or []:
                    name = (m.get("name") or m.get("model") or "").strip()
                    if name:
                        loaded.append(name)
        except Exception:
            pass
        return loaded

    def flush_vram_for_gaming(self, dry_run: bool = False) -> Dict[str, Any]:
        """
        Immediately flushes Ollama models from GPU VRAM (keep_alive: 0) and clears
        PyTorch CUDA cache. By default unloads ALL models (including qwen3:8b and
        nomic-embed-text). Only skips unloading qwen3:8b if opt-in config
        `allow_large_vram_bypass` is explicitly True and GPU VRAM >= 11.5 GB.
        """
        results: Dict[str, Any] = {}
        bypass_8b = False
        if self.allow_large_vram_bypass:
            try:
                import torch
                if torch.cuda.is_available():
                    total_gb = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
                    if total_gb >= 11.5:
                        bypass_8b = True
            except Exception:
                pass

        known_models = [
            "qwen3:8b",
            "qwen3:14b",
            "qwen2.5vl:7b",
            "qwen2.5-coder:7b",
            "nomic-embed-text",
        ]
        if not dry_run:
            loaded_now = self._get_loaded_ollama_models()
        else:
            loaded_now = []

        models_to_flush: List[str] = []
        for m in loaded_now + known_models:
            if m and m not in models_to_flush:
                models_to_flush.append(m)

        if bypass_8b:
            models_to_flush = [m for m in models_to_flush if not m.lower().startswith("qwen3:8b")]
            if not dry_run:
                try:
                    requests.post(
                        f"{self.ollama_url}/api/generate",
                        json={"model": "qwen3:8b", "keep_alive": "24h"},
                        timeout=2.0,
                    )
                except Exception:
                    pass

        for m in models_to_flush:
            if dry_run:
                results[m] = "dry_run_flushed"
                continue
            try:
                resp = requests.post(
                    f"{self.ollama_url}/api/generate",
                    json={"model": m, "keep_alive": 0},
                    timeout=3.0,
                )
                results[m] = "flushed" if resp.status_code == 200 else f"failed_{resp.status_code}"
            except Exception as e:
                results[m] = f"error_{e}"

        # Release any cached PyTorch CUDA allocations owned by Libra
        if not dry_run:
            try:
                gc.collect()
                if "torch" in sys.modules:
                    import torch
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
            except Exception:
                pass

        print(f"[VRAM Governor] Unloaded models from VRAM (keep_alive=0): {models_to_flush}")
        return results

    def _find_ollama_processes(self) -> List[Any]:
        """Finds ollama.exe and its spawned runner processes safely via psutil."""
        if not PSUTIL_AVAILABLE or psutil is None:
            return []
        proc_excs = _safe_proc_exceptions()
        matched: List[Any] = []
        ollama_pids: Set[int] = set()
        candidates: List[Tuple[Any, int, str, Optional[int]]] = []

        try:
            for proc in psutil.process_iter(["pid", "name", "ppid"]):
                try:
                    pid = proc.info.get("pid")
                    name = (proc.info.get("name") or "").lower().strip()
                    ppid = proc.info.get("ppid")
                    candidates.append((proc, pid, name, ppid))
                    if name in OLLAMA_PROCESS_NAMES or name.startswith("ollama"):
                        ollama_pids.add(pid)
                except proc_excs:
                    continue
                except Exception:
                    continue
        except Exception:
            return []

        seen_pids: Set[int] = set()
        for proc, pid, name, ppid in candidates:
            if pid in seen_pids:
                continue
            is_ollama_or_runner = (
                pid in ollama_pids
                or (ppid is not None and ppid in ollama_pids)
                or name in OLLAMA_PROCESS_NAMES
                or "ollama_llama_server" in name
            )
            if is_ollama_or_runner:
                seen_pids.add(pid)
                matched.append(proc)
        return matched

    @staticmethod
    def _below_normal_priority() -> Any:
        if sys.platform == "win32" and PSUTIL_AVAILABLE and psutil is not None:
            return getattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
        return 10

    @staticmethod
    def _normal_priority() -> Any:
        if sys.platform == "win32" and PSUTIL_AVAILABLE and psutil is not None:
            return getattr(psutil, "NORMAL_PRIORITY_CLASS", 0x00000020)
        return 0

    def _apply_gaming_process_limits(self, dry_run: bool = False) -> Dict[str, Any]:
        """
        Lowers priority of Libra + ollama.exe + Ollama runner processes to BELOW_NORMAL
        and caps CPU threads to `self.max_cpu_threads` (default: 2).
        """
        summary: Dict[str, Any] = {
            "priority": "BELOW_NORMAL",
            "max_cpu_threads": self.max_cpu_threads,
            "ollama_pids_lowered": [],
            "dry_run": dry_run,
        }
        proc_excs = _safe_proc_exceptions()
        target_prio = self._below_normal_priority()

        with self._lock:
            self.current_priority_label = "BELOW_NORMAL"
            self._limits_applied = True

        if dry_run:
            return summary

        # 1. Lower Libra's own process priority
        if PSUTIL_AVAILABLE and psutil is not None:
            try:
                me = self._self_proc or psutil.Process(os.getpid())
                if self._saved_self_priority is None:
                    self._saved_self_priority = me.nice()
                me.nice(target_prio)
            except proc_excs as e:
                print(f"[VRAM Governor Priority Notice] Could not lower Libra priority: {e}")
            except Exception as e:
                print(f"[VRAM Governor Priority Notice] Could not lower Libra priority: {e}")

            # 2. Lower ollama.exe and runner processes
            for proc in self._find_ollama_processes():
                try:
                    pid = proc.pid
                    if pid not in self._saved_ollama_priorities:
                        self._saved_ollama_priorities[pid] = proc.nice()
                    proc.nice(target_prio)
                    summary["ollama_pids_lowered"].append(pid)
                except proc_excs:
                    continue
                except Exception:
                    continue

        # 3. Cap CPU threads (PyTorch + OpenMP/MKL env)
        try:
            for key in THREAD_ENV_KEYS:
                if key not in self._saved_env_threads:
                    self._saved_env_threads[key] = os.environ.get(key)
                os.environ[key] = str(self.max_cpu_threads)
            if "torch" in sys.modules:
                import torch
                if self._saved_torch_threads is None:
                    self._saved_torch_threads = torch.get_num_threads()
                torch.set_num_threads(self.max_cpu_threads)
        except Exception as e:
            print(f"[VRAM Governor Thread Cap Notice]: {e}")

        return summary

    def _restore_normal_process_limits(self, dry_run: bool = False) -> Dict[str, Any]:
        """Restores normal process priority for Libra + Ollama runners and restores CPU threads."""
        summary: Dict[str, Any] = {
            "priority": "NORMAL",
            "ollama_pids_restored": [],
            "dry_run": dry_run,
        }
        proc_excs = _safe_proc_exceptions()
        normal_prio = self._normal_priority()

        with self._lock:
            self.current_priority_label = "NORMAL"
            self._limits_applied = False

        if dry_run:
            self._saved_ollama_priorities.clear()
            self._saved_self_priority = None
            return summary

        if PSUTIL_AVAILABLE and psutil is not None:
            # 1. Restore Libra's priority
            try:
                me = self._self_proc or psutil.Process(os.getpid())
                restore_val = self._saved_self_priority if self._saved_self_priority is not None else normal_prio
                me.nice(restore_val)
            except proc_excs:
                pass
            except Exception:
                pass
            finally:
                self._saved_self_priority = None

            # 2. Restore saved Ollama & runner priorities (plus any newly spawned runners still lowered)
            restored_pids: Set[int] = set()
            for pid, orig_prio in list(self._saved_ollama_priorities.items()):
                try:
                    p = psutil.Process(pid)
                    p.nice(orig_prio if orig_prio is not None else normal_prio)
                    restored_pids.add(pid)
                except proc_excs:
                    continue
                except Exception:
                    continue
            self._saved_ollama_priorities.clear()

            for proc in self._find_ollama_processes():
                try:
                    if proc.pid in restored_pids:
                        continue
                    if proc.nice() == self._below_normal_priority():
                        proc.nice(normal_prio)
                        restored_pids.add(proc.pid)
                except proc_excs:
                    continue
                except Exception:
                    continue
            summary["ollama_pids_restored"] = sorted(restored_pids)

        # 3. Restore CPU threads
        try:
            for key, prev_val in list(self._saved_env_threads.items()):
                if prev_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev_val
            self._saved_env_threads.clear()
            if self._saved_torch_threads is not None and "torch" in sys.modules:
                import torch
                torch.set_num_threads(self._saved_torch_threads)
            self._saved_torch_threads = None
        except Exception as e:
            print(f"[VRAM Governor Thread Restore Notice]: {e}")

        return summary

    def warmup_models_after_gaming(self, dry_run: bool = False):
        """Asynchronously warms up qwen3:8b back into GPU VRAM after gaming ends."""
        def _warm():
            if dry_run:
                return
            try:
                if self.is_gaming_lite_mode() or self.pre_game_active:
                    return
                requests.post(
                    f"{self.ollama_url}/api/generate",
                    json={"model": "qwen3:8b", "keep_alive": "15m"},
                    timeout=10.0,
                )
                print("[VRAM Governor] GAMING_LITE_MODE DEACTIVATED: Restored qwen3:8b into VRAM.")
            except Exception as e:
                print(f"[VRAM Governor Warmup Warning]: {e}")

        if dry_run:
            return
        threading.Thread(target=_warm, daemon=True).start()

    def get_gpu_vram_usage_mb(self) -> Dict[str, float]:
        """
        Measures Libra's own GPU VRAM usage and Ollama's GPU VRAM usage (MB)
        via nvidia-smi compute-apps and Ollama /api/ps.
        """
        libra_mb = 0.0
        ollama_mb = 0.0
        my_pid = os.getpid()

        # 1. Per-process VRAM via nvidia-smi
        try:
            extra_flags: Dict[str, Any] = {}
            if sys.platform == "win32":
                extra_flags["creationflags"] = subprocess.CREATE_NO_WINDOW
            res = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-compute-apps=pid,process_name,used_memory",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=2.0,
                shell=False,
                **extra_flags,
            )
            if res.returncode == 0 and res.stdout.strip():
                for line in res.stdout.strip().splitlines():
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) < 3:
                        continue
                    try:
                        pid = int(parts[0])
                        pname = parts[1].lower()
                        mem_mb = float(parts[2])
                    except ValueError:
                        continue
                    if pid == my_pid:
                        libra_mb += mem_mb
                    elif "ollama" in pname or "llama" in pname:
                        ollama_mb += mem_mb
        except Exception:
            pass

        # 2. Fallback / cross-check Ollama VRAM from /api/ps
        if ollama_mb == 0.0:
            try:
                resp = requests.get(f"{self.ollama_url}/api/ps", timeout=1.5)
                if resp.status_code == 200:
                    total_bytes = 0
                    for m in resp.json().get("models", []) or []:
                        total_bytes += int(m.get("size_vram", 0) or 0)
                    ollama_mb = round(total_bytes / (1024 * 1024), 1)
            except Exception:
                pass

        return {
            "libra_vram_mb": round(libra_mb, 1),
            "ollama_vram_mb": round(ollama_mb, 1),
        }

    def get_status_snapshot(self, query_gpu: bool = True) -> Dict[str, Any]:
        """Returns structured mode + Libra CPU/RAM/VRAM + Ollama VRAM telemetry."""
        cpu_pct = 0.0
        ram_mb = 0.0
        if PSUTIL_AVAILABLE and psutil is not None:
            try:
                me = self._self_proc or psutil.Process(os.getpid())
                cpu_pct = round(float(me.cpu_percent(interval=None)), 1)
                ram_mb = round(float(me.memory_info().rss) / (1024 * 1024), 1)
            except Exception:
                pass

        vram = self.get_gpu_vram_usage_mb() if query_gpu else {"libra_vram_mb": 0.0, "ollama_vram_mb": 0.0}

        with self._lock:
            mode = self.get_mode_name()
            trigger_list = self.active_games if mode == "GAMING_LIGHT" else (
                self.active_pre_games if mode == "PRE_GAME" else []
            )
            snapshot = {
                "mode": mode,
                "gaming_lite_mode": self.is_gaming_lite_mode(),
                "pre_game_active": self.is_pre_game_mode(),
                "override_mode": self.override_mode,
                "active_games": list(self.active_games),
                "active_pre_games": list(self.active_pre_games),
                "trigger": ", ".join(trigger_list) if trigger_list else "none",
                "priority": self.current_priority_label,
                "max_cpu_threads": self.max_cpu_threads,
                "cpu_model": self.cpu_model,
                "libra_cpu_percent": cpu_pct,
                "libra_ram_mb": ram_mb,
                "libra_vram_mb": vram["libra_vram_mb"],
                "ollama_vram_mb": vram["ollama_vram_mb"],
            }
        snapshot["status_line"] = self.format_status_line(snapshot)
        return snapshot

    @staticmethod
    def format_status_line(snapshot: Dict[str, Any]) -> str:
        """Formats a compact, human-readable status line for logs and UI."""
        return (
            f"[Libra Status] Mode: {snapshot['mode']} (trigger={snapshot['trigger']}) | "
            f"Priority: {snapshot['priority']} | Threads: {snapshot['max_cpu_threads']} | "
            f"Libra CPU: {snapshot['libra_cpu_percent']}% | "
            f"Libra VRAM: {snapshot['libra_vram_mb']} MB | "
            f"Ollama VRAM: {snapshot['ollama_vram_mb']} MB"
        )

    def log_status_line(self, force: bool = False, query_gpu: bool = True) -> Optional[str]:
        """Prints the current status line on transitions or every status_log_interval_sec."""
        now = time.time()
        if not force and (now - self._last_status_log_ts) < self.status_log_interval_sec:
            return None
        self._last_status_log_ts = now
        snap = self.get_status_snapshot(query_gpu=query_gpu)
        line = snap["status_line"]
        print(line)
        return line

    @property
    def gaming_mode(self) -> bool:
        return self.is_gaming_lite_mode()

    def step_cycle(self, dry_run: bool = False):
        """Executes a single synchronous evaluation pass of the governor."""
        if getattr(self, "override_mode", "auto") == "off":
            return
        if getattr(self, "override_mode", "auto") == "on":
            with self._lock:
                needs_apply = not self._limits_applied
            if needs_apply:
                self.flush_vram_for_gaming(dry_run=dry_run)
                self._apply_gaming_process_limits(dry_run=dry_run)
            return

        games, pre_games = self._scan_processes()
        event_to_fire: Optional[str] = None
        event_payload: Dict[str, Any] = {}
        should_flush = False
        should_apply_limits = False
        should_restore_limits = False
        should_warmup = False

        with self._lock:
            if games:
                self.active_games = games
                self.active_pre_games = pre_games
                if not self.gaming_lite_mode:
                    self.gaming_lite_mode = True
                    self.pre_game_active = False
                    event_to_fire = "enter_gaming"
                    event_payload = {"games": list(games), "reason": "process_detected"}
                    should_flush = True
                    should_apply_limits = True
            else:
                if self.gaming_lite_mode:
                    self.gaming_lite_mode = False
                    self.active_games = []
                    event_to_fire = "exit_gaming"
                    event_payload = {"reason": "game_exited"}
                    should_restore_limits = True
                    # Only warm up immediately if no pre-game launcher is still open
                    should_warmup = not bool(pre_games)

                if pre_games:
                    self.active_pre_games = pre_games
                    if not self.pre_game_active:
                        self.pre_game_active = True
                        if event_to_fire is None:
                            event_to_fire = "enter_pre_game"
                            event_payload = {"pre_games": list(pre_games)}
                        should_flush = True
                elif self.pre_game_active:
                    self.pre_game_active = False
                    self.active_pre_games = []
                    if event_to_fire is None:
                        event_to_fire = "exit_pre_game"
                        event_payload = {"reason": "pre_game_exited"}

        # Execute side effects & listener callbacks outside lock
        if event_to_fire == "enter_gaming":
            # Notify listeners FIRST so in-flight GPU inference aborts immediately
            self._notify_listeners("enter_gaming", event_payload)
        if should_flush:
            self.flush_vram_for_gaming(dry_run=dry_run)
        if should_apply_limits:
            self._apply_gaming_process_limits(dry_run=dry_run)
        if should_restore_limits:
            self._restore_normal_process_limits(dry_run=dry_run)
        if event_to_fire in ("exit_gaming", "enter_pre_game", "exit_pre_game"):
            self._notify_listeners(event_to_fire, event_payload)
        if should_warmup:
            self.warmup_models_after_gaming(dry_run=dry_run)

        if event_to_fire is not None:
            self.log_status_line(force=True, query_gpu=not dry_run)

    def _monitor_loop(self):
        while self._running:
            try:
                self.step_cycle()
                self.log_status_line(force=False, query_gpu=True)
            except Exception as e:
                print(f"[VRAM Governor Loop Error]: {e}")

            time.sleep(self.poll_interval)


# Global singleton accessor
def get_vram_governor() -> VRAMAutoGovernor:
    return VRAMAutoGovernor()