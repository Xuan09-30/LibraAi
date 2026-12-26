"""
Day 22 Verification Tests — SQLite WAL Pool, Per-Thread Connection Reuse,
Cross-Consumer Init Tracking, Concurrency Stress & Kokoro CUDA Lock.
"""

from __future__ import annotations

import gc
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import numpy as np
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.habit_learner import HabitLearner
from core.kokoro_tts import KokoroTTS
from core.memory import SemanticMemory
from core.scheduler import ReminderEngine
from core.sqlite_pool import PooledSQLiteConnection, SQLitePool, get_sqlite_pool


def _patch_memory_side_effects(monkeypatch):
    """Avoid network/embedding/watchdog overhead in unit/concurrency tests."""
    monkeypatch.setattr(SemanticMemory, "embed_text", lambda self, _t: [0.0] * getattr(self, "dim", 768))
    monkeypatch.setattr(SemanticMemory, "start_vault_watchdog", lambda self: None)
    monkeypatch.setattr(SemanticMemory, "sync_all_to_vault_markdown", lambda self: None)
    monkeypatch.setattr(SemanticMemory, "sync_fact_to_vault_markdown", lambda self, _id: None)


def test_sqlite_pool_pragmas_and_per_thread_reuse(tmp_path):
    pool = SQLitePool()
    db_file = str(tmp_path / "pragmas.db")

    try:
        conn1 = pool.get_connection(db_file)
        conn2 = pool.get_connection(db_file)
        assert isinstance(conn1, PooledSQLiteConnection)
        assert conn1 is conn2

        assert conn1.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn1.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
        # synchronous=NORMAL is 1
        assert conn1.execute("PRAGMA synchronous;").fetchone()[0] == 1
        assert conn1.execute("PRAGMA cache_size;").fetchone()[0] == -8000
        # temp_store=MEMORY is 2
        assert conn1.execute("PRAGMA temp_store;").fetchone()[0] == 2

        other_ids = []

        def _worker():
            c = pool.get_connection(db_file)
            other_ids.append(id(c))
            assert c.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=5.0)
        assert len(other_ids) == 1
        assert other_ids[0] != id(conn1)
    finally:
        closed = pool.close_db(db_file)
        assert closed >= 2


def test_pooled_connection_close_rolls_back_dangling_transaction(tmp_path):
    pool = SQLitePool()
    db_file = str(tmp_path / "rollback.db")

    try:
        conn = pool.get_connection(db_file)
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        conn.commit()

        # Start an uncommitted transaction and call close() without commit
        conn.execute("INSERT INTO items (name) VALUES (?)", ("uncommitted_row",))
        assert conn.in_transaction is True
        conn.close()

        # Handle stays open and uncommitted transaction was rolled back
        assert conn.in_transaction is False
        rows = conn.execute("SELECT name FROM items").fetchall()
        assert rows == []
    finally:
        pool.close_db(db_file)


def test_init_key_runs_once_even_after_earlier_consumer_opened_same_db(tmp_path, monkeypatch):
    _patch_memory_side_effects(monkeypatch)
    pool = get_sqlite_pool()
    db_file = str(tmp_path / "shared_init.db")

    try:
        # 1. Pool-level test: first consumer opens with init_fn=None
        c_first = pool.get_connection(db_file)
        init_calls = []

        def _custom_init(conn):
            init_calls.append(id(conn))

        c_second = pool.get_connection(db_file, init_key="custom_ext", init_fn=_custom_init)
        c_third = pool.get_connection(db_file, init_key="custom_ext", init_fn=_custom_init)
        assert c_first is c_second is c_third
        assert len(init_calls) == 1

        # 2. Real consumer test: ReminderEngine opens DB first on this thread,
        # then SemanticMemory opens the exact same DB on this thread and still gets sqlite_vec loaded.
        rem = ReminderEngine(db_filename=db_file)
        rem_res = rem.add_reminder("drink water", "in 10 minutes", dry_run=False)
        assert rem_res["success"] is True

        mem = SemanticMemory(db_path=db_file, vault_dir=str(tmp_path / "vault"))
        fid = mem.remember_fact("User prefers green tea", category="user_fact", user_email="host@libra.local", role="host")
        assert fid > 0

        conn = pool.get_connection(db_file)
        assert "sqlite_vec" in conn.applied_inits
    finally:
        pool.close_db(db_file)


def test_semantic_memory_del_does_not_close_shared_file_pool(tmp_path, monkeypatch):
    _patch_memory_side_effects(monkeypatch)
    pool = get_sqlite_pool()
    db_file = str(tmp_path / "shared_del.db")

    try:
        mem_keep = SemanticMemory(db_path=db_file, vault_dir=str(tmp_path / "vault"))
        mem_temp = SemanticMemory(db_path=db_file, vault_dir=str(tmp_path / "vault"))

        conn_before = pool.get_connection(db_file)
        del mem_temp
        gc.collect()

        # Shared handle MUST remain open and usable after temporary instance GC
        conn_after = pool.get_connection(db_file)
        assert conn_after is conn_before
        fid = mem_keep.remember_fact("Persistent host preference", user_email="host@libra.local", role="host")
        assert fid > 0

        # Explicit .close() closes the DB cleanly
        mem_keep.close()
        assert os.path.abspath(db_file) not in pool._registry
    finally:
        pool.close_db(db_file)


def test_memory_db_supports_cross_thread_access_and_busy_timeout():
    pool = SQLitePool()
    try:
        c_mem = pool.get_connection(":memory:")
        assert c_mem.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
        c_mem.execute("CREATE TABLE t (v TEXT)")
        c_mem.execute("INSERT INTO t (v) VALUES ('ok')")
        c_mem.commit()

        results = []

        def _read_mem():
            c2 = pool.get_connection(":memory:")
            results.append(c2.execute("SELECT v FROM t").fetchall())

        t = threading.Thread(target=_read_mem)
        t.start()
        t.join(timeout=5.0)
        assert results == [[("ok",)]]
    finally:
        pool.close_db(":memory:")

    rem = ReminderEngine(db_filename=":memory:")
    hab = HabitLearner(db_path=":memory:", user_md_path=os.devnull)
    assert rem._get_connection().execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
    assert hab._get_connection().execute("PRAGMA busy_timeout;").fetchone()[0] == 5000


def test_concurrent_reads_writes_across_memory_scheduler_habits_zero_lock_errors(tmp_path, monkeypatch):
    _patch_memory_side_effects(monkeypatch)
    pool = get_sqlite_pool()
    db_file = str(tmp_path / "concurrent_shared.db")
    vault_dir = str(tmp_path / "vault")

    try:
        mem = SemanticMemory(db_path=db_file, vault_dir=vault_dir)
        rem = ReminderEngine(db_filename=db_file)
        hab = HabitLearner(db_path=db_file, user_md_path=str(tmp_path / "USER.md"))

        errors = []
        lock = threading.Lock()

        def _worker(worker_id: int):
            try:
                for step in range(8):
                    fid = mem.remember_fact(
                        f"Host concurrent fact w{worker_id}_s{step}",
                        category="user_fact",
                        user_email="host@libra.local",
                        role="host",
                    )
                    assert fid > 0
                    _ = mem.recall_relevant(f"w{worker_id}_s{step}", limit=2, user_email="host@libra.local")

                    r = rem.add_reminder(f"Task w{worker_id}_{step}", "in 30 minutes", dry_run=False)
                    assert r["success"] is True
                    _ = rem.list_pending_reminders()

                    hab.record_action("open_app", f"app_{worker_id}")
                    _ = hab.get_proactive_suggestion("open_app", f"app_{worker_id}")
            except Exception as exc:
                with lock:
                    errors.append(f"worker {worker_id}: {exc!r}")

        with ThreadPoolExecutor(max_workers=12) as ex:
            futures = [ex.submit(_worker, idx) for idx in range(12)]
            for fut in futures:
                fut.result()

        assert errors == [], f"Unexpected SQLite concurrency errors: {errors}"
        assert len(rem.list_pending_reminders()) == 12 * 8
    finally:
        pool.close_db(db_file)


def test_concurrent_multi_tenant_isolation_under_wal_pool(tmp_path, monkeypatch):
    _patch_memory_side_effects(monkeypatch)
    pool = get_sqlite_pool()
    db_file = str(tmp_path / "tenant_wal.db")
    vault_dir = str(tmp_path / "vault")

    try:
        mem = SemanticMemory(db_path=db_file, vault_dir=vault_dir)
        mem.create_session(session_id="host-local-1", title="Host Local", client_scope="local_desktop", user_email="alice@example.com")
        mem.create_session(session_id="alice-web-1", title="Alice Web", client_scope="remote_web", user_email="alice@example.com")
        host_exclusive_id = mem.remember_fact(
            "Host exclusive gateway secret",
            category="user_fact",
            user_email="host@libra.local",
            role="host",
        )
        host_shared_id = mem.remember_fact(
            "Shared wording fact",
            category="user_fact",
            user_email="host@libra.local",
            role="host",
        )
        assert host_exclusive_id > 0 and host_shared_id > 0

        errors = []

        def _tenant_worker(idx: int):
            try:
                user = "alice@example.com" if idx % 2 == 0 else "bob@example.com"
                mem.remember_fact(f"Private note for {user} #{idx}", category="user_fact", user_email=user, role="guest")
                # Guest trying to claim host's exact fact content must not hijack host ownership
                mem.remember_fact("Shared wording fact", category="user_fact", user_email=user, role="guest")

                summary = mem.get_profile_summary(limit=30, user_email=user)
                for item in summary:
                    assert "Host exclusive gateway secret" not in item
                    other = "bob@example.com" if user == "alice@example.com" else "alice@example.com"
                    assert other not in item

                recalled = mem.recall_relevant("gateway secret", limit=5, user_email=user)
                assert all("Host exclusive gateway secret" not in r["content"] for r in recalled)

                alice_sessions = mem.list_sessions(user_email="alice@example.com")
                assert all(s["client_scope"] != "local_desktop" for s in alice_sessions)
                assert all(s["session_id"] != "host-local-1" for s in alice_sessions)
            except Exception as exc:
                errors.append(repr(exc))

        with ThreadPoolExecutor(max_workers=8) as ex:
            futures = [ex.submit(_tenant_worker, i) for i in range(16)]
            for fut in futures:
                fut.result()

        assert errors == []

        host_summary = mem.get_profile_summary(limit=30, user_email="host@libra.local")
        assert all("Private note for alice" not in item and "Private note for bob" not in item for item in host_summary)

        conn = mem._get_connection()
        row = conn.execute("SELECT user_email, category FROM facts WHERE id = ?", (host_shared_id,)).fetchone()
        assert row[0] == "host@libra.local"
        assert "alice@example.com" not in (row[1] or "")
        assert "bob@example.com" not in (row[1] or "")
    finally:
        pool.close_db(db_file)


def test_kokoro_tts_synthesize_stream_serializes_concurrent_callers_and_speak_is_reentrant():
    tts = KokoroTTS(lazy_load=True)

    state_lock = threading.Lock()
    state = {"in_flight": 0, "max_in_flight": 0, "calls": 0}

    def _fake_pipeline(text, voice="af_heart", speed=1.0):
        with state_lock:
            state["in_flight"] += 1
            state["max_in_flight"] = max(state["max_in_flight"], state["in_flight"])
            state["calls"] += 1
        try:
            time.sleep(0.025)
            yield ("gs", "ps", np.array([0.1, -0.1, 0.2], dtype=np.float32))
        finally:
            with state_lock:
                state["in_flight"] -= 1

    tts.pipeline = _fake_pipeline

    def _synth_worker(idx: int):
        chunks = list(tts.synthesize_stream(f"Hello worker {idx}"))
        assert len(chunks) == 1
        assert len(chunks[0]) > 0

    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = [ex.submit(_synth_worker, i) for i in range(6)]
        for fut in futures:
            fut.result()

    assert state["calls"] == 6
    assert state["max_in_flight"] == 1

    # Also verify speak() re-entering self._lock -> synthesize_stream() does not deadlock
    written = []

    class _FakeStream:
        def write(self, data):
            written.append(data)

        def stop_stream(self):
            pass

        def close(self):
            pass

    class _FakePyAudio:
        def open(self, **_kwargs):
            return _FakeStream()

        def terminate(self):
            pass

    fake_pyaudio_mod = type("FakePyAudioMod", (), {"PyAudio": _FakePyAudio, "paInt16": 8})
    with patch.dict(sys.modules, {"pyaudio": fake_pyaudio_mod}):
        assert tts.speak("Re-entrant lock check") is True
    assert len(written) == 1
