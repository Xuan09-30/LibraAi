import os
import sys
import time
import subprocess
import pytest
import psutil
from ui.gui import (
    SINGLETON_MUTEX_NAME,
    acquire_single_instance,
    find_stale_gui_instances,
    terminate_stale_gui_instances,
)


class FakeProcess:
    def __init__(self, pid: int, name: str, cmdline: list[str] | None):
        self.info = {"pid": pid, "name": name, "cmdline": cmdline}


def test_singleton_mutex_name():
    assert SINGLETON_MUTEX_NAME == r"Global\LibraAi_GUI_Singleton"


def test_find_stale_gui_instances_filters_correctly():
    current_pid = 1234
    fake_procs = [
        # 1. Current process (must be excluded)
        FakeProcess(pid=1234, name="python.exe", cmdline=["python.exe", "ui/gui.py"]),
        # 2. Other python running ui/gui.py (must be included)
        FakeProcess(pid=5678, name="pythonw.exe", cmdline=["pythonw.exe", r"C:\LIBRA\LibraAi\ui\gui.py"]),
        # 3. Another python running ui\\gui.py on Windows (must be included)
        FakeProcess(pid=9999, name="python.exe", cmdline=[r"C:\venv\python.exe", "ui\\gui.py"]),
        # 4. Unrelated python running different script (must be excluded)
        FakeProcess(pid=4321, name="pythonw.exe", cmdline=["pythonw.exe", "other_script.py"]),
        # 5. Access denied / None cmdline (must be skipped, not raise)
        FakeProcess(pid=7777, name="python.exe", cmdline=None),
        # 6. Empty cmdline list (must be skipped)
        FakeProcess(pid=8888, name="python.exe", cmdline=[]),
        # 7. Non-python process with ui/gui.py in cmdline (must be excluded)
        FakeProcess(pid=6666, name="notepad.exe", cmdline=["notepad.exe", "ui/gui.py"]),
    ]

    stale = find_stale_gui_instances(current_pid=current_pid, process_iter=fake_procs)
    assert set(stale) == {5678, 9999}


def test_find_stale_gui_instances_current_process_only():
    current_pid = 1234
    fake_procs = [
        FakeProcess(pid=1234, name="pythonw.exe", cmdline=["pythonw.exe", "ui/gui.py"])
    ]
    stale = find_stale_gui_instances(current_pid=current_pid, process_iter=fake_procs)
    assert stale == []


def test_terminate_stale_gui_instances_swallows_exceptions():
    # Calling with non-existent PIDs should not raise
    count = terminate_stale_gui_instances([99999998, 99999999])
    assert count == 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows mutex singleton is win32 specific")
def test_acquire_single_instance_same_process_idempotent():
    unique_name = f"Local\\TestMutex_SameProcess_{os.getpid()}_{time.time()}"
    first = acquire_single_instance(unique_name)
    assert first is True
    # Calling with the same name in the same process must return True
    second = acquire_single_instance(unique_name)
    assert second is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows mutex singleton is win32 specific")
def test_acquire_single_instance_denied_when_held_by_another_process():
    unique_name = f"Local\\TestMutex_Conflict_{os.getpid()}_{time.time()}"

    # Child python script that creates and holds the mutex
    holder_code = f"""
import sys, time, ctypes
from ctypes import wintypes
kernel32 = ctypes.windll.kernel32
kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
handle = kernel32.CreateMutexW(None, False, {repr(unique_name)})
sys.stdout.write("READY\\n")
sys.stdout.flush()
time.sleep(5)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Wait until the holder child announces it has created the mutex
        line = proc.stdout.readline()
        assert "READY" in line

        # Attempt to acquire the same mutex from our test process: must fail
        acquired = acquire_single_instance(unique_name)
        assert acquired is False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
