import logging
import os
import py_compile
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional


logger = logging.getLogger(__name__)

try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler, FileSystemEvent
    WATCHDOG_AVAILABLE = True
except ImportError:
    WATCHDOG_AVAILABLE = False


class CodeChangeHandler(FileSystemEventHandler):
    """
    Watches Desktop Libra Python source code changes across project directories.
    Debounces multi-file bursts, ignores non-desktop paths (`pi_node/`, `remote_node/`,
    `tests/`, `docs/`, `ROADMAP.md`), verifies every changed `.py` file with `py_compile`,
    and notifies the reload callback only when all changed files compile cleanly.
    """

    EXCLUDED_DIRS = {
        "logs",
        "venv",
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".vscode",
        ".idea",
        "assets/memory",
        ".user_uploaded",
        "temp",
        "tmp",
        "static",
        "web/static",
        "pi_node",
        "remote_node",
        "tests",
        "docs",
    }

    EXCLUDED_FILES = {
        "three.min.js",
        "three.js",
        "vconsole.min.js",
        "html2canvas.min.js",
        "prism.min.js",
        "roadmap.md",
    }

    WATCHED_EXTENSIONS = {".py"}

    def __init__(
        self,
        reload_callback: Callable[[str], None],
        debounce_sec: float = 2.5,
        root_dir: Optional[str] = None,
    ):
        super().__init__()
        self.reload_callback = reload_callback
        self.debounce_sec = float(debounce_sec)
        self.root_dir = os.path.abspath(root_dir) if root_dir else None
        self._timer: Optional[threading.Timer] = None
        self._pending_files: List[str] = []
        self._lock = threading.Lock()
        self._mtimes: Dict[str, float] = {}
        self._start_time = time.time()

    def _is_relevant_path(self, path: str) -> bool:
        abs_path = os.path.abspath(path)
        if self.root_dir:
            try:
                rel = os.path.relpath(abs_path, self.root_dir)
                if not rel.startswith(".."):
                    norm = rel.replace("\\", "/")
                else:
                    norm = os.path.normpath(path).replace("\\", "/")
            except ValueError:
                norm = os.path.normpath(path).replace("\\", "/")
        else:
            norm = os.path.normpath(path).replace("\\", "/")

        norm_lower = norm.lower()
        parts_lower = [p for p in norm_lower.split("/") if p]

        # Exclude temporary, hidden, or explicitly ignored files
        basename = os.path.basename(norm)
        basename_lower = basename.lower()
        if basename_lower in self.EXCLUDED_FILES:
            return False
        if (
            basename.startswith(".")
            or basename.startswith("~")
            or basename_lower.endswith(".tmp")
            or basename_lower.endswith(".swp")
        ):
            return False

        # Exclude blacklisted single- or multi-segment directories
        for excl in self.EXCLUDED_DIRS:
            excl_lower = excl.lower()
            if "/" in excl_lower:
                if f"/{excl_lower}/" in f"/{norm_lower}/" or norm_lower.startswith(f"{excl_lower}/"):
                    return False
            elif excl_lower in parts_lower:
                return False

        # Check file extension
        _, ext = os.path.splitext(norm)
        if ext.lower() not in self.WATCHED_EXTENSIONS:
            return False

        return True

    def _validate_file(self, filepath: str) -> bool:
        if not os.path.exists(filepath):
            return False
        if filepath.lower().endswith(".py"):
            try:
                with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                if not content.strip():
                    logger.warning(
                        "[CodeReloader] Empty file %s; aborting restart.",
                        filepath,
                    )
                    return False
                with tempfile.TemporaryDirectory(prefix="libra_pycompile_") as tmpdir:
                    cfile = os.path.join(tmpdir, "check.pyc")
                    py_compile.compile(filepath, cfile=cfile, doraise=True)
                return True
            except (py_compile.PyCompileError, SyntaxError) as syn_err:
                msg = (
                    f"[CodeReloader] py_compile check failed for {filepath}: {syn_err}. "
                    "Aborting restart until syntax error is fixed."
                )
                logger.warning(msg)
                print(msg)
                return False
            except Exception as exc:
                msg = (
                    f"[CodeReloader] Validation error for {filepath} ({type(exc).__name__}: {exc}); "
                    "aborting restart."
                )
                logger.warning(msg)
                print(msg)
                return False
        return True

    def _trigger(self):
        with self._lock:
            pending = list(self._pending_files)
            self._pending_files.clear()
            self._timer = None

        if not pending:
            return

        for filepath in pending:
            if not self._validate_file(filepath):
                logger.warning(
                    "[CodeReloader] Restart aborted: validation failed for %s.",
                    filepath,
                )
                return

        target = pending[-1]
        try:
            self.reload_callback(target)
        except Exception as e:
            msg = (
                f"[CodeReloader] Error invoking reload callback ({type(e).__name__}: {e}). "
                "Desktop state may be half-loaded; restart Libra Desktop after branch changes."
            )
            logger.warning(msg)
            print(msg)

    def _debounce(self, filepath: str):
        if not self._is_relevant_path(filepath):
            return

        try:
            mtime = os.path.getmtime(filepath)
            with self._lock:
                if filepath not in self._mtimes:
                    self._mtimes[filepath] = mtime
                    # Ignore untouched files reported right after watcher startup
                    if mtime <= self._start_time + 1.0:
                        return
                else:
                    prev_mtime = self._mtimes.get(filepath, 0.0)
                    # Ignore duplicate read/metadata events without a real mtime advance
                    if mtime - prev_mtime < 0.01:
                        return
                    self._mtimes[filepath] = mtime

                if filepath in self._pending_files:
                    self._pending_files.remove(filepath)
                self._pending_files.append(filepath)

                if self._timer:
                    self._timer.cancel()
                self._timer = threading.Timer(self.debounce_sec, self._trigger)
                self._timer.daemon = True
                self._timer.start()
        except OSError:
            pass

    def on_modified(self, event: FileSystemEvent):
        if not event.is_directory:
            self._debounce(event.src_path)

    def on_created(self, event: FileSystemEvent):
        if not event.is_directory:
            self._debounce(event.src_path)


class CodeReloader:
    """
    Background observer that monitors project source files and triggers
    an application restart when verified code changes occur.
    """

    def __init__(self, root_dir: str, reload_callback: Callable[[str], None], debounce_sec: float = 2.5):
        self.root_dir = os.path.abspath(root_dir)
        self.reload_callback = reload_callback
        self.debounce_sec = float(debounce_sec)
        self.observer: Optional[Observer] = None
        self.handler: Optional[CodeChangeHandler] = None

    def start(self):
        if not WATCHDOG_AVAILABLE:
            print("[CodeReloader Warning]: watchdog package not installed. Auto-reload disabled.")
            return

        self.handler = CodeChangeHandler(
            self.reload_callback,
            debounce_sec=self.debounce_sec,
            root_dir=self.root_dir,
        )
        self.observer = Observer()
        self.observer.schedule(self.handler, self.root_dir, recursive=True)
        self.observer.daemon = True
        self.observer.start()
        print(
            f"[CodeReloader] Live source code monitoring online ({self.root_dir}, "
            f"debounce={self.debounce_sec:.1f}s)."
        )

    def stop(self):
        if self.handler is not None:
            with self.handler._lock:
                if self.handler._timer is not None:
                    self.handler._timer.cancel()
                    self.handler._timer = None
                self.handler._pending_files.clear()
        if self.observer and self.observer.is_alive():
            try:
                self.observer.stop()
                self.observer.join(timeout=1.0)
            except Exception:
                pass
