"""
Thread-safe SQLite WAL connection pool for Project Libra (Day 22).

Provides:
- `PooledSQLiteConnection`: `sqlite3.Connection` subclass whose `.close()` rolls
  back any dangling uncommitted transaction without closing the underlying
  thread-local pooled handle, while `.force_close()` closes the OS handle.
- `SQLitePool` & `get_sqlite_pool()`: reuses one connection per (thread, db_path)
  keyed by `os.path.abspath(db_path)` with unified WAL pragmas, tracks per-connection
  `init_key`/`init_fn` initializers (e.g. `sqlite_vec`), handles `:memory:` safely,
  and registers `atexit` cleanup.
"""

from __future__ import annotations

import atexit
import os
import sqlite3
import threading
import time
from typing import Callable, Dict, List, Optional, Set


class PooledSQLiteConnection(sqlite3.Connection):
    """
    Pooled sqlite3.Connection wrapper:
    - `close()` rolls back any uncommitted transaction and keeps the pooled handle open.
    - `force_close()` performs the real `sqlite3.Connection.close()`.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.applied_inits: Set[str] = set()
        self._force_closed: bool = False

    def close(self) -> None:
        if self._force_closed:
            return
        try:
            if self.in_transaction:
                self.rollback()
        except Exception:
            pass

    def force_close(self) -> None:
        self._force_closed = True
        try:
            if self.in_transaction:
                self.rollback()
        except Exception:
            pass
        try:
            super().close()
        except Exception:
            pass


class SQLitePool:
    """
    Lightweight per-thread SQLite WAL connection pool.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread_local = threading.local()
        self._registry: Dict[str, List[PooledSQLiteConnection]] = {}
        self._memory_conns: Dict[str, PooledSQLiteConnection] = {}

    @staticmethod
    def _apply_pragmas(conn: sqlite3.Connection, *, is_memory: bool = False) -> None:
        if is_memory:
            try:
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("PRAGMA temp_store=MEMORY;")
            except Exception:
                pass
            return

        # Apply busy_timeout first so concurrent first-open WAL switches wait cleanly.
        conn.execute("PRAGMA busy_timeout=5000;")
        for attempt in range(3):
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                break
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() and attempt < 2:
                    time.sleep(0.02 * (attempt + 1))
                    continue
                raise
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA cache_size=-8000;")
        conn.execute("PRAGMA temp_store=MEMORY;")

    @staticmethod
    def _run_init(
        conn: PooledSQLiteConnection,
        init_fn: Optional[Callable[[sqlite3.Connection], None]],
        init_key: Optional[str],
    ) -> None:
        if init_fn is None:
            return
        key = init_key if init_key is not None else f"fn:{id(init_fn)}"
        if key not in conn.applied_inits:
            init_fn(conn)
            conn.applied_inits.add(key)

    def get_connection(
        self,
        db_path: str,
        *,
        init_fn: Optional[Callable[[sqlite3.Connection], None]] = None,
        init_key: Optional[str] = None,
    ) -> PooledSQLiteConnection:
        if not db_path:
            raise ValueError("db_path must be a non-empty string")

        if db_path == ":memory:":
            with self._lock:
                conn = self._memory_conns.get(":memory:")
                if conn is None or conn._force_closed:
                    conn = sqlite3.connect(
                        ":memory:",
                        check_same_thread=False,
                        timeout=15.0,
                        factory=PooledSQLiteConnection,
                    )
                    self._apply_pragmas(conn, is_memory=True)
                    self._memory_conns[":memory:"] = conn
                self._run_init(conn, init_fn, init_key)
                return conn

        norm_path = os.path.abspath(db_path)
        parent_dir = os.path.dirname(norm_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        conns: Optional[Dict[str, PooledSQLiteConnection]] = getattr(self._thread_local, "conns", None)
        if conns is None:
            conns = {}
            self._thread_local.conns = conns

        conn = conns.get(norm_path)
        if conn is None or conn._force_closed:
            conn = sqlite3.connect(
                norm_path,
                check_same_thread=False,
                timeout=15.0,
                factory=PooledSQLiteConnection,
            )
            self._apply_pragmas(conn, is_memory=False)
            conns[norm_path] = conn
            with self._lock:
                bucket = self._registry.setdefault(norm_path, [])
                bucket[:] = [c for c in bucket if not c._force_closed]
                bucket.append(conn)

        self._run_init(conn, init_fn, init_key)
        return conn

    def close_db(self, db_path: str) -> int:
        """Force-closes all pooled handles for `db_path` across all threads."""
        if not db_path:
            return 0

        if db_path == ":memory:":
            with self._lock:
                conn = self._memory_conns.pop(":memory:", None)
            if conn is not None:
                conn.force_close()
                return 1
            return 0

        norm_path = os.path.abspath(db_path)
        with self._lock:
            conns = self._registry.pop(norm_path, [])

        local_conns = getattr(self._thread_local, "conns", None)
        if isinstance(local_conns, dict):
            local_conns.pop(norm_path, None)

        closed_count = 0
        for conn in conns:
            conn.force_close()
            closed_count += 1
        return closed_count

    def close_all(self) -> int:
        """Force-closes every pooled handle tracked by this pool."""
        with self._lock:
            all_conns: List[PooledSQLiteConnection] = []
            for bucket in self._registry.values():
                all_conns.extend(bucket)
            self._registry.clear()
            for conn in self._memory_conns.values():
                all_conns.append(conn)
            self._memory_conns.clear()

        local_conns = getattr(self._thread_local, "conns", None)
        if isinstance(local_conns, dict):
            local_conns.clear()

        closed_count = 0
        for conn in all_conns:
            conn.force_close()
            closed_count += 1
        return closed_count


_POOL_LOCK = threading.Lock()
_POOL_INSTANCE: Optional[SQLitePool] = None


def get_sqlite_pool() -> SQLitePool:
    """Returns the process-wide SQLitePool singleton (with atexit teardown)."""
    global _POOL_INSTANCE
    if _POOL_INSTANCE is None:
        with _POOL_LOCK:
            if _POOL_INSTANCE is None:
                pool = SQLitePool()
                atexit.register(pool.close_all)
                _POOL_INSTANCE = pool
    return _POOL_INSTANCE
