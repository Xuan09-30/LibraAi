"""
Unit tests for `[CodeReloader]` silent Windows auto-restart, path filtering,
multi-file debouncing, `py_compile` syntax gating, and `--wait-pid` / silent flags.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.code_reloader import CodeChangeHandler, CodeReloader


def test_default_debounce_is_in_safe_quiet_window():
    cb = MagicMock()
    handler = CodeChangeHandler(cb)
    reloader = CodeReloader(os.getcwd(), cb)
    assert 2.0 <= handler.debounce_sec <= 2.5
    assert 2.0 <= reloader.debounce_sec <= 2.5


def test_reloader_ignores_non_desktop_paths(tmp_path):
    cb = MagicMock()
    handler = CodeChangeHandler(cb, debounce_sec=2.0, root_dir=str(tmp_path))

    ignored_paths = [
        tmp_path / "pi_node" / "intent_handler.py",
        tmp_path / "pi_node" / "pc_handoff.py",
        tmp_path / "remote_node" / "sub_brain.py",
        tmp_path / "tests" / "test_voice_capture_and_whisper_guards.py",
        tmp_path / "docs" / "example.py",
        tmp_path / "ROADMAP.md",
    ]
    for p in ignored_paths:
        assert handler._is_relevant_path(str(p)) is False, f"Expected ignored path: {p}"

    watched_paths = [
        tmp_path / "core" / "llm.py",
        tmp_path / "ui" / "gui.py",
        tmp_path / "web" / "server.py",
        tmp_path / "tools" / "camera_tool.py",
    ]
    for p in watched_paths:
        assert handler._is_relevant_path(str(p)) is True, f"Expected watched path: {p}"


def test_reloader_aborts_on_syntax_broken_py_file(tmp_path, caplog):
    cb = MagicMock()
    handler = CodeChangeHandler(cb, debounce_sec=0.05, root_dir=str(tmp_path))
    handler._start_time = time.time() - 10.0

    broken_file = tmp_path / "core" / "broken_mod.py"
    broken_file.parent.mkdir(parents=True, exist_ok=True)
    broken_file.write_text("def broken(:\n    pass\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="core.code_reloader"):
        handler._debounce(str(broken_file))
        time.sleep(0.20)

    cb.assert_not_called()
    warn_text = " ".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)
    assert "broken_mod.py" in warn_text


def test_reloader_debounces_multi_file_burst_and_aborts_if_any_file_invalid(tmp_path):
    cb = MagicMock()
    handler = CodeChangeHandler(cb, debounce_sec=0.15, root_dir=str(tmp_path))
    handler._start_time = time.time() - 10.0

    f1 = tmp_path / "core" / "mod_a.py"
    f2 = tmp_path / "core" / "mod_b.py"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f1.write_text("def broken(:\n    return 1\n", encoding="utf-8")
    f2.write_text("def ok():\n    return 2\n", encoding="utf-8")

    # Both modified within debounce window: even though f2 is valid, f1 is broken -> must abort!
    handler._debounce(str(f1))
    time.sleep(0.03)
    handler._debounce(str(f2))
    time.sleep(0.30)

    cb.assert_not_called()


def test_reloader_debounces_multi_file_valid_burst_into_single_restart(tmp_path):
    calls: list[str] = []
    handler = CodeChangeHandler(lambda p: calls.append(p), debounce_sec=0.15, root_dir=str(tmp_path))
    handler._start_time = time.time() - 10.0

    f1 = tmp_path / "core" / "a.py"
    f2 = tmp_path / "core" / "b.py"
    f3 = tmp_path / "web" / "c.py"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f3.parent.mkdir(parents=True, exist_ok=True)
    f1.write_text("X = 1\n", encoding="utf-8")
    f2.write_text("Y = 2\n", encoding="utf-8")
    f3.write_text("Z = 3\n", encoding="utf-8")

    handler._debounce(str(f1))
    time.sleep(0.04)
    handler._debounce(str(f2))
    time.sleep(0.04)
    handler._debounce(str(f3))
    time.sleep(0.30)

    assert len(calls) == 1
    assert calls[0] == str(f3)


def test_windows_relaunch_uses_pythonw_and_detached_no_window_flags(tmp_path):
    from ui.gui import get_detached_relaunch_popen_kwargs, resolve_windows_pythonw

    venv_scripts = tmp_path / "venv" / "Scripts"
    venv_scripts.mkdir(parents=True, exist_ok=True)
    pythonw = venv_scripts / "pythonw.exe"
    pythonw.write_bytes(b"")
    python_exe = venv_scripts / "python.exe"
    python_exe.write_bytes(b"")

    resolved = resolve_windows_pythonw(
        project_root=str(tmp_path),
        current_executable=str(python_exe),
        platform="win32",
    )
    assert resolved.lower().endswith("pythonw.exe")
    assert Path(resolved) == pythonw

    popen_kwargs = get_detached_relaunch_popen_kwargs(project_root=str(tmp_path), platform="win32")
    assert popen_kwargs["close_fds"] is True
    assert popen_kwargs["stdin"] is subprocess.DEVNULL
    assert popen_kwargs["stdout"] is subprocess.DEVNULL
    assert popen_kwargs["stderr"] is subprocess.DEVNULL

    expected_flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    )
    assert popen_kwargs["creationflags"] == expected_flags


def test_build_relaunch_command_preserves_wait_pid_and_silent_flags(tmp_path):
    from ui.gui import build_relaunch_command, parse_wait_pid, should_start_silent

    venv_scripts = tmp_path / "venv" / "Scripts"
    venv_scripts.mkdir(parents=True, exist_ok=True)
    (venv_scripts / "pythonw.exe").write_bytes(b"")

    # Silent restart (minimized / tray / gaming mode)
    cmd_silent = build_relaunch_command(
        project_root=str(tmp_path),
        argv=["ui/gui.py", "--custom-flag", "--wait-pid", "999", "--reload-count=2", "--restarted-silent"],
        current_pid=43210,
        reload_count=3,
        trigger_filename="server.py",
        reload_time_str="01:45:00",
        silent=True,
        platform="win32",
    )
    assert cmd_silent[0].lower().endswith("pythonw.exe")
    assert "--custom-flag" in cmd_silent
    assert "--restarted-silent" in cmd_silent
    assert parse_wait_pid(cmd_silent) == 43210
    assert should_start_silent(cmd_silent) is True
    assert "--reload-count=3" in cmd_silent
    assert "--reloaded-from=server.py" in cmd_silent
    assert "999" not in cmd_silent

    # Visible non-gaming restart
    cmd_visible = build_relaunch_command(
        project_root=str(tmp_path),
        argv=["ui/gui.py", "--hidden", "--wait-pid=888"],
        current_pid=55555,
        reload_count=1,
        trigger_filename="gui.py",
        reload_time_str="01:46:00",
        silent=False,
        platform="win32",
    )
    assert should_start_silent(cmd_visible) is False
    assert parse_wait_pid(cmd_visible) == 55555
    assert "888" not in cmd_visible


def test_wait_for_pid_exit_and_single_instance_retry():
    from ui.gui import acquire_single_instance_with_retry, wait_for_pid_exit

    # PID exits on 3rd poll
    checks = iter([True, True, False])
    exited = wait_for_pid_exit(
        98765,
        timeout_sec=1.0,
        poll_interval=0.01,
        pid_exists_fn=lambda pid: next(checks, False),
    )
    assert exited is True

    # Single-instance mutex succeeds on 3rd try after parent releases it
    attempts = iter([False, False, True])
    acquired = acquire_single_instance_with_retry(
        name="Local\\TestRetryMutex",
        timeout_sec=1.0,
        poll_interval=0.01,
        acquire_fn=lambda name: next(attempts, True),
    )
    assert acquired is True


def test_restart_application_spawns_silent_detached_child_and_logs_pid(tmp_path, monkeypatch, capsys):
    from ui.gui import FuturisticVoiceAssistantUI

    # Create dummy venv/Scripts/pythonw.exe inside tmp_path
    venv_scripts = tmp_path / "venv" / "Scripts"
    venv_scripts.mkdir(parents=True, exist_ok=True)
    (venv_scripts / "pythonw.exe").write_bytes(b"")
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr("ui.gui.PROJECT_ROOT", str(tmp_path))

    # Build lightweight fake instance without initializing full Qt widgets
    fake_self = SimpleNamespace(
        reload_count=1,
        anti_cheat_safe_mode=True,  # Gaming Mode active -> must trigger silent restart
        worker=None,
        isVisible=lambda: True,
        isMinimized=lambda: False,
        update_version_display=MagicMock(),
        append_log=MagicMock(),
        _teardown_subsystems=MagicMock(),
    )

    spawned: list[tuple] = []

    class _FakeChild:
        pid = 77777

    def _fake_popen(cmd, **kwargs):
        spawned.append((cmd, kwargs))
        return _FakeChild()

    exit_codes: list[int] = []

    with patch("ui.gui.subprocess.Popen", side_effect=_fake_popen), \
         patch("ui.gui.QApplication.quit"), \
         patch("ui.gui.os._exit", side_effect=lambda code: exit_codes.append(code)):
        FuturisticVoiceAssistantUI.restart_application(fake_self, str(tmp_path / "core" / "llm.py"))

    assert len(spawned) == 1
    cmd, kwargs = spawned[0]
    assert cmd[0].lower().endswith("pythonw.exe")
    assert "--restarted-silent" in cmd
    assert "--wait-pid" in cmd
    assert str(os.getpid()) in cmd
    assert kwargs["close_fds"] is True
    if sys.platform == "win32":
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert kwargs["creationflags"] & subprocess.DETACHED_PROCESS
        assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
    assert exit_codes == [0]

    captured = capsys.readouterr().out
    assert "77777" in captured
    assert "pythonw.exe" in captured.lower()
