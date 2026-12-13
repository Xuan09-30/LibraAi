"""
Milestone 1 Verification Suite (F1-F6):
  - F1: VoiceAssistantWorker no longer crashes with UnboundLocalError: is_game_active on typed prompts;
        Gaming Shield chatter suppression applies strictly to voice input, never typed messages.
  - F2: Optional voice/audio init failures degrade cleanly to Text Chat mode; voice_msg=None guarded;
        loop exceptions recover without killing the worker thread.
  - F3: submit_typed_text detects stopped/dead worker and updates truthful worker status states.
  - F5: + New Thread & multi-session switching persist and restore messages across threads and pass
        session_id into SupervisorHub.execute().
  - F6: SettingsView restores desktop_ui.gaming_override and recognizes google_secret_in_keyring=True.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LIBRA_TEST_MODE", "1")

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from PyQt6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


def test_f1_f2_worker_processes_typed_prompt_without_voice_and_bypasses_gaming_shield(qt_app, tmp_path):
    """
    Runs the real VoiceAssistantWorker.run() with missing voice subsystems AND Gaming Mode active,
    verifying typed prompts succeed (zero UnboundLocalError, zero Gaming Shield suppression,
    voice_msg=None handled safely, and active session_id forwarded to SupervisorHub.execute).
    """
    from core.memory import SemanticMemory
    import ui.gui as gui_mod

    with patch("core.memory.SemanticMemory.sync_all_to_vault_markdown"), \
         patch("core.memory.SemanticMemory.start_vault_watchdog"):
        mem = SemanticMemory(db_filename=":memory:")
        mem.vault_dir = str(tmp_path)

    executed_calls = []
    done_evt = threading.Event()

    class FakeVRAMGov:
        def register_listener(self, _cb):
            pass

        def is_gaming_lite_mode(self):
            return True  # Gaming Shield ON — typed prompts MUST still go through!

        def get_status_snapshot(self, query_gpu=False):
            return {"status_line": "Gaming Light Active"}

    class FakeLLM:
        def __init__(self):
            self.memory = mem
            self.vram_governor = FakeVRAMGov()
            self.window_engine = None
            self.scheduler = None
            self.idle_daemon = None
            self.missed_reminders = []
            self.tts = None
            self.stt = None

    class FakeSupervisor:
        def __init__(self, llm=None):
            self.llm = llm

        def execute(self, prompt, *, client_scope="local_desktop", session_id=None, input_source="text", stt_meta=None):
            executed_calls.append({
                "prompt": prompt,
                "session_id": session_id,
                "input_source": input_source,
            })
            if len(executed_calls) == 1:
                return {"action": "chat", "voice_response": "Hello from Libra Desktop!"}
            # Second prompt tests voice_msg=None guard
            done_evt.set()
            return {"action": "chat", "voice_response": None}

    worker = gui_mod.VoiceAssistantWorker()
    worker.mute_tts = True
    logs = []
    worker.log_received.connect(lambda sender, msg: logs.append((sender, msg)))

    worker.set_active_session("desktop_custom_42")
    assert worker.submit_text("hello libra check status", session_id="desktop_custom_42") is True
    assert worker.submit_text("second turn with null voice") is True

    with patch("core.llm.LocalLLM", FakeLLM), \
         patch("core.orchestrator.SupervisorHub", FakeSupervisor), \
         patch("web.server.start_web_server_thread", side_effect=RuntimeError("skip web in unit test")):
        t = threading.Thread(target=worker.run, daemon=True)
        t.start()
        assert done_evt.wait(timeout=6.0), f"Worker did not process typed prompts! logs={logs}"
        time.sleep(0.15)
        worker.stop()
        t.join(timeout=3.0)
        qt_app.processEvents()

    assert len(executed_calls) == 2
    assert executed_calls[0]["prompt"] == "hello libra check status"
    assert executed_calls[0]["session_id"] == "desktop_custom_42"
    assert executed_calls[0]["input_source"] == "text"
    assert executed_calls[1]["session_id"] == "desktop_custom_42"
    assert any(sender == "LIBRA" and "Hello from Libra Desktop!" in msg for sender, msg in logs)
    assert any(sender == "LIBRA" and "Understood." in msg for sender, msg in logs)
    assert not any("Suppressed in-game chatter" in msg for _, msg in logs)


def test_f3_f5_desktop_new_thread_switching_and_dead_worker_feedback(qt_app, tmp_path):
    """Verifies + New Thread creates a thread, clears view, switches cleanly, and dead worker shows error feedback."""
    from core.memory import SemanticMemory
    from ui.gui import FuturisticVoiceAssistantUI

    with patch("core.memory.SemanticMemory.sync_all_to_vault_markdown"), \
         patch("core.memory.SemanticMemory.start_vault_watchdog"):
        mem = SemanticMemory(db_filename=":memory:")
        mem.vault_dir = str(tmp_path)
        mem.create_session(session_id="default", title="Main Workstation Thread", client_scope="local_desktop", user_email="")
        mem.add_session_message("default", "user", "First message in main thread")
        mem.add_session_message("default", "assistant", "Reply in main thread")

        win = FuturisticVoiceAssistantUI()
        win.memory = mem
        win._refresh_desktop_sessions(active_id="default")
        try:
            # Switch to default and verify history loads
            win.switch_session("default")
            assert "First message in main thread" in win.terminal.toPlainText()
            assert "Reply in main thread" in win.terminal.toPlainText()

            # Click + New Thread -> clears conversation, creates new session, updates combo
            new_sid = win.create_new_session()
            assert new_sid != "default"
            assert win.active_session_id == new_sid
            assert "First message in main thread" not in win.terminal.toPlainText()
            assert win.assistant_view.session_combo.currentData() == new_sid

            # Add message to new thread, switch back to default, then return
            mem.add_session_message(new_sid, "user", "Isolated thread prompt")
            win.switch_session("default")
            assert "First message in main thread" in win.terminal.toPlainText()
            assert "Isolated thread prompt" not in win.terminal.toPlainText()

            win.switch_session(new_sid)
            assert "Isolated thread prompt" in win.terminal.toPlainText()

            # Dead worker feedback: submit_text returning False must show error state & not drop silently
            fake_dead = MagicMock()
            fake_dead.submit_text.return_value = False
            win.worker = fake_dead
            win.input_box.setText("ping dead worker")
            win.submit_typed_text()
            assert "Error" in win.stat_box.text()
            assert "ping dead worker" in win.terminal.toPlainText()
        finally:
            win.close()
            mem.close()


def test_f6_settings_view_restores_gaming_override_and_keyring_oauth(qt_app, tmp_path):
    """SettingsView.load_values must restore desktop_ui.gaming_override and treat google_secret_in_keyring as Configured."""
    from core.config_manager import save_local_config_section
    from ui.views.settings_view import SettingsView

    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    save_local_config_section("desktop_ui", {"gaming_override": "on", "display_name": "Chen"}, project_root=str(tmp_path))
    save_local_config_section(
        "web_server",
        {"google_client_id": "12345.apps.googleusercontent.com", "google_client_secret": "", "google_secret_in_keyring": True},
        project_root=str(tmp_path),
    )

    view = SettingsView(project_root=str(tmp_path), theme="dark")
    try:
        assert view.gaming_combo.currentData() == "on"
        assert "Configured" in view.oauth_state_badge.text()
        assert view.display_name_input.text() == "Chen"
    finally:
        view.close()
