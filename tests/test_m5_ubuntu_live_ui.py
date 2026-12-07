"""
M5 Verification Tests (F23, F24, F25):
- F23: Zero-reload View-Only toggle (zero setUrl reloads -> never re-prompts VNC password),
       password-dialog-safe DOM input shield JS, origin caching across Snapshot/noVNC switches,
       3-strike offline debounce, and single-load Pop-Out window with synced JS viewOnly
- F24: General Autonomous Task Command Bar ('Run on Ubuntu'), Pause / Pause-After-Step /
       Resume with steering / Take Over / Stop controls, Inline Approval Banner, interactive
       Offload Queue cards, and secondary Quick Actions menu (preserving launch_chrome_btn compat)
- F25: RemoteNodeController v2 autonomous task lifecycle signals & Desktop ui/gui.py glue
       (shared task_client + runner on LocalLLM, scheduled Ubuntu task dispatch, chat approval
       mirroring, and completion summary routing back to Assistant thread)
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QApplication, QWidget

from core.remote_task_client import JobStatus, OffloadJobRecord, RemoteTaskClient
from tools.ubuntu_autonomous_agent import UbuntuAutonomousAgent
from ui.services.remote_node_controller import RemoteNodeController
from ui.views.ubuntu_live_view import UbuntuLiveView, build_novnc_view_only_js


@pytest.fixture(scope="module")
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class FakeWebPage:
    def __init__(self):
        self.bg_colors = []
        self.js_calls: List[str] = []

    def setBackgroundColor(self, color):
        self.bg_colors.append(color)

    def runJavaScript(self, script: str):
        self.js_calls.append(script)


class FakeWebEngineView(QWidget):
    """Lightweight QWebEngineView stand-in for headless Linux verification."""

    loadFinished = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._page = FakeWebPage()
        self.urls_loaded: List[str] = []

    def page(self):
        return self._page

    def setUrl(self, qurl):
        self.urls_loaded.append(qurl.toString())


def _make_configured_controller(tmp_path):
    cfg_path = tmp_path / "config.local.json"
    cfg_path.write_text(
        '{"remote_executor": {"enabled": true, "host": "100.64.0.10", "port": 8790, "novnc_port": 6080, "token": "libra-m5-secret-token-2026"}}',
        encoding="utf-8",
    )
    return RemoteNodeController(project_root=str(tmp_path), auto_poll=False)


# ---------------------------------------------------------------------------
# F23: Zero-Reload View-Only, 3-Strike Debounce & Single-Load Pop-Out
# ---------------------------------------------------------------------------

def test_f23_view_only_toggle_zero_reload_and_popout_sync(qt_app, tmp_path):
    ctrl = _make_configured_controller(tmp_path)
    view = UbuntuLiveView(ctrl, web_engine_cls=FakeWebEngineView, theme="dark")

    # Initial online status loads vnc.html ONCE
    view._on_status_updated({"configured": True, "online": True, "host": "100.64.0.10", "port": 8790})
    assert view.stage_stack.currentIndex() == UbuntuLiveView.PAGE_LIVE
    assert len(view.novnc_view.urls_loaded) == 1
    assert "view_only=1" not in view.novnc_view.urls_loaded[0]

    # Toggle View-Only ON -> OFF -> ON -> OFF: MUST NOT call setUrl() again (zero password re-prompt!)
    js_before = len(view.novnc_view.page().js_calls)
    for expected in (True, False, True, False):
        view.view_only_btn.setChecked(expected)
        qt_app.processEvents()
        assert view._view_only is expected
        assert len(view.novnc_view.urls_loaded) == 1

    js_calls = view.novnc_view.page().js_calls[js_before:]
    assert len(js_calls) >= 4
    assert "window.UI.rfb.viewOnly" in js_calls[0]
    assert "noVNC_credentials_dlg" in js_calls[0]
    assert "libra-view-only-shield" in js_calls[0]

    # Switching novnc -> snapshot -> novnc MUST preserve origin cache (zero reload!)
    view._on_toggle_display_mode()  # -> snapshot
    assert view._display_mode == "snapshot"
    view._on_toggle_display_mode()  # -> novnc
    assert view._display_mode == "novnc"
    assert len(view.novnc_view.urls_loaded) == 1

    # 3-strike offline debounce: 1st & 2nd offline polls stay LIVE; 3rd drops to OFFLINE
    view._on_status_updated({"configured": True, "online": False, "host": "100.64.0.10", "error": "timeout"})
    assert view.stage_stack.currentIndex() == UbuntuLiveView.PAGE_LIVE
    view._on_status_updated({"configured": True, "online": False, "host": "100.64.0.10", "error": "timeout"})
    assert view.stage_stack.currentIndex() == UbuntuLiveView.PAGE_LIVE
    view._on_status_updated({"configured": True, "online": False, "host": "100.64.0.10", "error": "timeout"})
    assert view.stage_stack.currentIndex() == UbuntuLiveView.PAGE_OFFLINE

    # Pop-Out window loads once and syncs View-Only via JS with zero setUrl reloads
    view._on_pop_out()
    qt_app.processEvents()
    pop = view._popout_window
    assert pop is not None
    assert len(pop.web_view.urls_loaded) == 1

    view.view_only_btn.setChecked(True)
    qt_app.processEvents()
    assert len(pop.web_view.urls_loaded) == 1
    assert pop._view_only is True

    view.close()
    ctrl.stop()


# ---------------------------------------------------------------------------
# F24: Autonomous Task Command Bar, Task Controls & Inline Approval Banner
# ---------------------------------------------------------------------------

def test_f24_autonomous_task_bar_controls_approval_and_quick_actions(qt_app, tmp_path):
    ctrl = _make_configured_controller(tmp_path)
    ctrl.submit_autonomous_task = MagicMock(return_value={"job_id": "job_ui_1", "status": "running"})
    ctrl.pause_task = MagicMock(return_value={"status": "paused"})
    ctrl.resume_task = MagicMock(return_value={"status": "running"})
    ctrl.takeover_task = MagicMock(return_value={"status": "user_takeover"})
    ctrl.approve_task = MagicMock(return_value={"status": "running"})
    ctrl.emergency_stop = MagicMock(return_value={"status": "stopped"})

    view = UbuntuLiveView(ctrl, web_engine_cls=FakeWebEngineView, theme="dark")

    # Backward-compatible attributes preserved & Quick Actions menu populated
    for attr in ("launch_chrome_btn", "view_only_btn", "popout_btn", "mode_toggle_btn", "run_task_btn", "task_input"):
        assert hasattr(view, attr)
    assert view.run_task_btn.objectName() == "primary"
    assert view.quick_actions_btn.menu() is not None
    menu_labels = [a.text() for a in view.quick_actions_btn.menu().actions()]
    assert "Open Discord" in menu_labels and "Open WhatsApp" in menu_labels and "Launch Chrome" in menu_labels

    # Submit general autonomous task via Command Bar
    view.task_input.setText("open Discord and type hi")
    view.pause_after_step_chk.setChecked(True)
    view.run_task_btn.click()
    ctrl.submit_autonomous_task.assert_called_once_with(
        "open Discord and type hi",
        pause_after_step=True,
        async_call=True,
    )

    # Pause / Pause After Step / Resume with Steering / Take Over / Stop
    view.pause_btn.click()
    ctrl.pause_task.assert_called_with(after_current_step=False)

    view.pause_step_btn.click()
    ctrl.pause_task.assert_called_with(after_current_step=True)

    view.steer_input.setText("Send in #general")
    view.resume_btn.click()
    ctrl.resume_task.assert_called_with(instruction="Send in #general")

    # Turning on Take Over auto-disables View-Only via JS (no reload)
    view.view_only_btn.setChecked(True)
    view.takeover_btn.setChecked(True)
    assert view._view_only is False
    ctrl.takeover_task.assert_called_with(active=True)

    # Inline Approval Banner appears on approval_requested and resolves on Approve
    assert view.approval_banner.isHidden()
    ctrl.approval_requested.emit({
        "job_id": "job_ui_1",
        "approval_id": "apr_7",
        "tier": "amber",
        "preview": "Send WhatsApp message to 'Mom': \"okay\"",
    })
    qt_app.processEvents()
    assert not view.approval_banner.isHidden()
    assert "AMBER" in view.approval_tier_lbl.text()
    assert "okay" in view.approval_preview_lbl.text()

    view.approve_btn.click()
    ctrl.approve_task.assert_called_once_with("job_ui_1", "apr_7", True)
    assert view.approval_banner.isHidden()

    # Stop triggers emergency_stop
    view.stop_task_btn.click()
    ctrl.emergency_stop.assert_called_once()

    # Offload Queue renders v2 paused/waiting_approval job cards with micro-controls
    view._render_jobs([
        OffloadJobRecord(
            id="job_ui_1",
            title="WhatsApp Mom",
            target_node="Ubuntu",
            status=JobStatus.PAUSED.value,
            current_step=2,
            max_steps=20,
            summary="Paused after step 2",
        )
    ])
    assert view.offload_count_lbl.text() == "1 jobs"

    view.close()
    ctrl.stop()


# ---------------------------------------------------------------------------
# F25: RemoteNodeController Autonomous Flow & Desktop GUI Glue
# ---------------------------------------------------------------------------

def test_f25_controller_autonomous_execution_and_desktop_gui_glue(qt_app, tmp_path):
    ctrl = _make_configured_controller(tmp_path)

    # Wire deterministic fake GUI + runner into controller
    fake_gui = MagicMock()
    fake_gui.is_remote = True
    fake_gui.get_active_window_title.return_value = "WhatsApp"
    fake_gui.list_windows.return_value = []
    fake_gui.capture_screenshot.return_value = None
    fake_gui.launch_app.return_value = {"status": "success"}
    fake_gui.hotkey.return_value = {"status": "success"}
    fake_gui.paste_unicode_text.return_value = {"status": "success"}
    fake_gui.press_key.return_value = {"status": "success"}
    fake_gui.release_all_inputs.return_value = {"status": "success"}

    runner = UbuntuAutonomousAgent(
        gui_control=fake_gui,
        task_client=ctrl.task_client,
        use_llm_planner=False,
        audit_log_path=str(tmp_path / "m5_audit.jsonl"),
        step_delay_sec=0.0,
        wait_poll_sec=0.01,
    )
    ctrl.set_autonomous_runner(runner)

    steps_seen: List[Dict[str, Any]] = []
    approvals_seen: List[Dict[str, Any]] = []
    completed_seen: List[Dict[str, Any]] = []

    ctrl.job_step_updated.connect(lambda jid, rec: steps_seen.append(rec))
    ctrl.approval_requested.connect(
        lambda req: (
            approvals_seen.append(req),
            threading.Thread(
                target=lambda: ctrl.approve_task(req["job_id"], req["approval_id"], True),
                daemon=True,
            ).start(),
        )
    )
    ctrl.job_completed.connect(lambda out: completed_seen.append(out))

    outcome = ctrl.submit_autonomous_task(
        "open Discord and type hi",
        source_session_id="sess_main",
        scheduled_task_id="42",
        async_call=False,
    )
    qt_app.processEvents()

    assert outcome["status"] == JobStatus.COMPLETED.value
    assert len(steps_seen) >= 2
    assert len(approvals_seen) == 1
    assert len(completed_seen) == 1
    assert completed_seen[0]["scheduled_task_id"] == "42"

    # Verify Desktop GUI glue handlers directly on FuturisticVoiceAssistantUI
    from ui.gui import FuturisticVoiceAssistantUI

    fake_ui = FuturisticVoiceAssistantUI.__new__(FuturisticVoiceAssistantUI)
    fake_llm = MagicMock()
    fake_llm.pending_ubuntu_approval = None
    fake_llm.scheduler = MagicMock()
    fake_ui._get_llm = lambda: fake_llm
    fake_ui.active_session_id = "sess_main"
    fake_ui.remote_controller = MagicMock()
    logs: List[tuple] = []
    notifs: List[tuple] = []
    fake_ui.append_log = lambda sender, msg: logs.append((sender, msg))
    fake_ui.show_notification = lambda title, msg: notifs.append((title, msg))

    # Scheduled Ubuntu task due dispatches via remote_controller.submit_autonomous_task
    fake_ui._on_scheduled_ubuntu_task_due({
        "id": 42,
        "task": "Open Discord and type hi",
        "target_env": "ubuntu_task",
        "payload": {"goal": "Open Discord and type hi", "unattended": True},
    })
    fake_ui.remote_controller.submit_autonomous_task.assert_called_once()
    call_kw = fake_ui.remote_controller.submit_autonomous_task.call_args.kwargs
    assert call_kw["unattended"] is True
    assert call_kw["scheduled_task_id"] == "42"

    # Approval mirrored into LocalLLM & Assistant log
    fake_ui._on_ubuntu_approval_for_chat({
        "job_id": outcome["job_id"],
        "approval_id": "apr_99",
        "tier": "amber",
        "preview": "Send Discord message: \"hi\"",
    })
    assert fake_llm.pending_ubuntu_approval is not None
    assert fake_llm.pending_ubuntu_approval["approval_id"] == "apr_99"
    assert any("Approval Needed" in m for _, m in logs)

    # Completion summary logged back to Assistant & persisted to scheduler
    fake_ui._on_ubuntu_job_completed({
        "job_id": outcome["job_id"],
        "status": "completed",
        "summary": "Sent hi on Discord.",
        "scheduled_task_id": "42",
    })
    assert fake_llm.pending_ubuntu_approval is None
    fake_llm.scheduler.record_task_execution.assert_called_once_with(
        42, last_job_id=outcome["job_id"], result_summary="Sent hi on Discord."
    )
    assert any("Sent hi on Discord." in m for _, m in logs)

    ctrl.stop()
