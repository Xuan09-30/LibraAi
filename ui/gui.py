"""
Project Libra — Primary Main PC Desktop Workstation GUI (v12.0.0)
Identity: Obsidian Linen & Warm Brass (Dark) · Alabaster Folio & Deep Ink (Light)

Architecture:
  - Left Navigation Rail + 6 Modular Editorial Views:
      1. Assistant      (Multi-session Markdown chat, Thinking Trace, WebGL / Native Brass Orb)
      2. Ubuntu Live    (EXCLUSIVE Owner-Only Desktop viewer + Guided Setup + AI Offload Queue)
      3. Daily Briefing (Single unified daily briefing card — non-blocking, cached daily)
      4. Memory Vault   (Host-only personal notes & preferences, excluding guest namespaces)
      5. Web Portal     (Manage optional friend-facing Web Companion, invites & feedback)
      6. Settings       (Appearance, Profile/City, Gaming Shield, One-Time Google OAuth, GitHub)
  - All 13 F13 runtime stability fixes applied while preserving 100% of Contract #6 symbols.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import html
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import warnings
import wave
from typing import Any, Dict, Optional, Sequence

import psutil

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
try:
    os.chdir(PROJECT_ROOT)
except Exception:
    pass
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.command_normalizer import match_open_app_command, resolve_app_target, strip_command_prefixes
from core.config_manager import load_section, save_local_config_section
from core.version import LIBRA_VERSION, get_client_build_string, get_full_version_string
from ui.tokens import FONT_DISPLAY, STATUS_THEMES, get_palette, get_shared_qss

from logging.handlers import RotatingFileHandler

log_dir = os.path.join(PROJECT_ROOT, "logs")
os.makedirs(log_dir, exist_ok=True)


class RotatingRuntimeLogStream:
    """Thread-safe stream adapter backed by RotatingFileHandler for libra_runtime.log."""

    def __init__(self, log_path: str, max_bytes: int = 5 * 1024 * 1024, backup_count: int = 3):
        self.handler = RotatingFileHandler(
            log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            delay=False,
        )
        self._lock = threading.Lock()
        self._buf = ""

    def write(self, data: str) -> int:
        if not data:
            return 0
        with self._lock:
            self._buf += data
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                self._emit_line(line)
        return len(data)

    def _emit_line(self, line: str) -> None:
        try:
            record = logging.LogRecord(
                name="libra.runtime",
                level=logging.INFO,
                pathname="",
                lineno=0,
                msg=line,
                args=(),
                exc_info=None,
            )
            self.handler.emit(record)
        except Exception:
            pass

    def flush(self) -> None:
        with self._lock:
            if self._buf:
                self._emit_line(self._buf)
                self._buf = ""
            try:
                self.handler.flush()
            except Exception:
                pass

    def close(self) -> None:
        self.flush()
        try:
            self.handler.close()
        except Exception:
            pass


import logging
_runtime_log = RotatingRuntimeLogStream(
    os.path.join(log_dir, "libra_runtime.log"),
    max_bytes=5 * 1024 * 1024,
    backup_count=3,
)


class StreamTee:
    def __init__(self, primary, file_stream):
        self.primary = primary
        self.file_stream = file_stream

    def write(self, data):
        try:
            if self.primary:
                self.primary.write(data)
                self.primary.flush()
        except Exception:
            pass
        try:
            self.file_stream.write(data)
            self.file_stream.flush()
        except Exception:
            pass

    def flush(self):
        try:
            if self.primary:
                self.primary.flush()
        except Exception:
            pass
        try:
            self.file_stream.flush()
        except Exception:
            pass


if not ("pytest" in sys.modules or os.environ.get("LIBRA_TEST_MODE") == "1"):
    sys.stdout = StreamTee(sys.stdout, _runtime_log)
    sys.stderr = StreamTee(sys.stderr, _runtime_log)


def _handle_uncaught_exception(exc_type, exc_value, exc_traceback):
    import traceback

    err_text = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    print(f"\n[CRITICAL UNCAUGHT EXCEPTION {time.strftime('%Y-%m-%d %H:%M:%S')}]:\n{err_text}", file=sys.stderr)
    try:
        _runtime_log.flush()
    except Exception:
        pass
    sys.__excepthook__(exc_type, exc_value, exc_traceback)


sys.excepthook = _handle_uncaught_exception

# GPU Angle / D3D11 Context Reset Resilience for QtWebEngine / WebGL Orb (Windows)
if sys.platform == "win32":
    os.environ.setdefault(
        "QTWEBENGINE_CHROMIUM_FLAGS",
        "--disable-gpu-watchdog --enable-webgl --ignore-gpu-blocklist "
        "--enable-gpu-rasterization --disable-direct-composition --use-angle=d3d11",
    )

# =====================================================================
# ATOMIC WINDOWS SINGLE-INSTANCE GUARD (STRICTLY WIN32-GUARDED)
# =====================================================================
SINGLETON_MUTEX_NAME = "Global\\LibraAi_GUI_Singleton"
_singleton_mutex_handle = None
_held_mutex_names = set()


def _should_fast_path_open_app(text: str, known_apps: Any) -> Optional[str]:
    # fast path: anchored start-of-command only; see core/command_normalizer.py
    target = match_open_app_command(text)
    if not target:
        return None
    return resolve_app_target(target, known_apps)


def acquire_single_instance(name: str = SINGLETON_MUTEX_NAME) -> bool:
    global _singleton_mutex_handle, _held_mutex_names
    if sys.platform != "win32":
        return True

    if name in _held_mutex_names:
        return True

    ERROR_ALREADY_EXISTS = 183
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE

    handle = kernel32.CreateMutexW(None, False, name)
    last_err = kernel32.GetLastError()
    if last_err == ERROR_ALREADY_EXISTS:
        if handle:
            kernel32.CloseHandle(handle)
        return False
    if not handle:
        return False

    _singleton_mutex_handle = handle
    _held_mutex_names.add(name)
    return True


SILENT_START_FLAGS = frozenset({"--restarted-silent", "--hidden", "--minimized", "--background"})


def resolve_windows_pythonw(
    project_root: str = PROJECT_ROOT,
    current_executable: Optional[str] = None,
    platform: Optional[str] = None,
) -> str:
    """Resolves `venv\\Scripts\\pythonw.exe` on Windows so restarts never flash a console window."""
    plat = platform or sys.platform
    exe = current_executable or sys.executable
    if plat == "win32":
        venv_pythonw = os.path.join(project_root, "venv", "Scripts", "pythonw.exe")
        if os.path.isfile(venv_pythonw):
            return venv_pythonw
        if exe:
            sibling_pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
            if os.path.isfile(sibling_pythonw):
                return sibling_pythonw
    return exe


def get_detached_relaunch_popen_kwargs(
    project_root: str = PROJECT_ROOT,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Returns detached, zero-CMD `subprocess.Popen` kwargs so the restarted child survives parent exit."""
    plat = platform or sys.platform
    popen_kwargs: Dict[str, Any] = {
        "cwd": project_root,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if plat == "win32":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        detached_process = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_process_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = create_no_window | detached_process | new_process_group
    return popen_kwargs


def should_start_silent(argv: Sequence[str]) -> bool:
    """Returns True when startup flags request silent/tray/background launch without stealing focus."""
    return any(arg in SILENT_START_FLAGS for arg in argv)


def parse_wait_pid(argv: Sequence[str]) -> Optional[int]:
    """Parses `--wait-pid <pid>` or `--wait-pid=<pid>` from CLI arguments."""
    args = list(argv)
    for idx, arg in enumerate(args):
        if arg.startswith("--wait-pid="):
            raw = arg.split("=", 1)[1].strip()
            try:
                pid = int(raw)
                return pid if pid > 0 else None
            except ValueError:
                return None
        if arg == "--wait-pid" and idx + 1 < len(args):
            try:
                pid = int(args[idx + 1].strip())
                return pid if pid > 0 else None
            except ValueError:
                return None
    return None


def build_relaunch_command(
    *,
    project_root: str = PROJECT_ROOT,
    argv: Optional[Sequence[str]] = None,
    current_pid: Optional[int] = None,
    reload_count: int = 1,
    trigger_filename: str = "source code",
    reload_time_str: str = "",
    silent: bool = False,
    current_executable: Optional[str] = None,
    platform: Optional[str] = None,
) -> list[str]:
    """Constructs the clean relaunch argv with `pythonw.exe`, `--wait-pid`, and optional `--restarted-silent`."""
    python_exe = resolve_windows_pythonw(
        project_root=project_root,
        current_executable=current_executable,
        platform=platform,
    )
    main_script = os.path.join(project_root, "ui", "gui.py")
    cmd = [python_exe, main_script]

    raw_args = list(argv[1:]) if argv is not None else list(sys.argv[1:])
    skip_next = False
    for arg in raw_args:
        if skip_next:
            skip_next = False
            continue
        if arg == "--wait-pid":
            skip_next = True
            continue
        if (
            arg in SILENT_START_FLAGS
            or arg.startswith("--wait-pid=")
            or arg.startswith("--reload-")
            or arg.startswith("--reloaded-")
        ):
            continue
        cmd.append(arg)

    if silent:
        cmd.append("--restarted-silent")

    wait_pid = int(current_pid if current_pid is not None else os.getpid())
    cmd.extend(["--wait-pid", str(wait_pid)])
    cmd.extend([
        f"--reload-count={int(reload_count)}",
        f"--reloaded-from={trigger_filename}",
        f"--reloaded-at={reload_time_str or time.strftime('%H:%M:%S')}",
    ])
    return cmd


def wait_for_pid_exit(
    pid: Optional[int],
    timeout_sec: float = 5.0,
    poll_interval: float = 0.1,
    pid_exists_fn=None,
) -> bool:
    """Waits up to `timeout_sec` for a previous GUI PID to exit cleanly before acquiring locks/ports."""
    if pid is None or int(pid) <= 0 or int(pid) == os.getpid():
        return True
    check_exists = pid_exists_fn or psutil.pid_exists
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    while True:
        try:
            if not check_exists(int(pid)):
                return True
        except Exception:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.01, float(poll_interval)))


def acquire_single_instance_with_retry(
    name: str = SINGLETON_MUTEX_NAME,
    timeout_sec: float = 5.0,
    poll_interval: float = 0.1,
    acquire_fn=None,
) -> bool:
    """Retries acquiring the Windows single-instance mutex up to `timeout_sec` during clean restarts."""
    acquire = acquire_fn or acquire_single_instance
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    while True:
        if acquire(name):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.01, float(poll_interval)))


def find_stale_gui_instances(current_pid: int, process_iter=None) -> list[int]:
    if process_iter is None:
        process_iter = psutil.process_iter(["pid", "name", "cmdline"])

    stale_pids = []
    for proc in process_iter:
        try:
            info = getattr(proc, "info", None)
            if not isinstance(info, dict):
                continue
            pid = info.get("pid")
            if pid is None or int(pid) == int(current_pid):
                continue

            name = (info.get("name") or "").lower()
            if name not in ("python.exe", "pythonw.exe", "python", "pythonw"):
                continue

            cmdline = info.get("cmdline")
            if not cmdline or not isinstance(cmdline, (list, tuple)):
                continue

            cmdline_str = " ".join(cmdline).lower()
            if "ui/gui.py" in cmdline_str or "ui\\gui.py" in cmdline_str:
                stale_pids.append(int(pid))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        except Exception:
            continue

    return stale_pids


def terminate_stale_gui_instances(pids: list[int]) -> int:
    terminated_count = 0
    procs_to_wait = []

    for pid in pids:
        try:
            p = psutil.Process(pid)
            p.terminate()
            procs_to_wait.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        except Exception:
            continue

    if procs_to_wait:
        try:
            gone, alive = psutil.wait_procs(procs_to_wait, timeout=3.0)
            terminated_count = len(gone)
            for p in alive:
                try:
                    p.kill()
                    terminated_count += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception:
            terminated_count = len(procs_to_wait)

    return terminated_count

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QBrush, QColor, QFont, QIcon, QPainter, QPen, QPixmap, QRadialGradient
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

try:
    from PyQt6.QtWebEngineWidgets import QWebEngineView
except ImportError:
    QWebEngineView = QWidget

from core.audio_capture import AudioDucker, WASAPIAudioCapture, get_dynamic_chime_pcm
from core.code_reloader import CodeReloader
from core.dictation import get_dictation_controller
from core.memory import SemanticMemory
from core.telemetry import profiler
from core.text_cleaner import normalize_for_tts
from tools.security_scanner import SecurityScanner
from ui.memory_vault_widget import MemoryVaultPanel, MemoryVaultWidget
from ui.services.remote_node_controller import RemoteNodeController
from ui.spotlight_bar import SpotlightBar
from ui.views.assistant_view import AssistantView, WarmBrassAudioVisualizer
from ui.views.briefing_view import DailyBriefingView
from ui.views.settings_view import SettingsView
from ui.views.ubuntu_live_view import UbuntuLiveView
from ui.views.web_portal_view import WebPortalView

warnings.filterwarnings("ignore")

# Backward-compatible alias
CyberAudioVisualizer = WarmBrassAudioVisualizer


class VoiceAssistantWorker(QThread):
    status_changed = pyqtSignal(str)
    visualizer_state = pyqtSignal(bool)
    mic_level = pyqtSignal(float)
    log_received = pyqtSignal(str, str)
    telemetry_update = pyqtSignal(str, str)
    hud_update_signal = pyqtSignal(str, str)
    orb_state_signal = pyqtSignal(str)
    core_response_signal = pyqtSignal(dict)
    notification_signal = pyqtSignal(str, str)
    game_state_changed = pyqtSignal(bool)
    ui_visibility_signal = pyqtSignal(str)  # 'show', 'hide', 'toggle'
    web_url_ready = pyqtSignal(str)
    llm_ready = pyqtSignal()
    worker_error = pyqtSignal(str)
    scheduled_ubuntu_task_due = pyqtSignal(dict)
    STARTUP_WAKE_GRACE_SEC = 2.0

    def __init__(self, raw_chime_pcm: bytes = b""):
        super().__init__()
        self.running = True
        self.interrupted = threading.Event()
        self.input_stream = None
        self.pa = None
        self.text_input_queue: "queue.Queue[Any]" = queue.Queue()
        self.proactive_speech_queue: "queue.Queue[str]" = queue.Queue()
        self.mute_tts = False
        self.llm = None
        self.supervisor = None
        self.stt = None
        self.web_thread = None
        self.attached_file_path: Optional[str] = None
        self.raw_chime_pcm = raw_chime_pcm
        self.chime_pcm = raw_chime_pcm
        self.audio_ducker = AudioDucker()
        self.is_game_active = False
        self.active_session_id: str = "default"
        self._started_once: bool = False
        self._text_fallback_lock = threading.Lock()

    @staticmethod
    def _read_mic_nonblocking(stream, frames: int = 512) -> Optional[bytes]:
        """
        Non-blocking PyAudio frame reader.
        Checks `get_read_available()` before calling `read()` so a stalled, muted,
        or Bluetooth-suspended Windows audio endpoint can NEVER deadlock typed text input.
        """
        if stream is None:
            return None
        if hasattr(stream, "get_read_available"):
            avail = stream.get_read_available()
            if avail < frames:
                return None
        return stream.read(frames, exception_on_overflow=False)

    def stop(self):
        self.running = False
        self.interrupted.set()
        try:
            if hasattr(self, "audio_ducker"):
                self.audio_ducker.restore_background_audio()
        except Exception:
            pass
        if self.llm:
            try:
                if hasattr(self.llm, "scheduler") and self.llm.scheduler:
                    self.llm.scheduler.stop_watchdog()
                if hasattr(self.llm, "folder_watchdog") and self.llm.folder_watchdog:
                    self.llm.folder_watchdog.stop()
            except Exception:
                pass
        if self.web_thread and hasattr(self.web_thread, "server"):
            try:
                self.web_thread.server.should_exit = True
            except Exception:
                pass

    def set_active_session(self, session_id: str) -> None:
        self.active_session_id = str(session_id or "default").strip() or "default"

    def submit_text(self, text: str, session_id: Optional[str] = None) -> bool:
        """Queues a typed prompt asynchronously; returns False if the worker is stopped or dead."""
        clean = str(text or "").strip()
        if not clean:
            return False
        if not self.running or (self._started_once and not self.isRunning()):
            return False
        eff_sid = str(session_id or self.active_session_id or "default").strip() or "default"
        self.text_input_queue.put((clean, eff_sid))
        self.interrupted.set()
        return True

    def enqueue_speech(self, text: str):
        if text and text.strip():
            self.proactive_speech_queue.put(text.strip())

    def get_public_web_url(self) -> str:
        web_cfg = load_section("web_server", defaults={"port": 8765, "public_url": ""}, project_root=PROJECT_ROOT)
        configured = str(web_cfg.get("public_url") or "").strip().rstrip("/")
        if configured:
            return configured
        port = int(web_cfg.get("port", 8765) or 8765)
        if not self.web_thread:
            return f"http://127.0.0.1:{port}"
        pub = str(getattr(self.web_thread, "public_url", "") or "").strip().rstrip("/")
        if pub:
            return pub
        return f"http://127.0.0.1:{port}"

    def dispatch_text_fallback(self, text: str):
        """
        Safety-net direct execution on a daemon thread if the audio worker thread
        is not running (e.g. crashed during audio/wakeword init), ensuring typed
        GUI chat never silently vanishes.
        """
        def _run_direct():
            with self._text_fallback_lock:
                self.log_received.emit("USER", text)
                self.status_changed.emit("Thinking...")
                self.orb_state_signal.emit("reasoning")
                try:
                    sup = self.supervisor
                    if sup is None:
                        llm_inst = self.llm if self.llm is not None else LocalLLM()
                        self.llm = llm_inst
                        sup = SupervisorHub(llm=llm_inst)
                        self.supervisor = sup
                    response_data = sup.execute(text)
                    self.core_response_signal.emit(response_data)
                    voice_msg = response_data.get("voice_response", "Understood.")
                    self.log_received.emit("LIBRA", voice_msg)
                except Exception as exc:
                    self.log_received.emit("ERROR", f"Direct text dispatch failed: {exc}")
                finally:
                    self.orb_state_signal.emit("idle")
                    self.status_changed.emit("Ready")

        threading.Thread(target=_run_direct, daemon=True, name="LibraTextFallback").start()

    def run(self):
        self._started_once = True
        try:
            self._run_worker_main()
        except Exception as fatal_err:
            import traceback
            tb = traceback.format_exc()
            print(f"[VoiceAssistantWorker Fatal Guard]: {fatal_err}\n{tb}")
            self.log_received.emit("ERROR", f"Voice worker stopped unexpectedly ({type(fatal_err).__name__}: {fatal_err}). Typed chat fallback remains active.")
            self.status_changed.emit("Ready (Text Fallback)")

    def _run_worker_main(self):
        print("\n--- [WORKER THREAD INITIALIZING] ---")
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

        # F2: Windows CUDA DLL order — import core.stt (ctranslate2) BEFORE openwakeword/torch!
        np = None
        pyaudio = None
        try:
            import numpy as _np
            np = _np
        except Exception as exc:
            print(f"[Worker Init Warning] numpy unavailable: {exc}")

        SpeechToText = None
        try:
            from core.stt import SpeechToText as _SpeechToText
            SpeechToText = _SpeechToText
        except Exception as exc:
            print(f"[Worker Init Warning] SpeechToText unavailable: {exc}")

        try:
            import pyaudio as _pyaudio
            pyaudio = _pyaudio
        except Exception as exc:
            print(f"[Worker Init Warning] pyaudio unavailable (Text Mode): {exc}")

        from core.llm import LocalLLM
        from core.orchestrator import SupervisorHub
        from core.wakeword_booster import WakeWordBooster

        # Phase 2B.1: Raise desktop default threshold (0.68) from config so bedside speech
        # does not falsely claim mark_local_wake() on the PC while Pi 4 stays at 0.50.
        ww_cfg = load_section("wakeword", defaults={"desktop_detection_threshold": 0.68}, project_root=project_root)
        try:
            desktop_ww_thresh = max(0.05, min(0.99, float(ww_cfg.get("desktop_detection_threshold", 0.68))))
        except (TypeError, ValueError):
            desktop_ww_thresh = 0.68
        ww_booster = WakeWordBooster(
            default_threshold=desktop_ww_thresh,
            vad_assisted_threshold=max(0.35, round(desktop_ww_thresh - 0.12, 2)),
            gaming_threshold=0.78,
        )

        # Optional Voice Subsystem #1: Wake-word engine (+ speaker voice lock if trained)
        oww_model = None
        try:
            from core.wakeword_loader import load_openwakeword_model
            ww_res = load_openwakeword_model(project_root=project_root, include_stop=True)
            oww_model = ww_res.model
            if ww_res.error:
                print(f"[Worker Init Warning] WakeWord note: {ww_res.error}")
            self.telemetry_update.emit("WAKEWORD", ww_res.status_label)
        except Exception as oww_err:
            print(f"[Worker Init Warning] WakeWord offline (degrading to Text Mode): {oww_err}")
            self.telemetry_update.emit("WAKEWORD", "OFFLINE [TEXT MODE]")

        # Optional Voice Subsystem #2: Neural TTS
        tts = None
        try:
            from core.kokoro_tts import KokoroTTS
            from core.tts import AdaptiveTTS
            kokoro_engine = KokoroTTS(voice="af_heart", device="cuda")
            tts = AdaptiveTTS(kokoro_tts=kokoro_engine)
            self.telemetry_update.emit("TTS_ENGINE", f"KOKORO-82M [{tts.device.upper()}]")
        except Exception as tts_err:
            print(f"[Worker Init Warning] TTS offline (silent text replies): {tts_err}")
            self.telemetry_update.emit("TTS_ENGINE", "OFFLINE [TEXT ONLY]")

        # Optional Voice Subsystem #3: Whisper STT
        stt = None
        if SpeechToText is not None:
            try:
                stt = SpeechToText()
                self.telemetry_update.emit("STT_ENGINE", f"WHISPER [{stt.device.upper()}]")
            except Exception as stt_err:
                print(f"[Worker Init Warning] STT offline (degrading to Text Mode): {stt_err}")
                self.telemetry_update.emit("STT_ENGINE", "OFFLINE [TEXT MODE]")
        else:
            self.telemetry_update.emit("STT_ENGINE", "OFFLINE [TEXT MODE]")

        # Ensure Ollama daemon is active on Windows before initializing LocalLLM
        try:
            import httpx

            _ollama_ok = False
            try:
                _ollama_ok = httpx.get("http://localhost:11434/api/tags", timeout=1.5).status_code == 200
            except Exception:
                pass
            if not _ollama_ok and sys.platform == "win32":
                _local_app = os.environ.get("LOCALAPPDATA", "")
                _ollama_exe = os.path.join(_local_app, "Programs", "Ollama", "ollama.exe")
                if os.path.exists(_ollama_exe):
                    _cflags = 0x08000000 | 0x00000008
                    subprocess.Popen([_ollama_exe, "serve"], creationflags=_cflags, close_fds=True)
                    print("[Ollama] Auto-launched Ollama daemon into background.")
                    for _ in range(10):
                        time.sleep(0.5)
                        try:
                            if httpx.get("http://localhost:11434/api/tags", timeout=1.0).status_code == 200:
                                print("[Ollama] Daemon online verified.")
                                break
                        except Exception:
                            pass
        except Exception as _o_err:
            print(f"[Ollama Auto-Start Notice]: {_o_err}")

        # Core AI Engine (Required) — emit structured worker_error on failure instead of silent death
        try:
            llm = LocalLLM()
            if self.attached_file_path:
                llm.attached_file_path = self.attached_file_path
            self.llm = llm
            supervisor = SupervisorHub(llm=llm)
            self.telemetry_update.emit("LLM_CORE", "QWEN3-INSTRUCT [SUPERVISOR]")
        except Exception as core_err:
            msg = f"Failed to initialize LocalLLM / SupervisorHub: {core_err}"
            print(f"[Worker Fatal Init Error]: {msg}")
            self.telemetry_update.emit("LLM_CORE", "OFFLINE [ERROR]")
            self.worker_error.emit(msg)
            self.running = False
            return

        llm.tts = tts
        llm.stt = stt
        self.stt = stt
        self.llm_ready.emit()

        # Wire VRAMAutoGovernor transitions to automatically offload/restore STT & TTS
        def _on_vram_mode_transition(event: str, payload: dict):
            gov = getattr(llm, "vram_governor", None)
            if event == "enter_gaming":
                self.is_game_active = True
                self.game_state_changed.emit(True)

                def _enter_light():
                    if stt is not None:
                        try:
                            stt.set_light_mode(
                                True,
                                light_model=getattr(gov, "whisper_light_model", "small"),
                                cpu_threads=getattr(gov, "max_cpu_threads", 2),
                            )
                            self.telemetry_update.emit("STT_ENGINE", f"WHISPER [{stt.model_size}/CPU int8]")
                        except Exception as stt_err:
                            print(f"[STT Light Mode Transition Warning]: {stt_err}")
                    if tts is not None:
                        try:
                            t_res = tts.set_light_mode(True)
                            self.telemetry_update.emit("TTS_ENGINE", f"{t_res.get('backend', 'cpu').upper()} [0 VRAM]")
                        except Exception as tts_err:
                            print(f"[TTS Light Mode Transition Warning]: {tts_err}")
                    self.telemetry_update.emit(
                        "LLM_CORE", f"GAMING LIGHT [{getattr(gov, 'cpu_model', 'qwen3:1.7b')} CPU]"
                    )
                    if gov:
                        snap = gov.get_status_snapshot(query_gpu=True)
                        self.log_received.emit("SYSTEM", snap.get("status_line", "Gaming Light Mode active."))

                threading.Thread(target=_enter_light, daemon=True, name="GamingLightEnter").start()
            elif event == "exit_gaming":
                self.is_game_active = False
                self.game_state_changed.emit(False)

                def _exit_light():
                    if stt is not None:
                        try:
                            stt.set_light_mode(False)
                            self.telemetry_update.emit("STT_ENGINE", f"WHISPER [{stt.device.upper()}]")
                        except Exception as stt_err:
                            print(f"[STT Restore Warning]: {stt_err}")
                    if tts is not None:
                        try:
                            tts.set_light_mode(False)
                            self.telemetry_update.emit("TTS_ENGINE", f"KOKORO-82M [{tts.device.upper()}]")
                        except Exception as tts_err:
                            print(f"[TTS Restore Warning]: {tts_err}")
                    self.telemetry_update.emit("LLM_CORE", "QWEN3-INSTRUCT [SUPERVISOR]")
                    if gov:
                        snap = gov.get_status_snapshot(query_gpu=True)
                        self.log_received.emit("SYSTEM", snap.get("status_line", "Normal Mode restored."))

                threading.Thread(target=_exit_light, daemon=True, name="GamingLightExit").start()

        if hasattr(llm, "vram_governor") and llm.vram_governor:
            llm.vram_governor.register_listener(_on_vram_mode_transition)
            if llm.vram_governor.is_gaming_lite_mode():
                _on_vram_mode_transition("enter_gaming", {"reason": "startup"})

        if stt is not None:
            try:
                get_dictation_controller(stt_engine=stt)
            except Exception:
                pass

        # Launch Embedded Friend-Facing Web Companion Server in daemon thread
        try:
            from web.server import start_web_server_thread

            self.web_thread = start_web_server_thread(hub=supervisor)
            live_url = str(getattr(self.web_thread, "public_url", "") or "").strip() or "http://127.0.0.1:8765"
            short_label = live_url.replace("https://", "").replace("http://", "")
            self.telemetry_update.emit("WEB_AGENT", f"ONLINE [{short_label}]")
            self.web_url_ready.emit(live_url)
        except Exception as web_err:
            print(f"[Web Agent Startup Warning]: {web_err}")

        # Optional Voice Subsystem #4: Silero VAD + Phase 2 Speech Barge-In
        vad_detector = None
        barge_in_ctrl = None
        self._pending_barge_in_audio = None
        self._awaiting_barge_in_outcome = False
        try:
            from core.vad import BargeInController, SileroVADDetector
            vad_detector = SileroVADDetector(sample_rate=16000)
            aec_filter = WASAPIAudioCapture(sample_rate=16000, chunk_size=512, dry_run=True)
            barge_in_ctrl = BargeInController(vad_model=vad_detector.model, aec=aec_filter)
            self.telemetry_update.emit("VAD_DETECTOR", f"SILERO CPU [{vad_detector.silence_cutoff_sec:.1f}s CUTOFF]")
        except Exception as vad_err:
            print(f"[Worker Init Warning] VAD offline (Text Mode): {vad_err}")
            self.telemetry_update.emit("VAD_DETECTOR", "OFFLINE [TEXT MODE]")

        # Initialize persistent PyAudio input stream with retry (if pyaudio & voice models exist)
        self.pa = None
        self.input_stream = None
        if pyaudio is not None and oww_model is not None and vad_detector is not None and stt is not None:
            for attempt in range(5):
                try:
                    self.pa = pyaudio.PyAudio()
                    self.input_stream = self.pa.open(
                        format=pyaudio.paInt16,
                        channels=1,
                        rate=16000,
                        input=True,
                        frames_per_buffer=512,
                    )
                    self.telemetry_update.emit("AUDIO_STATUS", "MICROPHONE ACTIVE")
                    break
                except Exception as audio_err:
                    print(f"[Audio Device Wait] Attempt {attempt+1}/5 waiting for audio device: {audio_err}")
                    if self.pa:
                        try:
                            self.pa.terminate()
                        except Exception:
                            pass
                        self.pa = None
                    time.sleep(1.5)

        if not self.input_stream:
            print("[Audio Notice]: Voice input unavailable. Active in Text/GUI mode.")
            self.telemetry_update.emit("AUDIO_STATUS", "TEXT MODE")
            self.log_received.emit(
                "SYSTEM",
                "Voice capture unavailable or muted. Libra is active in Text Mode — type below anytime.",
            )

        if not self.raw_chime_pcm:
            chime_path = os.path.join(project_root, "assets", "sounds", "chime.wav")
            if os.path.exists(chime_path):
                try:
                    with wave.open(chime_path, "rb") as wf:
                        self.raw_chime_pcm = wf.readframes(wf.getnframes())
                        self.chime_pcm = self.raw_chime_pcm
                except Exception:
                    pass

        def play_chime_async(chime_bytes: bytes):
            if not chime_bytes or self.mute_tts or pyaudio is None:
                return

            def _stream_worker():
                try:
                    pa_chime = pyaudio.PyAudio()
                    stream = pa_chime.open(format=pyaudio.paInt16, channels=1, rate=24000, output=True)
                    stream.write(chime_bytes)
                    stream.stop_stream()
                    stream.close()
                    pa_chime.terminate()
                except Exception as ex:
                    print(f"[Chime Playback Error]: {ex}")

            threading.Thread(target=_stream_worker, daemon=True).start()

        self.status_changed.emit("Ready")
        if self.raw_chime_pcm:
            scaled = get_dynamic_chime_pcm(self.raw_chime_pcm, base_gain=0.25)
            play_chime_async(scaled)
        self.notification_signal.emit("Libra Online", "Desktop workstation ready. Say 'Hey Libra' or type anytime.")

        def speak_interruptible(text_or_stream):
            if self.mute_tts or tts is None or pyaudio is None:
                return
            sentences = [text_or_stream] if isinstance(text_or_stream, str) else text_or_stream

            self.interrupted.clear()
            self.status_changed.emit("SPEAKING... [CTRL+SPACE TO STOP]")
            self.visualizer_state.emit(True)
            try:
                if hasattr(self, "audio_ducker") and not getattr(self, "is_game_active", False):
                    self.audio_ducker.duck_background_audio(target_level=0.15)
            except Exception:
                pass

            audio_queue: "queue.Queue[Optional[bytes]]" = queue.Queue()
            out_stream_holder = [None]
            synthesis_done = threading.Event()
            playback_finished = threading.Event()

            def trigger_barge_in():
                self.interrupted.set()
                try:
                    if hasattr(self, "audio_ducker"):
                        self.audio_ducker.restore_background_audio()
                except Exception:
                    pass
                while not audio_queue.empty():
                    try:
                        audio_queue.get_nowait()
                    except queue.Empty:
                        break
                if out_stream_holder[0]:
                    try:
                        out_stream_holder[0].stop_stream()
                    except Exception:
                        pass

            def playback_worker():
                from core.wake_arbitrator import mark_local_idle, mark_local_wake
                mark_local_wake(active=True)
                pa_out = pyaudio.PyAudio()
                try:
                    out_stream = pa_out.open(
                        format=pyaudio.paInt16,
                        channels=1,
                        rate=24000,
                        output=True,
                        frames_per_buffer=1200,
                    )
                    out_stream_holder[0] = out_stream

                    while not self.interrupted.is_set():
                        _in_gaming_now = bool(
                            getattr(self, "is_game_active", False)
                            or (
                                hasattr(llm, "vram_governor")
                                and llm.vram_governor
                                and llm.vram_governor.is_gaming_lite_mode()
                            )
                        )
                        if sys.platform == "win32" and not _in_gaming_now:
                            try:
                                u32 = ctypes.windll.user32
                                if (u32.GetAsyncKeyState(0x11) & 0x8000) and (u32.GetAsyncKeyState(0x20) & 0x8000):
                                    trigger_barge_in()
                                    break
                            except Exception:
                                pass
                        try:
                            chunk = audio_queue.get(timeout=0.05)
                        except queue.Empty:
                            if synthesis_done.is_set():
                                break
                            continue

                        if chunk is None or self.interrupted.is_set():
                            break

                        chunk_size = 1200 * 2
                        tts_sr = getattr(tts, "sample_rate", 24000)
                        for i in range(0, len(chunk), chunk_size):
                            if self.interrupted.is_set():
                                break
                            sub_chunk = chunk[i : i + chunk_size]
                            if not _in_gaming_now and barge_in_ctrl is not None:
                                barge_in_ctrl.feed_tts_reference(sub_chunk, source_rate=tts_sr, in_game=False)
                            out_stream.write(sub_chunk)

                    out_stream.stop_stream()
                    out_stream.close()
                except Exception as ex:
                    print(f"[Playback Error]: {ex}")
                finally:
                    pa_out.terminate()
                    try:
                        mark_local_idle()
                    except Exception:
                        pass
                    playback_finished.set()

            consumer_thread = threading.Thread(target=playback_worker, daemon=True)
            consumer_thread.start()

            try:
                for sentence in sentences:
                    if self.interrupted.is_set():
                        break
                    clean_s = normalize_for_tts(sentence)
                    if not clean_s or not clean_s.strip():
                        continue
                    for chunk_bytes in tts.synthesize_stream(clean_s):
                        if self.interrupted.is_set():
                            break
                        if chunk_bytes:
                            audio_queue.put(chunk_bytes)
            except Exception as ex:
                print(f"[Kokoro Synthesis Error]: {ex}")
            finally:
                synthesis_done.set()
                audio_queue.put(None)

            try:
                if self.input_stream:
                    while self.input_stream.get_read_available() > 0:
                        self.input_stream.read(self.input_stream.get_read_available(), exception_on_overflow=False)
            except Exception:
                pass
            if oww_model is not None:
                try:
                    oww_model.reset()
                except Exception:
                    pass
            ww_booster.reset()
            if barge_in_ctrl is not None:
                barge_in_ctrl.reset_utterance()

            playback_start_time = time.time()
            triggered_by_free_speech = False
            while not playback_finished.is_set() and not self.interrupted.is_set():
                if not self.text_input_queue.empty():
                    trigger_barge_in()
                    break

                elapsed_pb = time.time() - playback_start_time
                grace_sec = barge_in_ctrl.grace_sec if barge_in_ctrl is not None else 0.6
                if elapsed_pb < grace_sec:
                    try:
                        if self.input_stream and self.input_stream.get_read_available() >= 512:
                            self.input_stream.read(self.input_stream.get_read_available(), exception_on_overflow=False)
                    except Exception:
                        pass
                    time.sleep(0.02)
                    continue

                try:
                    if self.input_stream and oww_model is not None and np is not None and self.input_stream.get_read_available() >= 512:
                        chunk_barge = self.input_stream.read(512, exception_on_overflow=False)
                        _in_game_barge = bool(
                            getattr(self, "is_game_active", False)
                            or (
                                hasattr(llm, "vram_governor")
                                and llm.vram_governor
                                and llm.vram_governor.is_gaming_lite_mode()
                            )
                        )
                        if not _in_game_barge and barge_in_ctrl is not None and barge_in_ctrl.is_active(in_game=False):
                            speech_barge, captured_audio = barge_in_ctrl.process_chunk(
                                chunk_barge,
                                elapsed_playback_sec=elapsed_pb,
                                in_game=False,
                            )
                            if speech_barge:
                                print("\n[Speech Barge-In]: Sustained user speech detected during TTS! Cutting speech and listening.")
                                self._pending_barge_in_audio = captured_audio
                                self._awaiting_barge_in_outcome = True
                                triggered_by_free_speech = True
                                trigger_barge_in()
                                break

                        audio_np = np.frombuffer(chunk_barge, dtype=np.int16).astype(np.float32) / 32768.0
                        rms = float(np.sqrt(np.mean(audio_np ** 2)))
                        if rms < 0.025:
                            time.sleep(0.01)
                            continue

                        frames_barge = ww_booster.process_chunk(chunk_barge, apply_agc=True)
                        for f_barge in frames_barge:
                            preds_barge = oww_model.predict(f_barge)
                            stop_score = 0.0
                            libra_score = 0.0
                            for m_name, score in preds_barge.items():
                                m_lower = str(m_name).lower()
                                if "stop" in m_lower:
                                    stop_score = max(stop_score, score)
                                elif "libra" in m_lower:
                                    libra_score = max(libra_score, score)
                            if stop_score >= 0.40 or libra_score >= 0.45:
                                trigger_barge_in()
                                break
                except Exception:
                    pass
                time.sleep(0.01)

            consumer_thread.join(timeout=0.5)
            self.visualizer_state.emit(False)

            if not triggered_by_free_speech:
                try:
                    if self.input_stream:
                        while self.input_stream.get_read_available() > 0:
                            self.input_stream.read(self.input_stream.get_read_available(), exception_on_overflow=False)
                except Exception:
                    pass
            try:
                if hasattr(self, "audio_ducker"):
                    self.audio_ducker.restore_background_audio()
            except Exception:
                pass

        # Start ReminderEngine watchdog
        def on_reminder_due(reminder):
            task = reminder.get("task", "Reminder")
            if reminder.get("target_env") == "ubuntu_task":
                announcement = f"Scheduled Ubuntu task is due now — running on Ubuntu: {task}"
                self.log_received.emit("LIBRA", announcement)
                self.notification_signal.emit("Libra Scheduled Ubuntu Task", announcement)
                self.scheduled_ubuntu_task_due.emit(dict(reminder))
                return
            is_timer = "timer" in str(task).lower()
            title = "Libra Timer Finished" if is_timer else "Libra Reminder"
            announcement = (
                f"Hold up, your {task.lower()} went off right now!"
                if is_timer
                else f"Hold up, your reminder to {task} is due now!"
            )
            self.log_received.emit("LIBRA", announcement)
            self.notification_signal.emit(title, announcement)
            self.proactive_speech_queue.put(announcement)

        if hasattr(llm, "scheduler") and llm.scheduler:
            llm.scheduler.start_watchdog(on_reminder_due, check_interval_sec=1.0)

        if hasattr(llm, "missed_reminders") and llm.missed_reminders:
            count = len(llm.missed_reminders)
            missed_summary = f"Notice: You have {count} missed reminder{'s' if count > 1 else ''} from while offline."
            self.log_received.emit("LIBRA", missed_summary)
            speak_interruptible(missed_summary)

        in_followup_mode = False
        followup_turn_count = 0
        is_game_active = bool(getattr(self, "is_game_active", False))

        def _pop_text_item():
            """Pops a queued typed prompt, supporting both `(text, session_id)` tuples and legacy `str`."""
            try:
                raw_item = self.text_input_queue.get_nowait()
            except queue.Empty:
                return None, None
            if isinstance(raw_item, tuple):
                t_val = str(raw_item[0] or "")
                s_val = str(raw_item[1] or self.active_session_id or "default")
                return (t_val if t_val.strip() else None), s_val
            t_val = str(raw_item or "")
            return (t_val if t_val.strip() else None), (self.active_session_id or "default")

        # Flush buffered startup/chime audio from the mic and enforce a short grace window
        # so boot noises or the startup chime cannot falsely trigger the wake word.
        try:
            if self.input_stream:
                while self.input_stream.get_read_available() > 0:
                    self.input_stream.read(self.input_stream.get_read_available(), exception_on_overflow=False)
        except Exception:
            pass
        if oww_model is not None:
            try:
                oww_model.reset()
            except Exception:
                pass
        ww_booster.reset()
        startup_grace_sec = float(getattr(self, "STARTUP_WAKE_GRACE_SEC", 2.0))
        startup_grace_until = time.time() + startup_grace_sec

        while self.running:
            try:
                while not self.proactive_speech_queue.empty():
                    try:
                        ann = self.proactive_speech_queue.get_nowait()
                        self.orb_state_signal.emit("speaking")
                        speak_interruptible(ann)
                        self.orb_state_signal.emit("idle")
                    except queue.Empty:
                        break

                user_text = None
                turn_session_id = self.active_session_id or "default"
                input_source = "voice"
                stt_meta = None
                if not self.text_input_queue.empty():
                    user_text, queued_sid = _pop_text_item()
                    if user_text:
                        input_source = "text"
                        if queued_sid:
                            turn_session_id = queued_sid

                if user_text is None:
                    is_game_active = False
                    if hasattr(llm, "vram_governor") and llm.vram_governor and llm.vram_governor.is_gaming_lite_mode():
                        is_game_active = True
                    elif hasattr(llm, "window_engine") and llm.window_engine:
                        try:
                            w_info = llm.window_engine.get_active_window_info()
                            is_game_active = (
                                w_info.get("app_category") == "game"
                                or getattr(llm.model_mgr, "game_mode", False)
                            )
                        except Exception:
                            pass
                    self.is_game_active = is_game_active
                    ww_booster.set_game_mode(is_game_active)

                    if is_game_active:
                        ww_booster.reset()
                        in_followup_mode = False
                        followup_turn_count = 0
                    elif ww_booster.is_in_followup_window() and self.input_stream is not None and vad_detector is not None and stt is not None:
                        in_followup_mode = True
                    else:
                        in_followup_mode = False
                        followup_turn_count = 0

                    if not in_followup_mode:
                        try:
                            if hasattr(self, "audio_ducker"):
                                self.audio_ducker.restore_background_audio()
                        except Exception:
                            pass
                        self.status_changed.emit("Ready")
                        self.visualizer_state.emit(False)
                        if oww_model is not None:
                            try:
                                oww_model.reset()
                            except Exception:
                                pass
                        ww_booster.reset()

                        while self.running and not in_followup_mode:
                            while not self.proactive_speech_queue.empty():
                                try:
                                    ann = self.proactive_speech_queue.get_nowait()
                                    self.orb_state_signal.emit("speaking")
                                    speak_interruptible(ann)
                                    self.orb_state_signal.emit("idle")
                                except queue.Empty:
                                    break

                            if not self.text_input_queue.empty():
                                user_text, queued_sid = _pop_text_item()
                                if user_text:
                                    input_source = "text"
                                    if queued_sid:
                                        turn_session_id = queued_sid
                                    break

                            now_tick = time.time()
                            if now_tick - getattr(self, "_last_game_check", 0.0) > 1.0:
                                self._last_game_check = now_tick
                                curr_game = False
                                if hasattr(llm, "vram_governor") and llm.vram_governor and llm.vram_governor.is_gaming_lite_mode():
                                    curr_game = True
                                elif hasattr(llm, "window_engine") and llm.window_engine:
                                    try:
                                        w_info = llm.window_engine.get_active_window_info()
                                        curr_game = (
                                            w_info.get("app_category") == "game"
                                            or getattr(llm.model_mgr, "game_mode", False)
                                        )
                                    except Exception:
                                        pass
                                self.is_game_active = curr_game
                                if curr_game != is_game_active:
                                    is_game_active = curr_game
                                    ww_booster.set_game_mode(is_game_active)
                                    self.game_state_changed.emit(is_game_active)
                                    if is_game_active:
                                        try:
                                            if hasattr(self, "audio_ducker"):
                                                self.audio_ducker.restore_background_audio()
                                        except Exception:
                                            pass

                            if self.input_stream is None or oww_model is None or vad_detector is None or stt is None or pyaudio is None:
                                time.sleep(0.08)
                                now = time.time()
                                if self.input_stream is None and pyaudio is not None and oww_model is not None and (now - getattr(self, "_last_mic_poll", 0.0) > 2.0):
                                    self._last_mic_poll = now
                                    test_pa = None
                                    try:
                                        test_pa = pyaudio.PyAudio()
                                        stream = test_pa.open(
                                            format=pyaudio.paInt16,
                                            channels=1,
                                            rate=16000,
                                            input=True,
                                            frames_per_buffer=512,
                                        )
                                        self.pa = test_pa
                                        self.input_stream = stream
                                        startup_grace_until = time.time() + 1.0
                                        self.status_changed.emit("Ready")
                                        self.telemetry_update.emit("AUDIO_STATUS", "MICROPHONE ACTIVE")
                                        self.notification_signal.emit("Microphone Connected", "Voice listening is online.")
                                    except Exception:
                                        if test_pa is not None:
                                            try:
                                                test_pa.terminate()
                                            except Exception:
                                                pass
                                continue

                            try:
                                audio_data = self._read_mic_nonblocking(self.input_stream, 512)
                            except Exception as read_err:
                                print(f"[Mic Read Error]: {read_err}")
                                try:
                                    self.input_stream.stop_stream()
                                    self.input_stream.close()
                                except Exception:
                                    pass
                                self.input_stream = None
                                self.status_changed.emit("Text mode (Microphone disconnected)")
                                self.telemetry_update.emit("AUDIO_STATUS", "TEXT MODE")
                                continue

                            if audio_data is None:
                                time.sleep(0.01)
                                continue

                            if np is not None:
                                audio_np = np.frombuffer(audio_data, dtype=np.int16).astype(np.float32) / 32768.0
                                rms = float(np.sqrt(np.mean(audio_np ** 2)))
                                self.mic_level.emit(min(1.0, rms * 10.0))

                            # Startup / reconnect grace window: discard chime/boot audio before wake-word scoring
                            if time.time() < startup_grace_until:
                                oww_model.reset()
                                ww_booster.reset()
                                continue

                            # 1280-sample frame alignment & AGC via WakeWordBooster
                            frames_1280 = ww_booster.process_chunk(audio_data, apply_agc=True)
                            triggered = False
                            for frame in frames_1280:
                                prediction = oww_model.predict(frame)
                                vad_prob = getattr(vad_detector, "last_prob", 0.0)
                                for model_name, score in prediction.items():
                                    if "libra" in str(model_name).lower():
                                        if ww_booster.is_wakeword_triggered(score, vad_prob=vad_prob, in_game=is_game_active):
                                            try:
                                                from core.wake_arbitrator import mark_local_wake
                                                mark_local_wake(active=True)
                                            except Exception:
                                                pass
                                            if not is_game_active:
                                                try:
                                                    if hasattr(self, "audio_ducker"):
                                                        self.audio_ducker.duck_background_audio(target_level=0.15)
                                                except Exception:
                                                    pass
                                            ack_played = False
                                            if not is_game_active and not self.mute_tts and pyaudio is not None:
                                                try:
                                                    from core.wake_ack import (
                                                        DEFAULT_WAKE_ACK_REL_PATH,
                                                        ensure_wake_ack_wav,
                                                        play_wav_blocking_pyaudio,
                                                        resolve_wake_ack_path,
                                                    )
                                                    ww_cfg = load_section(
                                                        "wakeword",
                                                        defaults={"ack_enabled": True, "ack_sound_path": DEFAULT_WAKE_ACK_REL_PATH},
                                                        project_root=PROJECT_ROOT,
                                                    )
                                                    if bool(ww_cfg.get("ack_enabled", True)):
                                                        ack_path = resolve_wake_ack_path(
                                                            PROJECT_ROOT,
                                                            str(ww_cfg.get("ack_sound_path") or DEFAULT_WAKE_ACK_REL_PATH),
                                                        )
                                                        ensure_wake_ack_wav(ack_path, tts_engine=tts)
                                                        # Pause/discard mic input while playing ack so Whisper never hears "Yes?"
                                                        if self.input_stream is not None and hasattr(self.input_stream, "stop_stream"):
                                                            try:
                                                                self.input_stream.stop_stream()
                                                            except Exception:
                                                                pass
                                                        try:
                                                            play_wav_blocking_pyaudio(ack_path, pyaudio_mod=pyaudio)
                                                            ack_played = True
                                                        finally:
                                                            if self.input_stream is not None and hasattr(self.input_stream, "start_stream"):
                                                                try:
                                                                    self.input_stream.start_stream()
                                                                except Exception:
                                                                    pass
                                                            if self.input_stream is not None and hasattr(self.input_stream, "get_read_available"):
                                                                try:
                                                                    avail = self.input_stream.get_read_available()
                                                                    if avail > 0:
                                                                        self.input_stream.read(avail, exception_on_overflow=False)
                                                                except Exception:
                                                                    pass
                                                            ww_booster.clear_preroll()
                                                            oww_model.reset()
                                                except Exception as ack_err:
                                                    print(f"[WakeAck] Windows ack playback skipped: {ack_err}")
                                            if not ack_played and self.raw_chime_pcm:
                                                chime_gain = 0.15 if is_game_active else 0.35
                                                scaled_chime = get_dynamic_chime_pcm(self.raw_chime_pcm, base_gain=chime_gain)
                                                play_chime_async(scaled_chime)
                                            triggered = True
                                            followup_turn_count = 0
                                            break
                                if triggered:
                                    break
                            if triggered:
                                break

                    if not self.running:
                        break

                    if user_text is None:
                        if self.input_stream is None or vad_detector is None or stt is None:
                            in_followup_mode = False
                            continue
                        self.status_changed.emit("Listening...")
                        vad_detector.reset()
                        if self._pending_barge_in_audio is not None:
                            vad_detector.seed_audio(self._pending_barge_in_audio, mark_spoken=True)
                            self._pending_barge_in_audio = None
                            ww_booster.clear_preroll()
                        else:
                            preroll_audio = ww_booster.get_preroll_audio()
                            if len(preroll_audio) > 0:
                                vad_detector.seed_audio(preroll_audio, mark_spoken=False)
                                ww_booster.clear_preroll()

                        followup_wait_timeout = 10.0 if in_followup_mode else 15.0
                        max_recording_time = 25.0
                        listen_start_time = time.time()
                        speech_start_time = listen_start_time if vad_detector.has_spoken else None
                        full_audio = None

                        while self.running:
                            if not self.proactive_speech_queue.empty() and not vad_detector.has_spoken:
                                try:
                                    ann = self.proactive_speech_queue.get_nowait()
                                    self.orb_state_signal.emit("speaking")
                                    speak_interruptible(ann)
                                    self.orb_state_signal.emit("idle")
                                except queue.Empty:
                                    pass

                            if not self.text_input_queue.empty():
                                user_text, queued_sid = _pop_text_item()
                                if user_text:
                                    input_source = "text"
                                    if queued_sid:
                                        turn_session_id = queued_sid
                                    break

                            # F13 Bug #3 fix: Guard input_stream None & wrap read() in VAD loop!
                            if self.input_stream is None:
                                in_followup_mode = False
                                self.status_changed.emit("Text mode (Microphone disconnected)")
                                break

                            now = time.time()
                            if not vad_detector.has_spoken and (now - listen_start_time) > followup_wait_timeout:
                                ww_booster.clear_followup_window()
                                in_followup_mode = False
                                break

                            if vad_detector.has_spoken and speech_start_time and (now - speech_start_time) > max_recording_time:
                                if vad_detector.audio_buffer and np is not None:
                                    full_audio = np.concatenate(vad_detector.audio_buffer, axis=0)
                                break

                            try:
                                chunk = self._read_mic_nonblocking(self.input_stream, 512)
                            except Exception as vad_read_err:
                                print(f"[VAD Mic Read Guard]: {vad_read_err}")
                                try:
                                    self.input_stream.stop_stream()
                                    self.input_stream.close()
                                except Exception:
                                    pass
                                self.input_stream = None
                                in_followup_mode = False
                                self.status_changed.emit("Text mode (Microphone disconnected)")
                                self.telemetry_update.emit("AUDIO_STATUS", "TEXT MODE")
                                break

                            if chunk is None:
                                time.sleep(0.01)
                                continue

                            if np is not None:
                                chunk_np = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
                                rms = float(np.sqrt(np.mean(chunk_np ** 2)))
                                self.mic_level.emit(min(1.0, rms * 10.0))

                            is_complete, audio_out = vad_detector.process_chunk(chunk)
                            if vad_detector.has_spoken and speech_start_time is None:
                                speech_start_time = now
                            if is_complete and audio_out is not None:
                                full_audio = audio_out
                                break

                        if user_text is None:
                            try:
                                from core.wake_arbitrator import mark_local_idle
                                mark_local_idle()
                            except Exception:
                                pass
                            if full_audio is None or len(full_audio) < 16000 * 0.3:
                                if self._awaiting_barge_in_outcome and barge_in_ctrl is not None:
                                    self._awaiting_barge_in_outcome = False
                                    notice = barge_in_ctrl.record_barge_in_outcome("")
                                    if notice:
                                        print(f"[Barge-In Safeguard]: {notice}")
                                        self.telemetry_update.emit("VAD_DETECTOR", f"SILERO CPU [{vad_detector.silence_cutoff_sec:.1f}s | BARGE-IN OFF]")
                                        self.log_received.emit("SYSTEM", notice)
                                        self.log_received.emit("LIBRA", notice)
                                        speak_interruptible(notice)
                                in_followup_mode = False
                                self.status_changed.emit("Ready")
                                continue

                            self.status_changed.emit("Transcribing...")
                            try:
                                input_source = "voice"
                                with profiler.measure("STT_LATENCY"):
                                    user_text = stt.transcribe(full_audio)
                                stt_meta = getattr(stt, "last_transcription_meta", None)
                                stt_latency = profiler.current_turn.get("STT_LATENCY", 0.0)
                                self.telemetry_update.emit("STT_LATENCY", f"{stt_latency:.0f} ms")
                            except Exception as stt_err:
                                self.log_received.emit("ERROR", f"Speech-to-Text Transcription Error: {stt_err}")
                                user_text = None
                                stt_meta = None

                if self._awaiting_barge_in_outcome and barge_in_ctrl is not None:
                    self._awaiting_barge_in_outcome = False
                    outcome_text = "" if (isinstance(stt_meta, dict) and stt_meta.get("rejected")) else (user_text or "")
                    notice = barge_in_ctrl.record_barge_in_outcome(outcome_text)
                    if notice:
                        print(f"[Barge-In Safeguard]: {notice}")
                        self.telemetry_update.emit("VAD_DETECTOR", f"SILERO CPU [{vad_detector.silence_cutoff_sec:.1f}s | BARGE-IN OFF]")
                        self.log_received.emit("SYSTEM", notice)
                        self.log_received.emit("LIBRA", notice)
                        speak_interruptible(notice)

                if not user_text or not user_text.strip() or (input_source == "voice" and isinstance(stt_meta, dict) and stt_meta.get("rejected")):
                    ww_booster.clear_followup_window()
                    in_followup_mode = False
                    self.status_changed.emit("Ready")
                    continue

                # F1: Gaming Shield chatter suppression applies strictly to voice input, NEVER typed prompts
                if input_source == "voice" and is_game_active and not in_followup_mode:
                    text_lower = user_text.lower()
                    has_wake_address = bool(re.search(r"\b(?:hey\s+)?libra\b", text_lower)) or "libra" in text_lower
                    if not has_wake_address:
                        self.log_received.emit("SYSTEM", f"Gaming Shield: Suppressed in-game chatter '{user_text}'.")
                        ww_booster.clear_followup_window()
                        in_followup_mode = False
                        self.status_changed.emit("Ready")
                        continue

                self.log_received.emit("USER", user_text)

                clean_phrase = re.sub(r"[^a-zA-Z]", " ", user_text).strip().lower()
                if input_source == "voice" and clean_phrase in ("hey libra", "libra", "hey", "hello libra"):
                    if self.raw_chime_pcm:
                        scaled = get_dynamic_chime_pcm(self.raw_chime_pcm, base_gain=0.35)
                        play_chime_async(scaled)
                    ww_booster.set_followup_window(6.0)
                    in_followup_mode = True
                    followup_turn_count = 0
                    continue

                clean_cmd = re.sub(r"[^a-zA-Z\s]", " ", user_text).strip().lower()
                clean_cmd_stripped = strip_command_prefixes(clean_cmd)
                show_phrases = {
                    "show yourself", "show interface", "open interface", "come out",
                    "open window", "show window", "open the window", "show the window",
                    "open up", "show ui", "open ui", "bring up the window",
                    "open libra", "show libra", "show desktop", "come back", "maximize",
                }
                hide_phrases = {
                    "hide yourself", "hide interface", "close interface", "hide window",
                    "hide ui", "close window", "close ui", "minimize", "go away",
                    "go to background", "hide in background", "disappear", "hide libra",
                }

                if clean_cmd_stripped in show_phrases or clean_cmd in show_phrases:
                    self.ui_visibility_signal.emit("show")
                    voice_msg = "Right here. Bringing up my interface now."
                    self.log_received.emit("LIBRA", voice_msg)
                    if not self.mute_tts:
                        self.orb_state_signal.emit("speaking")
                        speak_interruptible(voice_msg)
                    self.orb_state_signal.emit("idle")
                    ww_booster.clear_followup_window()
                    in_followup_mode = False
                    self.status_changed.emit("Ready")
                    continue

                if clean_cmd_stripped in hide_phrases or clean_cmd in hide_phrases:
                    self.ui_visibility_signal.emit("hide")
                    voice_msg = "Minimizing to background. I'll still be listening whenever you call."
                    self.log_received.emit("LIBRA", voice_msg)
                    if not self.mute_tts:
                        self.orb_state_signal.emit("speaking")
                        speak_interruptible(voice_msg)
                    self.orb_state_signal.emit("idle")
                    ww_booster.clear_followup_window()
                    in_followup_mode = False
                    self.status_changed.emit("Ready")
                    continue

                # REASON & EXECUTE
                self.status_changed.emit("Thinking...")
                self.orb_state_signal.emit("reasoning")
                if hasattr(llm, "idle_daemon") and llm.idle_daemon:
                    llm.idle_daemon.record_user_activity()

                try:
                    with profiler.measure("LLM_LATENCY"):
                        response_data = supervisor.execute(
                            user_text,
                            session_id=turn_session_id,
                            input_source=input_source,
                            stt_meta=stt_meta,
                        )
                    llm_latency = profiler.current_turn.get("LLM_LATENCY", 0.0)
                    self.telemetry_update.emit("LLM_LATENCY", f"{llm_latency:.0f} ms")
                    route_label = response_data.get("action") or ("compound" if response_data.get("compound") else "chat")
                    profiler.flush(transcript=user_text, route=route_label)
                except Exception as exec_err:
                    err_detail = f"{type(exec_err).__name__}: {exec_err}"
                    response_data = {
                        "action": "error_recovery",
                        "error": f"Execution Exception ({err_detail})",
                        "voice_response": "I encountered an error while processing that request, but my systems remain online.",
                    }

                if not isinstance(response_data, dict):
                    response_data = {"action": "chat", "voice_response": str(response_data or "Understood.")}

                self.core_response_signal.emit(response_data)

                err_code = response_data.get("error_code") or response_data.get("code")
                err_msg = response_data.get("error") or response_data.get("error_message")
                if err_msg or err_code:
                    prefix = f"Error [{err_code}]: " if err_code else "Error: "
                    self.log_received.emit("ERROR", f"{prefix}{err_msg}")
                elif response_data.get("status") in ("error", "failed") and response_data.get("issues"):
                    issues_str = "; ".join(str(i) for i in response_data["issues"])
                    self.log_received.emit("ERROR", f"Execution Failed: {issues_str}")

                try:
                    if response_data.get("action") == "data_science" or response_data.get("hud_card"):
                        self.orb_state_signal.emit("data_science")
                        hud_card = response_data.get("hud_card")
                        if hud_card:
                            self.hud_update_signal.emit(hud_card.get("type", "plot"), json.dumps(hud_card))
                    if response_data.get("scratchpad"):
                        self.hud_update_signal.emit("scratchpad", json.dumps(response_data["scratchpad"]))
                    if response_data.get("artifacts"):
                        for art in response_data["artifacts"]:
                            self.hud_update_signal.emit("artifact", json.dumps(art))
                except Exception as hud_err:
                    print(f"[HUD Emit Guard]: {hud_err}")

                voice_msg = str(response_data.get("voice_response") or response_data.get("reply_text") or "Understood.")
                agent_trace = response_data.get("agent_trace") or []
                t_steps = response_data.get("thought_steps") or []
                if agent_trace:
                    for trace_item in agent_trace:
                        self.log_received.emit("STEP", json.dumps(trace_item))
                elif t_steps:
                    for s_item in t_steps:
                        self.log_received.emit("THOUGHT_STEP", json.dumps(s_item))

                # Persist turn into SQLite session history (deduplicated) so desktop thread switching restores it
                try:
                    mem = getattr(llm, "memory", None)
                    if mem is not None and hasattr(mem, "add_session_message") and hasattr(mem, "get_session_messages"):
                        existing = mem.get_session_messages(turn_session_id, limit=4) or []
                        last_u = next((m for m in reversed(existing) if m.get("role") == "user"), None)
                        if not last_u or str(last_u.get("content") or "").strip() != user_text.strip():
                            mem.add_session_message(turn_session_id, "user", user_text)
                        last_a = next((m for m in reversed(existing) if m.get("role") == "assistant"), None)
                        if not last_a or str(last_a.get("content") or "").strip() != voice_msg.strip():
                            mem.add_session_message(turn_session_id, "assistant", voice_msg)
                except Exception as sess_save_err:
                    print(f"[Desktop Session Persist Warning]: {sess_save_err}")

                self.log_received.emit("LIBRA", voice_msg)
                if not self.mute_tts:
                    try:
                        self.orb_state_signal.emit("speaking")
                        speak_interruptible(voice_msg)
                    except Exception as tts_err:
                        self.log_received.emit("ERROR", f"Text-to-Speech Error: {tts_err}")
                self.orb_state_signal.emit("idle")

                is_game_active = False
                if hasattr(llm, "vram_governor") and llm.vram_governor and llm.vram_governor.is_gaming_lite_mode():
                    is_game_active = True
                elif hasattr(llm, "window_engine") and llm.window_engine:
                    try:
                        w_info = llm.window_engine.get_active_window_info()
                        is_game_active = (
                            w_info.get("app_category") == "game"
                            or getattr(llm.model_mgr, "game_mode", False)
                        )
                    except Exception:
                        pass
                self.is_game_active = is_game_active
                ww_booster.set_game_mode(is_game_active)

                if is_game_active or input_source == "text":
                    if is_game_active:
                        self._pending_barge_in_audio = None
                        self._awaiting_barge_in_outcome = False
                    in_followup_mode = False
                    ww_booster.reset()
                    followup_turn_count = 0
                elif self._pending_barge_in_audio is not None:
                    in_followup_mode = True
                else:
                    u_text_low = (user_text or "").lower().strip()
                    v_msg_low = (voice_msg or "").lower().strip()
                    is_terminal_politeness = any(
                        phrase in u_text_low
                        for phrase in (
                            "thank you", "thanks", "thank u", "bye", "goodbye", "good bye",
                            "good night", "see you", "that's all", "thats all", "that will be all",
                            "never mind", "nevermind", "cancel", "dismiss", "stop listening", "go to sleep",
                        )
                    ) or any(
                        v_msg_low.startswith(p)
                        for p in ("you're welcome", "anytime", "goodbye", "have a great", "good night")
                    )
                    is_oneshot_action = response_data.get("action") in (
                        "close_app", "schedule_timer", "system_control", "media_control"
                    )
                    is_question = (
                        voice_msg.strip().endswith("?")
                        or response_data.get("status") in ("clarification_needed", "confirmation_required")
                        or bool(response_data.get("requires_confirmation"))
                        or getattr(llm, "pending_app_launch_confirmation", None) is not None
                        or getattr(llm, "pending_chrome_profile", None) is not None
                        or getattr(llm, "pending_clarification", None) is not None
                        or getattr(llm, "pending_ubuntu_offload", None) is not None
                        or getattr(llm, "pending_ubuntu_approval", None) is not None
                    )
                    if is_terminal_politeness or is_oneshot_action:
                        in_followup_mode = False
                        ww_booster.reset()
                        followup_turn_count = 0
                    elif is_question:
                        ww_booster.set_followup_window(5.0)
                        in_followup_mode = True
                        followup_turn_count += 1
                    elif followup_turn_count == 0 and response_data.get("action") in ("chat", "analyze_screen", "web_research"):
                        ww_booster.set_followup_window(3.5)
                        in_followup_mode = True
                        followup_turn_count = 1
                    else:
                        in_followup_mode = False
                        ww_booster.reset()
                        followup_turn_count = 0
                self.status_changed.emit("Ready")
            except Exception as loop_err:
                import traceback
                print(f"[VoiceAssistantWorker Loop Guard]: {loop_err}\n{traceback.format_exc()}")
                self.log_received.emit("ERROR", f"Assistant turn error ({type(loop_err).__name__}: {loop_err}). Recovered cleanly.")
                self.orb_state_signal.emit("idle")
                self.status_changed.emit("Ready")
                in_followup_mode = False
                time.sleep(0.15)

        if self.input_stream:
            try:
                self.input_stream.stop_stream()
                self.input_stream.close()
            except Exception:
                pass
        if getattr(self, "pa", None):
            try:
                self.pa.terminate()
            except Exception:
                pass


# -----------------------------------------------------------------------------
# MAIN WINDOW GLOBAL HOTKEY THREAD (ALT + ENTER TOGGLE)
# -----------------------------------------------------------------------------
HOTKEY_ID_MAIN_WINDOW = 9015
VK_RETURN = 0x0D
WM_QUIT = 0x0012


class MainWindowHotkeyThread(QThread):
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
        try:
            u32 = ctypes.windll.user32
            try:
                self._win32_thread_id = int(ctypes.windll.kernel32.GetCurrentThreadId())
            except Exception:
                self._win32_thread_id = None

            MOD_ALT = 0x0001
            MOD_NOREPEAT = 0x4000
            success = u32.RegisterHotKey(None, HOTKEY_ID_MAIN_WINDOW, MOD_ALT | MOD_NOREPEAT, VK_RETURN)
            if success:
                print("[GUI] Global hotkey registered: [Alt + Enter] -> Toggle Libra UI.")

            msg = wintypes.MSG()
            while self._running:
                res = u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if not isinstance(res, int) or res <= 0:
                    break
                if msg.message == 0x0312 and msg.wParam == HOTKEY_ID_MAIN_WINDOW:
                    self._safe_trigger()
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))

            u32.UnregisterHotKey(None, HOTKEY_ID_MAIN_WINDOW)
            self._win32_thread_id = None
        except Exception as e:
            print(f"[MainWindowHotkeyThread Error]: {e}")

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


class FuturisticVoiceAssistantUI(QMainWindow):
    """Primary Main PC Desktop Workstation Window for Project Libra."""

    reload_requested = pyqtSignal(str)
    code_status_signal = pyqtSignal(str)
    file_scan_ready = pyqtSignal(str, dict)
    hud_update_signal = pyqtSignal(str, str)
    orb_state_signal = pyqtSignal(str)

    NAV_ITEMS = [
        ("assistant", "Assistant"),
        ("ubuntu_live", "Ubuntu Live"),
        ("briefing", "Daily Briefing"),
        ("vault", "Memory Vault"),
        ("web_portal", "Web Portal"),
        ("settings", "Settings"),
    ]

    def __init__(self, start_worker: bool = True):
        super().__init__()
        self.security_scanner = SecurityScanner()
        self.attached_file_path: Optional[str] = None
        self.worker: Optional[VoiceAssistantWorker] = None
        self.tray_icon: Optional[QSystemTrayIcon] = None
        self._shared_memory: Optional[SemanticMemory] = None

        ui_cfg = load_section("desktop_ui", defaults={"theme": "dark"}, project_root=PROJECT_ROOT)
        self.theme: str = "light" if str(ui_cfg.get("theme", "dark")).lower() == "light" else "dark"

        self.chime_pcm = b""
        self.raw_chime_pcm = b""
        chime_file = os.path.join(PROJECT_ROOT, "assets", "sounds", "chime.wav")
        if os.path.exists(chime_file):
            try:
                with wave.open(chime_file, "rb") as wf:
                    self.raw_chime_pcm = wf.readframes(wf.getnframes())
                    self.chime_pcm = self.raw_chime_pcm
            except Exception:
                pass

        self.setAcceptDrops(True)
        self.code_reloader: Optional[CodeReloader] = None
        self.ipc_server = None
        self.reload_requested.connect(self.restart_application)
        self.code_status_signal.connect(lambda status: self.update_version_display(status_override=status))
        self.file_scan_ready.connect(self._apply_file_scan_result)

        self.reload_count = 0
        self.reloaded_from = ""
        self.reloaded_at = ""
        for arg in sys.argv[1:]:
            if arg.startswith("--reload-count="):
                try:
                    self.reload_count = int(arg.split("=", 1)[1])
                except ValueError:
                    pass
            elif arg.startswith("--reloaded-from="):
                self.reloaded_from = arg.split("=", 1)[1]
            elif arg.startswith("--reloaded-at="):
                self.reloaded_at = arg.split("=", 1)[1]

        if self.reload_count == 0 and start_worker:
            state_file = os.path.join(PROJECT_ROOT, "logs", "reloader_state.json")
            if os.path.exists(state_file):
                try:
                    with open(state_file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if time.time() - data.get("timestamp", 0) < 15:
                        self.reload_count = data.get("reload_count", 0)
                        self.reloaded_from = data.get("last_trigger_file", "")
                        self.reloaded_at = data.get("last_reload_time", "")
                except Exception:
                    pass

        self.memory_vault_dialog: Optional[MemoryVaultWidget] = None
        self.spotlight_bar: Optional[SpotlightBar] = None
        self.dictation_controller = None

        try:
            from core.vram_governor import get_vram_governor

            gov = get_vram_governor()
            self.anti_cheat_safe_mode = bool(gov and gov.is_gaming_lite_mode())
        except Exception:
            self.anti_cheat_safe_mode = False

        if start_worker:
            try:
                self.spotlight_bar = SpotlightBar(theme=self.theme, parent=None)
                if self.anti_cheat_safe_mode:
                    self.spotlight_bar.pause_hotkeys()
            except Exception as e:
                print(f"[GUI Warning] SpotlightBar init: {e}")
                self.spotlight_bar = None
            try:
                self.dictation_controller = get_dictation_controller()
                self.dictation_controller.start()
                if self.anti_cheat_safe_mode:
                    self.dictation_controller.pause()
            except Exception as e:
                print(f"[GUI Warning] DictationController init: {e}")
                self.dictation_controller = None

        self.remote_controller = RemoteNodeController(
            project_root=PROJECT_ROOT,
            llm_provider=self._get_llm,
            auto_poll=False,
            parent=self,
        )

        self.init_ui()
        _ = self.winId()
        self.init_tray_icon()

        self.main_hotkey_thread: Optional[MainWindowHotkeyThread] = None
        if start_worker:
            try:
                self.main_hotkey_thread = MainWindowHotkeyThread(self)
                self.main_hotkey_thread.hotkey_triggered.connect(self.toggle_interface)
                self.main_hotkey_thread.start()
            except Exception as hk_err:
                print(f"[Main Hotkey Init Warning]: {hk_err}")
            self.init_code_reloader()
            self.init_worker()

    # ------------------------------------------------------------------
    # Shared Core Providers
    # ------------------------------------------------------------------

    def _get_llm(self):
        if getattr(self, "llm", None) is not None:
            return self.llm
        return getattr(self.worker, "llm", None) if self.worker is not None else None

    def _get_memory(self) -> SemanticMemory:
        if getattr(self, "memory", None) is not None:
            return self.memory
        llm = self._get_llm()
        if llm is not None and getattr(llm, "memory", None) is not None:
            return llm.memory
        if self._shared_memory is None:
            self._shared_memory = SemanticMemory()
        return self._shared_memory

    def _get_briefing_engine(self):
        llm = self._get_llm()
        if llm is not None:
            return getattr(llm, "briefing_engine", None) or getattr(llm, "briefing_and_workspaces", None)
        return None

    def _get_public_web_url(self) -> str:
        if self.worker is not None:
            return self.worker.get_public_web_url()
        return "http://127.0.0.1:8765"

    # ------------------------------------------------------------------
    # Main Shell Construction (Left Nav Rail + 6 Editorial Views)
    # ------------------------------------------------------------------

    def init_ui(self):
        self.setWindowTitle("Project Libra")
        self.resize(1280, 820)
        self.setMinimumSize(960, 640)
        self.setStyleSheet(get_shared_qss(self.theme))

        central = QWidget(self)
        self.setCentralWidget(central)
        shell_layout = QHBoxLayout(central)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)

        # 1. Left Navigation Rail
        self.nav_rail = QFrame()
        self.nav_rail.setObjectName("NavRail")
        self.nav_rail.setFixedWidth(220)
        rail_layout = QVBoxLayout(self.nav_rail)
        rail_layout.setContentsMargins(14, 18, 14, 14)
        rail_layout.setSpacing(6)

        # Brand Header with Libra App Icon + Editorial Serif Wordmark
        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        emblem_lbl = QLabel()
        emblem_path = os.path.join(PROJECT_ROOT, "web", "static", "icon.png")
        if os.path.isfile(emblem_path):
            pm = QPixmap(emblem_path).scaled(
                34, 34, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            emblem_lbl.setPixmap(pm)
        else:
            emblem_lbl.setText("L")
            emblem_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            emblem_lbl.setFixedSize(34, 34)
        brand_row.addWidget(emblem_lbl)

        brand_text = QVBoxLayout()
        brand_text.setSpacing(0)
        wordmark = QLabel("Libra")
        wordmark.setStyleSheet(f"font-family: {FONT_DISPLAY}; font-size: 19px; font-weight: 600;")
        sub_mark = QLabel(f"Workstation · {get_client_build_string()}")
        sub_mark.setProperty("role", "muted")
        brand_text.addWidget(wordmark)
        brand_text.addWidget(sub_mark)
        brand_row.addLayout(brand_text, stretch=1)
        rail_layout.addLayout(brand_row)

        rail_div = QFrame()
        rail_div.setProperty("divider", True)
        rail_layout.addSpacing(8)
        rail_layout.addWidget(rail_div)
        rail_layout.addSpacing(6)

        sec_lbl = QLabel("WORKSPACES")
        sec_lbl.setProperty("role", "eyebrow")
        sec_lbl.setStyleSheet("padding-left: 6px;")
        rail_layout.addWidget(sec_lbl)

        self.nav_buttons: Dict[str, QPushButton] = {}
        for key, label in self.NAV_ITEMS:
            btn = QPushButton(label)
            btn.setProperty("navItem", True)
            btn.setProperty("active", key == "assistant")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self.switch_view(k))
            rail_layout.addWidget(btn)
            self.nav_buttons[key] = btn

        rail_layout.addStretch()

        # Owner-only Ubuntu Node Quick Status Pill
        self.rail_ubuntu_status = QLabel("Ubuntu Node: Setup needed")
        self.rail_ubuntu_status.setProperty("role", "muted")
        self.rail_ubuntu_status.setWordWrap(True)
        self.rail_ubuntu_status.setStyleSheet("padding: 6px 8px; font-size: 11px;")
        rail_layout.addWidget(self.rail_ubuntu_status)

        self.theme_toggle_btn = QPushButton("Switch to Light" if self.theme == "dark" else "Switch to Dark")
        self.theme_toggle_btn.clicked.connect(self.toggle_theme)
        rail_layout.addWidget(self.theme_toggle_btn)

        shell_layout.addWidget(self.nav_rail)

        # 2. Right Content Area: Stacked Views + Compact Version/Reloader Footer
        right_col = QVBoxLayout()
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(0)

        self.view_stack = QStackedWidget()
        orb_html_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "orb", "index.html"))

        self.assistant_view = AssistantView(
            web_engine_cls=QWebEngineView,
            orb_html_path=orb_html_path,
            theme=self.theme,
            parent=self,
        )
        self.ubuntu_live_view = UbuntuLiveView(
            controller=self.remote_controller,
            web_engine_cls=QWebEngineView,
            theme=self.theme,
            parent=self,
        )
        self.briefing_view = DailyBriefingView(
            briefing_provider=self._get_briefing_engine,
            memory_provider=self._get_memory,
            theme=self.theme,
            parent=self,
        )
        self.memory_vault_view = MemoryVaultPanel(
            memory=self._get_memory(),
            theme=self.theme,
            parent=self,
        )
        self.web_portal_view = WebPortalView(
            memory_provider=self._get_memory,
            url_provider=self._get_public_web_url,
            project_root=PROJECT_ROOT,
            theme=self.theme,
            parent=self,
        )
        self.settings_view = SettingsView(
            memory_provider=self._get_memory,
            project_root=PROJECT_ROOT,
            theme=self.theme,
            parent=self,
        )

        self._view_index: Dict[str, int] = {
            "assistant": self.view_stack.addWidget(self.assistant_view),
            "ubuntu_live": self.view_stack.addWidget(self.ubuntu_live_view),
            "briefing": self.view_stack.addWidget(self.briefing_view),
            "vault": self.view_stack.addWidget(self.memory_vault_view),
            "web_portal": self.view_stack.addWidget(self.web_portal_view),
            "settings": self.view_stack.addWidget(self.settings_view),
        }

        # Wire modular view signals
        self.active_session_id = "default"
        self.assistant_view.text_submitted.connect(self.submit_typed_text)
        self.assistant_view.new_session_requested.connect(self.create_new_session)
        self.assistant_view.session_changed.connect(self.switch_session)
        self.assistant_view.attach_requested.connect(self.open_file_dialog)
        self.assistant_view.mute_toggled.connect(self.toggle_mute)
        self._refresh_desktop_sessions(active_id="default")
        self.briefing_view.speak_requested.connect(self._speak_text)
        self.settings_view.theme_changed.connect(self.apply_theme)
        self.settings_view.open_ubuntu_live_requested.connect(lambda: self.switch_view("ubuntu_live"))
        self.settings_view.gaming_override_changed.connect(self._on_gaming_override_changed)
        self.web_portal_view.public_url_changed.connect(self._on_public_url_changed)
        self.web_portal_view.guest_trial_toggled.connect(self._on_guest_trial_toggled)
        self.remote_controller.status_updated.connect(self._on_ubuntu_status_for_rail)
        self.remote_controller.approval_requested.connect(self._on_ubuntu_approval_for_chat)
        self.remote_controller.job_completed.connect(self._on_ubuntu_job_completed)
        self.hud_update_signal.connect(self.update_hud_card)
        self.orb_state_signal.connect(self.set_orb_state)
        self.vault_view = self.memory_vault_view

        # Expose backward-compatible Contract #6 attributes directly on FuturisticVoiceAssistantUI
        self.input_box = self.assistant_view.input_box
        self.attach_btn = self.assistant_view.attach_btn
        self.mute_btn = self.assistant_view.mute_btn
        self.subtitle_label = self.assistant_view.subtitle_label
        self.status_banner = self.assistant_view.status_banner
        self.terminal = self.assistant_view.terminal
        self.visualizer = self.assistant_view.visualizer
        self.orb_view = self.assistant_view.orb_view
        self.telemetry_labels = self.assistant_view.telemetry_labels
        self.stat_box = self.assistant_view.stat_box
        self.clock_label = self.assistant_view.clock_label

        right_col.addWidget(self.view_stack, stretch=1)

        # Compact Editorial Footer (preserves version_label + reloader_meta_label contract)
        footer_bar = QFrame()
        footer_bar.setObjectName("FooterBar")
        footer_layout = QHBoxLayout(footer_bar)
        footer_layout.setContentsMargins(18, 5, 18, 6)
        footer_layout.setSpacing(10)

        self.version_label = QLabel()
        self.version_label.setFont(QFont("Segoe UI", 8))
        self.version_label.setTextFormat(Qt.TextFormat.RichText)
        self.version_label.setCursor(Qt.CursorShape.PointingHandCursor)
        footer_layout.addWidget(self.version_label)

        footer_layout.addStretch()

        self.reloader_meta_label = QLabel("WATCHDOG ACTIVE")
        self.reloader_meta_label.setProperty("role", "muted")
        self.reloader_meta_label.setToolTip(
            "Live source code observer powered by watchdog. Saved edits validate AST syntax and hot-reload Libra."
        )
        footer_layout.addWidget(self.reloader_meta_label)

        right_col.addWidget(footer_bar)
        shell_layout.addLayout(right_col, stretch=1)

        self.update_version_display()

        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self.update_clock)
        self._clock_timer.start(1000)
        self.update_clock()

    # ------------------------------------------------------------------
    # Navigation & Live Theme Switching
    # ------------------------------------------------------------------

    def switch_view(self, key: str):
        if key not in self._view_index:
            return
        self.view_stack.setCurrentIndex(self._view_index[key])
        for nav_key, btn in self.nav_buttons.items():
            btn.setProperty("active", nav_key == key)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if key == "vault":
            self.memory_vault_view.set_memory(self._get_memory())
            self.memory_vault_view.refresh_facts()
        elif key == "web_portal":
            self.web_portal_view.refresh_all()
        elif key == "settings":
            self.settings_view.load_values()

    def toggle_theme(self):
        new_theme = "light" if self.theme == "dark" else "dark"
        try:
            save_local_config_section("desktop_ui", {"theme": new_theme}, merge=True, project_root=PROJECT_ROOT)
        except Exception:
            pass
        self.apply_theme(new_theme)

    def apply_theme(self, theme: str):
        self.theme = "light" if str(theme or "").lower() == "light" else "dark"
        self.setStyleSheet(get_shared_qss(self.theme))
        self.theme_toggle_btn.setText("Switch to Light" if self.theme == "dark" else "Switch to Dark")
        self.assistant_view.apply_theme(self.theme)
        self.ubuntu_live_view.apply_theme(self.theme)
        self.briefing_view.apply_theme(self.theme)
        self.memory_vault_view.apply_theme(self.theme)
        self.web_portal_view.apply_theme(self.theme)
        self.settings_view.apply_theme(self.theme)
        if self.spotlight_bar is not None and hasattr(self.spotlight_bar, "apply_theme"):
            self.spotlight_bar.apply_theme(self.theme)
        self.update_version_display()

    def _on_ubuntu_status_for_rail(self, status: Dict[str, Any]):
        p = get_palette(self.theme)
        if status.get("online"):
            self.rail_ubuntu_status.setText(f"● Ubuntu: {status.get('label') or 'Online'}")
            self.rail_ubuntu_status.setStyleSheet(f"color: {p['ok']}; padding: 6px 8px; font-size: 11px; font-weight: 600;")
        elif status.get("configured"):
            self.rail_ubuntu_status.setText("● Ubuntu: Offline")
            self.rail_ubuntu_status.setStyleSheet(f"color: {p['danger']}; padding: 6px 8px; font-size: 11px; font-weight: 600;")
        else:
            self.rail_ubuntu_status.setText("Ubuntu Node: Setup needed")
            self.rail_ubuntu_status.setStyleSheet(f"color: {p['text_muted']}; padding: 6px 8px; font-size: 11px;")

    def _speak_text(self, text: str):
        if self.worker is not None and hasattr(self.worker, "enqueue_speech"):
            self.worker.enqueue_speech(text)

    def _on_gaming_override_changed(self, mode: str):
        try:
            from core.vram_governor import get_vram_governor

            clean_mode = str(mode or "auto").strip().lower()
            gov = get_vram_governor()
            if gov:
                if hasattr(gov, "set_override_mode"):
                    gov.set_override_mode(clean_mode)
                elif hasattr(gov, "set_manual_override"):
                    gov.set_manual_override(clean_mode)
            llm = getattr(self.worker, "llm", None) if self.worker is not None else None
            model_mgr = getattr(llm, "model_mgr", None) if llm is not None else None
            if model_mgr and hasattr(model_mgr, "set_game_mode"):
                model_mgr.set_game_mode(clean_mode == "on")
        except Exception:
            pass

    def _on_guest_trial_toggled(self, enabled: bool):
        try:
            wt = getattr(self.worker, "web_thread", None) if self.worker is not None else None
            web_app = getattr(wt, "app", None) if wt is not None else None
            if web_app is None and wt is not None:
                srv = getattr(wt, "server", None)
                cfg = getattr(srv, "config", None) if srv is not None else None
                web_app = getattr(cfg, "app", None) if cfg is not None else None
            if web_app is not None and hasattr(web_app, "state"):
                web_app.state.allow_guest_trial = bool(enabled)
        except Exception:
            pass

    def _on_public_url_changed(self, url: str):
        try:
            clean = str(url or "").strip().rstrip("/")
            wt = getattr(self.worker, "web_thread", None) if self.worker is not None else None
            if wt is not None:
                wt.public_url = clean
                web_app = getattr(wt, "app", None)
                if web_app is None:
                    srv = getattr(wt, "server", None)
                    cfg = getattr(srv, "config", None) if srv is not None else None
                    web_app = getattr(cfg, "app", None) if cfg is not None else None
                if web_app is not None and hasattr(web_app, "state"):
                    web_app.state.public_url = clean
                    web_app.state.active_tunnel = "tailscale_funnel" if clean else "none"
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Version Display (Contract #6 preserved, Warm Brass & Emerald palette)
    # ------------------------------------------------------------------

    def update_version_display(self, status_override: Optional[str] = None, reload_count: Optional[int] = None):
        if reload_count is not None:
            self.reload_count = int(reload_count)
        if not hasattr(self, "version_label") or self.version_label is None:
            return
        p = get_palette(self.theme)
        full_ver = get_full_version_string(self.reload_count)

        if status_override:
            html_text = (
                f"<span style='color: {p['text_muted']}; font-weight: bold;'>LIBRA {full_ver}</span> "
                f"<span style='color: {p['text_dim']};'>|</span> "
                f"<span style='color: {p['warn']}; font-weight: bold;'>● {html.escape(status_override)}</span>"
            )
            tooltip = f"Project Libra {full_ver}\nStatus: {status_override}"
        elif self.reload_count > 0:
            src = f" from {self.reloaded_from}" if self.reloaded_from else ""
            t_str = f" at {self.reloaded_at}" if self.reloaded_at else ""
            html_text = (
                f"<span style='color: {p['accent']}; font-weight: bold;'>LIBRA {full_ver}</span> "
                f"<span style='color: {p['text_dim']};'>|</span> "
                f"<span style='color: {p['ok']};'>● RELOADED</span> "
                f"<span style='color: {p['text_muted']};'>[{t_str.strip()}{src}]</span> "
                f"<span style='color: {p['text_dim']};'>|</span> "
                f"<span style='color: {p['accent']};'>HOT-RELOAD: SYNCD</span>"
            )
            tooltip = (
                f"Project Libra {full_ver}\n"
                f"Reload Revision: #{self.reload_count}\n"
                f"Triggered by: {self.reloaded_from or 'source code'}\n"
                f"Reload Time: {self.reloaded_at}\n"
                f"Live Code Reloader: Active"
            )
        else:
            html_text = (
                f"<span style='color: {p['accent']}; font-weight: bold;'>LIBRA {full_ver}</span> "
                f"<span style='color: {p['text_dim']};'>|</span> "
                f"<span style='color: {p['ok']};'>● LIVE RELOAD ACTIVE</span> "
                f"<span style='color: {p['text_muted']};'>[READY]</span>"
            )
            tooltip = f"Project Libra {full_ver}\nInitial Process Launch\nLive Code Reloader: Active"

        self.version_label.setText(html_text)
        self.version_label.setToolTip(tooltip)

    # ------------------------------------------------------------------
    # Input, Mute & File Ingestion (F13: async interactive + sync test compat)
    # ------------------------------------------------------------------

    def submit_typed_text(self, text: Optional[str] = None):
        raw_text = text if isinstance(text, str) else self.input_box.text()
        clean_text = str(raw_text or "").strip()
        if not clean_text:
            return
        self.input_box.clear()
        self.subtitle_label.setText(f"USER: {clean_text}")

        active_sid = getattr(self, "active_session_id", "default") or "default"
        if self.worker is not None:
            submitted = False
            try:
                res = self.worker.submit_text(clean_text, session_id=active_sid)
                submitted = True if res is None else bool(res)
            except TypeError:
                res = self.worker.submit_text(clean_text)
                submitted = True if res is None else bool(res)

            if submitted:
                if getattr(self.worker, "llm", None) is None and isinstance(self.worker, QThread):
                    self.subtitle_label.setText("Message queued — Libra is finishing startup…")
                return

            # Worker thread died or stopped — echo cleanly and attempt auto-recovery
            self.append_log("USER", clean_text)
            self.assistant_view.set_worker_ready_state("error", "Assistant worker stopped — restarting…")
            self.append_log(
                "ERROR",
                "Desktop Assistant worker was offline. Restarting background engine now — please retry in a moment.",
            )
            if not (os.environ.get("LIBRA_TEST_MODE") == "1" or os.environ.get("PYTEST_CURRENT_TEST")):
                try:
                    self.init_worker()
                    self.worker.submit_text(clean_text, session_id=active_sid)
                except Exception as rec_err:
                    self.append_log("ERROR", f"Worker restart failed: {rec_err}")
            return

        self.append_log("USER", clean_text)

    # ------------------------------------------------------------------
    # Multi-Session Desktop Threads (+ New Thread & Thread Switching)
    # ------------------------------------------------------------------

    def _refresh_desktop_sessions(self, active_id: Optional[str] = None):
        if active_id:
            self.active_session_id = str(active_id)
        elif not getattr(self, "active_session_id", None):
            self.active_session_id = "default"

        sessions: List[Dict[str, Any]] = []
        mem = self._get_memory()
        if mem is not None and hasattr(mem, "list_sessions"):
            try:
                raw_sessions = mem.list_sessions(limit=40, user_email="") or []
                for s in raw_sessions:
                    sid = str(s.get("id") or s.get("session_id") or "")
                    if not sid:
                        continue
                    sessions.append({
                        "session_id": sid,
                        "title": str(s.get("title") or ("Main Workstation Thread" if sid == "default" else "Conversation")),
                    })
            except Exception as exc:
                print(f"[Desktop Sessions List Warning]: {exc}")

        if not any(s.get("session_id") == "default" for s in sessions):
            sessions.insert(0, {"session_id": "default", "title": "Main Workstation Thread"})
        if self.active_session_id != "default" and not any(s.get("session_id") == self.active_session_id for s in sessions):
            sessions.insert(0, {"session_id": self.active_session_id, "title": "New Thread"})

        self.assistant_view.set_sessions(sessions, active_id=self.active_session_id)
        if self.worker is not None and hasattr(self.worker, "set_active_session"):
            self.worker.set_active_session(self.active_session_id)

    def create_new_session(self) -> str:
        """Creates a fresh Desktop conversation thread, clears the view, and switches worker context."""
        import secrets

        new_sid = f"desktop_{int(time.time())}_{secrets.token_hex(3)}"
        title = f"Thread · {time.strftime('%H:%M')}"
        mem = self._get_memory()
        if mem is not None and hasattr(mem, "create_session"):
            try:
                created_id = mem.create_session(
                    session_id=new_sid,
                    title=title,
                    client_scope="local_desktop",
                    user_email="",
                )
                if created_id:
                    new_sid = str(created_id)
            except Exception as exc:
                print(f"[Desktop New Thread Warning]: {exc}")

        self.active_session_id = new_sid
        self.assistant_view.clear_conversation()
        self._refresh_desktop_sessions(active_id=new_sid)
        self.assistant_view.append_message("SYSTEM", f"Started new desktop thread ({title}).")
        return new_sid

    def switch_session(self, session_id: str):
        """Loads a previously persisted desktop conversation thread into AssistantView."""
        sid = str(session_id or "default").strip() or "default"
        self.active_session_id = sid
        if self.worker is not None and hasattr(self.worker, "set_active_session"):
            self.worker.set_active_session(sid)

        messages: List[Dict[str, Any]] = []
        mem = self._get_memory()
        if mem is not None and hasattr(mem, "get_session_messages"):
            try:
                messages = mem.get_session_messages(sid, limit=100) or []
            except Exception as exc:
                print(f"[Desktop Load Session Warning]: {exc}")

        self.assistant_view.load_session_messages(messages)
        if not messages:
            self.assistant_view.subtitle_label.setText(f"Active thread: {sid} — Ready for your prompt")

    def open_file_dialog(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Attach Document for Security Scan & Q&A",
            "",
            "Documents & Code (*.pdf *.docx *.txt *.py *.md *.json *.csv *.log);;All Files (*.*)",
        )
        if file_path:
            self.handle_file_ingestion(file_path, async_scan=True)

    def toggle_mute(self, checked: bool):
        if self.worker is not None:
            self.worker.mute_tts = bool(checked)
        self.mute_btn.setText("MUTED" if checked else "Audio On")

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if urls:
            file_path = urls[0].toLocalFile()
            if file_path and os.path.exists(file_path):
                self.handle_file_ingestion(file_path, async_scan=True)

    def handle_file_ingestion(self, file_path: str, *, async_scan: bool = False):
        """
        Scans and attaches a local document.
        - `async_scan=False` (default): synchronous execution preserving unit test contracts.
        - `async_scan=True`: runs SecurityScanner on a background thread (used by UI drop/dialog).
        """
        filename = os.path.basename(file_path)
        self.append_log("SYSTEM", f"Security scanning attached file: {filename}...")

        if async_scan:
            def _scan_worker():
                try:
                    res = self.security_scanner.scan_path(file_path, dry_run=False)
                except Exception as exc:
                    res = {"status": "error", "error": str(exc)}
                self.file_scan_ready.emit(file_path, res)

            threading.Thread(target=_scan_worker, daemon=True, name="FileSecurityScan").start()
            return

        try:
            scan_res = self.security_scanner.scan_path(file_path, dry_run=False)
            self._apply_file_scan_result(file_path, scan_res)
        except Exception as ingest_err:
            self.append_log("ERROR", f"File Ingestion Failure: {ingest_err}")

    def _apply_file_scan_result(self, file_path: str, scan_res: Dict[str, Any]):
        filename = os.path.basename(file_path)
        if scan_res.get("error"):
            self.append_log("ERROR", f"File Ingestion Failure: {scan_res['error']}")
            return
        if scan_res.get("status") == "clean":
            self.attached_file_path = file_path
            if self.worker is not None:
                self.worker.attached_file_path = file_path
                if getattr(self.worker, "llm", None) is not None:
                    self.worker.llm.attached_file_path = file_path
            sha = scan_res.get("sha256")
            sha_disp = f" (SHA-256: {sha[:10]}...)" if sha else ""
            msg = f"Scanned {filename}{sha_disp} — no threats found. Ready for questions about this file."
            self.append_log("SECURITY", msg)
            self.subtitle_label.setText(f"FILE ATTACHED: {filename}")
        else:
            issues = scan_res.get("issues") or ["Threat detected"]
            warn_msg = f"Security Alert: Ingestion blocked for {filename} ({issues[0]})."
            self.append_log("SECURITY", warn_msg)
            self.subtitle_label.setText(f"SECURITY BLOCKED: {filename}")

    # ------------------------------------------------------------------
    # Telemetry, Orb & Log Bridges
    # ------------------------------------------------------------------

    def update_clock(self):
        self.clock_label.setText(time.strftime("%H:%M:%S · %Y-%m-%d"))

    def update_telemetry(self, key: str, val: str):
        if key in self.telemetry_labels:
            self.telemetry_labels[key].setText(val)
        if "LATENCY" in key:
            self.stat_box.setText(f"● Inference: {val}")

    def set_vis_state(self, active: bool):
        self.assistant_view.set_speech_active(active)

    def on_mic_level(self, level: float):
        self.assistant_view.set_mic_level(level)

    def update_hud_card(self, card_type: str, payload_json: str):
        self.assistant_view.update_hud_card(card_type, payload_json)

    def set_orb_state(self, mode: str):
        self.assistant_view.set_orb_state(mode)

    def update_status(self, text: str):
        self.assistant_view.update_status_banner(text)

    def append_log(self, sender: str, msg: str):
        self.assistant_view.append_message(sender, msg)

    def init_worker(self):
        self.assistant_view.set_worker_ready_state("initializing", "Initializing local AI engines…")
        self.worker = VoiceAssistantWorker(raw_chime_pcm=self.raw_chime_pcm)
        self.worker.set_active_session(getattr(self, "active_session_id", "default") or "default")
        self.worker.status_changed.connect(self.update_status)
        self.worker.visualizer_state.connect(self.set_vis_state)
        self.worker.mic_level.connect(self.on_mic_level)
        self.worker.telemetry_update.connect(self.update_telemetry)
        self.worker.log_received.connect(self.append_log)
        self.worker.hud_update_signal.connect(self.update_hud_card)
        self.worker.orb_state_signal.connect(self.set_orb_state)
        self.worker.core_response_signal.connect(self.handle_core_response)
        self.worker.notification_signal.connect(self.show_notification)
        self.worker.game_state_changed.connect(self._on_game_state_changed)
        self.worker.ui_visibility_signal.connect(self._handle_ui_visibility)
        self.worker.web_url_ready.connect(self.web_portal_view.set_public_url)
        self.worker.llm_ready.connect(self._on_worker_llm_ready)
        self.worker.worker_error.connect(self._on_worker_error)
        self.worker.scheduled_ubuntu_task_due.connect(self._on_scheduled_ubuntu_task_due)
        self.worker.start()

    def _on_worker_error(self, message: str):
        self.assistant_view.set_worker_ready_state("error", message)
        self.append_log("ERROR", message)

    def _on_worker_llm_ready(self):
        # Close any early pre-worker SemanticMemory instance to prevent dual vault watchdogs
        llm = getattr(self.worker, "llm", None)
        worker_mem = getattr(llm, "memory", None)
        if worker_mem is not None and self._shared_memory is not None and self._shared_memory is not worker_mem:
            try:
                self._shared_memory.close()
            except Exception:
                pass
            self._shared_memory = None

        self.assistant_view.set_worker_ready_state("ready", "Ready — Say 'Hey Libra' or type below")
        self.remote_controller.attach_llm_provider(self._get_llm)
        if llm is not None and hasattr(llm, "set_ubuntu_skill_memory") and hasattr(self.remote_controller, "get_skill_memory"):
            try:
                llm.set_ubuntu_skill_memory(self.remote_controller.get_skill_memory())
            except Exception as exc:
                print(f"[Desktop Ubuntu Skill Memory Warning]: {exc}")
        if llm is not None and hasattr(llm, "set_remote_task_client"):
            try:
                llm.set_remote_task_client(
                    self.remote_controller.task_client,
                    runner=self.remote_controller.get_autonomous_runner(),
                    submit_callback=self.remote_controller.submit_autonomous_task,
                )
            except ImportError as exc:
                print(
                    f"[Desktop Ubuntu Glue Warning] Half-loaded module during hot-reload ({exc}); "
                    "restart Libra Desktop after branch changes."
                )
            except Exception as exc:
                print(f"[Desktop Ubuntu Glue Warning]: {exc}")
        self.memory_vault_view.set_memory(self._get_memory())
        self._refresh_desktop_sessions(active_id=getattr(self, "active_session_id", "default"))

    def _on_scheduled_ubuntu_task_due(self, reminder: Dict[str, Any]):
        """Dispatches a due scheduled Ubuntu task through RemoteNodeController with unattended safety gating."""
        payload = reminder.get("payload") if isinstance(reminder.get("payload"), dict) else {}
        goal = str(payload.get("goal") or reminder.get("task") or "").strip()
        if not goal:
            return
        self.remote_controller.submit_autonomous_task(
            goal,
            kind=str(payload.get("kind") or "autonomous_gui"),
            unattended=bool(payload.get("unattended", True)),
            pre_approval_grant=payload.get("pre_approval_grant"),
            source_session_id=getattr(self, "active_session_id", "default") or "default",
            scheduled_task_id=str(reminder.get("id") or "") or None,
            async_call=True,
        )

    def _on_ubuntu_approval_for_chat(self, req: Dict[str, Any]):
        """Mirrors Ubuntu Amber/Red approval requests into LocalLLM and the active Assistant thread."""
        llm = self._get_llm()
        if llm is not None and hasattr(llm, "pending_ubuntu_approval"):
            llm.pending_ubuntu_approval = {**dict(req), "created_at": time.time()}
        tier = str(req.get("tier") or "amber").upper()
        preview = str(req.get("preview") or req.get("reason") or "Confirm Ubuntu action")
        msg = f"[Ubuntu {tier} Approval Needed] {preview} — Reply 'approve' or 'reject', or use the banner in Ubuntu Live."
        self.append_log("LIBRA", msg)
        self.show_notification(f"Ubuntu {tier} Approval Needed", preview)

    def _on_ubuntu_job_completed(self, outcome: Dict[str, Any]):
        """Reports completed/failed Ubuntu offload task summaries back to the Assistant thread and Scheduler."""
        status = str(outcome.get("status") or "completed").lower()
        summary = str(outcome.get("summary") or outcome.get("error") or f"Ubuntu task {status}.")
        job_id = str(outcome.get("job_id") or "")
        sched_id = outcome.get("scheduled_task_id")

        llm = self._get_llm()
        if llm is not None and getattr(llm, "pending_ubuntu_approval", None):
            if str(llm.pending_ubuntu_approval.get("job_id") or "") == job_id:
                llm.pending_ubuntu_approval = None
        if sched_id and llm is not None and getattr(llm, "scheduler", None) and hasattr(llm.scheduler, "record_task_execution"):
            try:
                llm.scheduler.record_task_execution(int(sched_id), last_job_id=job_id, result_summary=summary)
            except Exception:
                pass

        label = "Ubuntu Task Complete" if status == "completed" else f"Ubuntu Task ({status})"
        self.append_log("LIBRA", f"[{label}] {summary}")
        self.show_notification(label, summary[:180])

    def _handle_ui_visibility(self, action: str):
        if action == "show":
            self.show_interface()
        elif action == "hide":
            self.hide_interface()
        elif action == "toggle":
            self.toggle_interface()

    # ------------------------------------------------------------------
    # Tray Icon (Obsidian & Warm Brass — zero neon cyan/purple)
    # ------------------------------------------------------------------

    def _create_default_tray_icon(self) -> QIcon:
        for rel in (os.path.join("web", "static", "icon.png"), os.path.join("assets", "icon.png")):
            icon_path = os.path.join(PROJECT_ROOT, rel)
            if os.path.exists(icon_path):
                try:
                    icon = QIcon(icon_path)
                    if not icon.isNull():
                        return icon
                except Exception:
                    pass

        size = 64
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        grad = QRadialGradient(size / 2, size / 2, size / 2)
        grad.setColorAt(0.0, QColor("#2e2925"))
        grad.setColorAt(1.0, QColor("#141210"))
        painter.setBrush(QBrush(grad))
        painter.setPen(QPen(QColor("#e1a347"), 3))
        painter.drawEllipse(4, 4, size - 8, size - 8)

        painter.setPen(QColor("#e1a347"))
        painter.setFont(QFont("Georgia", 28, QFont.Weight.Bold))
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "L")
        painter.end()
        return QIcon(pixmap)

    def open_memory_vault(self):
        """Switches to embedded Memory Vault tab (or opens standalone dialog if requested)."""
        self.switch_view("vault")

    def init_tray_icon(self):
        icon = self._create_default_tray_icon()
        self.setWindowIcon(icon)
        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(icon)
        self.tray_icon.setToolTip("Project Libra")

        tray_menu = QMenu()
        show_action = QAction("Show Workstation", self)
        show_action.triggered.connect(self.show_interface)
        tray_menu.addAction(show_action)

        ubuntu_action = QAction("Open Ubuntu Live", self)
        ubuntu_action.triggered.connect(lambda: (self.show_interface(), self.switch_view("ubuntu_live")))
        tray_menu.addAction(ubuntu_action)

        hide_action = QAction("Hide to Tray", self)
        hide_action.triggered.connect(self.hide_interface)
        tray_menu.addAction(hide_action)

        tray_menu.addSeparator()

        quit_action = QAction("Exit Libra", self)
        quit_action.triggered.connect(self._quit_application)
        tray_menu.addAction(quit_action)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()
        self.tray_icon.setVisible(True)

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.toggle_interface()

    def center_on_screen(self):
        try:
            screen = QApplication.primaryScreen()
            if screen:
                geo = screen.availableGeometry()
                w = self.width() if self.width() > 100 else 1280
                h = self.height() if self.height() > 100 else 820
                x = max(geo.x(), geo.x() + (geo.width() - w) // 2)
                y = max(geo.y(), geo.y() + (geo.height() - h) // 2)
                self.move(x, y)
        except Exception:
            pass

    def show_interface(self):
        self.center_on_screen()
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)
        self.show()
        self.showNormal()
        self.raise_()
        self.activateWindow()

        if sys.platform == "win32":
            try:
                u32 = ctypes.windll.user32
                k32 = ctypes.windll.kernel32
                hwnd = int(self.winId())
                u32.ShowWindow(hwnd, 9)
                fg_hwnd = u32.GetForegroundWindow()
                cur_thread = k32.GetCurrentThreadId()
                fg_thread = u32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
                attached = False
                if fg_thread and fg_thread != cur_thread:
                    attached = bool(u32.AttachThreadInput(cur_thread, fg_thread, True))
                try:
                    u32.BringWindowToTop(hwnd)
                    u32.SetForegroundWindow(hwnd)
                finally:
                    if attached:
                        u32.AttachThreadInput(cur_thread, fg_thread, False)
            except Exception:
                pass

    def hide_interface(self):
        self.hide()

    def toggle_interface(self):
        if self.isVisible():
            self.hide_interface()
        else:
            self.show_interface()

    def show_notification(self, title: str, message: str):
        if self.tray_icon and self.tray_icon.isVisible():
            self.tray_icon.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information, 5000)

    def handle_core_response(self, response: dict):
        action = response.get("action")
        actions = response.get("actions", [])
        if action == "show_ui" or "show_ui" in actions:
            self.show_interface()
        elif action == "hide_ui" or "hide_ui" in actions:
            self.hide_interface()

    # ------------------------------------------------------------------
    # Live Code Reloader (F13: Strictly Qt-Thread-Safe via Signals!)
    # ------------------------------------------------------------------

    def init_code_reloader(self):
        try:
            self.code_reloader = CodeReloader(
                PROJECT_ROOT,
                reload_callback=self._on_code_changed,
                debounce_sec=2.5,
            )
            self.code_reloader.start()
        except Exception as e:
            print(f"[CodeReloader Init Error]: {e}")

    def _on_code_changed(self, filepath: str):
        """Called from watchdog background thread — ONLY emits thread-safe Qt signals!"""
        filename = os.path.basename(filepath) if filepath else "source code"
        self.code_status_signal.emit(f"RELOADING ({filename})...")
        self.reload_requested.emit(filepath)

    def restart_application(self, trigger_file: str = ""):
        filename = os.path.basename(trigger_file) if trigger_file else "source code"
        print(f"[CodeReloader] Restarting Libra due to changes in: {trigger_file}")
        self.update_version_display(status_override=f"RESTARTING ({filename})...")
        self.append_log("SYSTEM", f"Auto-refreshing Libra — updated code detected in {filename}.")

        if os.environ.get("PYTEST_CURRENT_TEST"):
            return

        was_visible = bool(self.isVisible()) if hasattr(self, "isVisible") else True
        was_minimized = bool(self.isMinimized()) if hasattr(self, "isMinimized") else False
        gaming_active = bool(getattr(self, "anti_cheat_safe_mode", False))
        worker_ref = getattr(self, "worker", None)
        if not gaming_active and worker_ref is not None:
            gov = getattr(worker_ref, "gaming_governor", None)
            if gov is not None and bool(getattr(gov, "is_game_active", False)):
                gaming_active = True
        silent_restart = (not was_visible) or was_minimized or gaming_active

        self._teardown_subsystems()

        new_count = self.reload_count + 1
        t_str = time.strftime("%H:%M:%S")
        state_path = os.path.join(PROJECT_ROOT, "logs", "reloader_state.json")
        try:
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "reload_count": new_count,
                        "last_trigger_file": filename,
                        "last_reload_time": t_str,
                        "timestamp": time.time(),
                    },
                    f,
                    indent=2,
                )
        except Exception:
            pass

        cmd = build_relaunch_command(
            project_root=PROJECT_ROOT,
            argv=sys.argv,
            current_pid=os.getpid(),
            reload_count=new_count,
            trigger_filename=filename,
            reload_time_str=t_str,
            silent=silent_restart,
        )
        popen_kwargs = get_detached_relaunch_popen_kwargs(project_root=PROJECT_ROOT)
        child = subprocess.Popen(cmd, **popen_kwargs)
        spawn_msg = (
            f"[CodeReloader] Spawned replacement process pid={getattr(child, 'pid', 'unknown')} "
            f"silent={silent_restart} args={cmd!r}"
        )
        print(spawn_msg)
        logging.getLogger("libra.gui").info(spawn_msg)
        try:
            _runtime_log.flush()
        except Exception:
            pass

        QApplication.quit()
        os._exit(0)

    def _teardown_subsystems(self):
        """Complete teardown of all background threads, timers, hotkeys, and IPC."""
        if getattr(self, "remote_controller", None) is not None:
            try:
                self.remote_controller.stop()
            except Exception:
                pass
        if getattr(self, "main_hotkey_thread", None) is not None:
            try:
                self.main_hotkey_thread.stop()
            except Exception:
                pass
            self.main_hotkey_thread = None
        if self.code_reloader is not None:
            try:
                self.code_reloader.stop()
            except Exception:
                pass
            self.code_reloader = None
        if getattr(self, "spotlight_bar", None) is not None:
            try:
                if hasattr(self.spotlight_bar, "cleanup"):
                    self.spotlight_bar.cleanup()
                elif hasattr(self.spotlight_bar, "hotkey_thread") and self.spotlight_bar.hotkey_thread:
                    self.spotlight_bar.hotkey_thread.stop()
                if hasattr(self.spotlight_bar, "close"):
                    self.spotlight_bar.close()
            except Exception:
                pass
        if getattr(self, "dictation_controller", None) is not None:
            try:
                self.dictation_controller.stop()
            except Exception:
                pass
        if getattr(self, "ipc_server", None) is not None:
            try:
                self.ipc_server.close()
            except Exception:
                pass
            try:
                from PyQt6.QtNetwork import QLocalServer

                QLocalServer.removeServer("libra_instance_ipc")
            except Exception:
                pass
        global _singleton_mutex_handle, _held_mutex_names
        if _singleton_mutex_handle and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(_singleton_mutex_handle)
                _singleton_mutex_handle = None
                _held_mutex_names.discard(SINGLETON_MUTEX_NAME)
            except Exception:
                pass
        if self.tray_icon:
            try:
                self.tray_icon.hide()
            except Exception:
                pass
        if self.worker is not None:
            try:
                web_thread = getattr(self.worker, "web_thread", None)
                web_server = getattr(web_thread, "server", None) if web_thread is not None else None
                if web_server is not None:
                    web_server.should_exit = True
            except Exception:
                pass
            try:
                self.worker.stop()
                self.worker.wait(1500)
            except Exception:
                pass

    def _quit_application(self):
        self._teardown_subsystems()
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            QApplication.quit()

    def _on_game_state_changed(self, is_game_active: bool):
        self.anti_cheat_safe_mode = is_game_active
        if is_game_active:
            if self.spotlight_bar and hasattr(self.spotlight_bar, "pause_hotkeys"):
                self.spotlight_bar.pause_hotkeys()
            if self.dictation_controller and hasattr(self.dictation_controller, "pause"):
                self.dictation_controller.pause()
        else:
            if self.spotlight_bar is None:
                try:
                    self.spotlight_bar = SpotlightBar(theme=self.theme, parent=None)
                except Exception as e:
                    print(f"[SpotlightBar Restore Warning]: {e}")
            elif hasattr(self.spotlight_bar, "resume_hotkeys"):
                self.spotlight_bar.resume_hotkeys()

            if self.dictation_controller is None:
                try:
                    stt_inst = getattr(self.worker, "stt", None) if self.worker else None
                    self.dictation_controller = get_dictation_controller(stt_engine=stt_inst)
                    self.dictation_controller.start()
                except Exception as e:
                    print(f"[DictationController Restore Warning]: {e}")
            elif hasattr(self.dictation_controller, "resume"):
                self.dictation_controller.resume()

    def closeEvent(self, event):
        if self.tray_icon and self.tray_icon.isVisible() and not os.environ.get("PYTEST_CURRENT_TEST"):
            event.ignore()
            self.hide_interface()
        else:
            self._teardown_subsystems()
            event.accept()


if __name__ == "__main__":
    from PyQt6.QtCore import QCoreApplication
    from PyQt6.QtNetwork import QLocalServer, QLocalSocket

    is_replace_requested = "--replace" in sys.argv
    wait_pid = parse_wait_pid(sys.argv)
    is_reload_restart = any(arg.startswith("--reload-count") for arg in sys.argv) or (wait_pid is not None)

    if wait_pid is not None:
        wait_for_pid_exit(wait_pid, timeout_sec=5.0, poll_interval=0.1)

    if is_reload_restart:
        if not acquire_single_instance_with_retry(timeout_sec=5.0, poll_interval=0.1):
            try:
                stale_pids = find_stale_gui_instances(os.getpid())
                if stale_pids:
                    terminate_stale_gui_instances(stale_pids)
            except Exception:
                pass
            if not acquire_single_instance_with_retry(timeout_sec=2.0, poll_interval=0.1):
                print("Libra GUI reload failed to acquire single-instance mutex.")
                sys.exit(1)
    else:
        if not acquire_single_instance():
            if is_replace_requested:
                stale_pids = find_stale_gui_instances(os.getpid())
                terminate_stale_gui_instances(stale_pids)
                time.sleep(0.5)
                if not acquire_single_instance():
                    print("Libra GUI failed to acquire lock after terminating stale instances.")
                    sys.exit(1)
            else:
                try:
                    _temp_app = QCoreApplication(sys.argv)
                    _sock = QLocalSocket()
                    for _ in range(15):
                        _sock.connectToServer("libra_instance_ipc")
                        if _sock.waitForConnected(500):
                            _sock.write(b"show\n")
                            _sock.waitForBytesWritten(1000)
                            _sock.waitForReadyRead(500)
                            _sock.disconnectFromServer()
                            break
                        time.sleep(0.2)
                except Exception:
                    pass
                print("Libra GUI is already running; pass --replace to restart it")
                sys.exit(0)

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    ipc_server = QLocalServer()
    ipc_server.removeServer("libra_instance_ipc")
    ipc_server.listen("libra_instance_ipc")

    window = FuturisticVoiceAssistantUI()
    window.ipc_server = ipc_server

    def handle_incoming_ipc():
        conn = ipc_server.nextPendingConnection()
        if conn:
            raw = bytes(conn.readAll())
            if not raw:
                conn.waitForReadyRead(250)
                raw = bytes(conn.readAll())
            msg = raw.decode("utf-8", errors="ignore").strip().lower()
            if "hide" in msg:
                window.hide_interface()
            elif "toggle" in msg:
                window.toggle_interface()
            else:
                window.show_interface()
            try:
                conn.write(b"ok\n")
                conn.flush()
            except Exception:
                pass

    ipc_server.newConnection.connect(handle_incoming_ipc)

    # Single clean startup presentation (F13: removed 5x repeated focus-hijack timers)
    if not should_start_silent(sys.argv):
        window.show_interface()
    else:
        _ = window.winId()

    sys.exit(app.exec())