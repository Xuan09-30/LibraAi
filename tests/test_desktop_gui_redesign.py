"""
M4 Primary Desktop PyQt6 GUI Redesign & Owner-Only Ubuntu Live Verification Suite (F11, F12, F13).
Runs headlessly under QT_QPA_PLATFORM=offscreen.
"""

from __future__ import annotations

import io
import json
import os
import sys
from unittest.mock import MagicMock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["LIBRA_TEST_MODE"] = "1"

import pytest
from PIL import Image
from PyQt6.QtWidgets import QApplication, QWidget

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.briefing import BriefingAndWorkspaces
from core.memory import SemanticMemory
from core.remote_task_client import ExecutionTarget, JobStatus, RemoteTaskClient
from ui.gui import FuturisticVoiceAssistantUI, MainWindowHotkeyThread, VoiceAssistantWorker
from ui.memory_vault_widget import MemoryVaultPanel, MemoryVaultWidget
from ui.services.remote_node_controller import RemoteNodeController
from ui.spotlight_bar import GlobalHotkeyThread, SpotlightBar
from ui.tokens import get_palette, get_shared_qss, load_tokens
from ui.views.briefing_view import DailyBriefingView
from ui.views.settings_view import SettingsView
from ui.views.ubuntu_live_view import UbuntuLiveView


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication(["pytest-libra-desktop"])
    yield app


def test_f11_editorial_tokens_and_qss_zero_slop():
    tokens = load_tokens()
    dark = get_palette("dark")
    light = get_palette("light")
    assert dark["bg_canvas"] == "#141210"
    assert dark["accent"] == "#e1a347"
    assert light["bg_canvas"] == "#f8f6f2"
    assert light["accent"] == "#b1641a"

    qss_dark = get_shared_qss("dark").lower()
    qss_light = get_shared_qss("light").lower()
    for banned in ("#a855f7", "#c084fc", "#818cf8", "#6366f1", "#9333ea", "#00f2fe", "#00ffcc", "#00d2ff", "#38bdf8"):
        assert banned not in qss_dark
        assert banned not in qss_light
    assert tokens["version"] == "12.0.0"


def test_f11_main_window_six_views_theme_and_contracts(qt_app):
    win = FuturisticVoiceAssistantUI(start_worker=False)
    try:
        # All 6 workspace views wired into nav rail & view stack
        assert set(win.nav_buttons.keys()) == {
            "assistant",
            "ubuntu_live",
            "briefing",
            "vault",
            "web_portal",
            "settings",
        }
        assert win.acceptDrops() is True
        assert hasattr(win, "input_box") and win.input_box is not None
        assert hasattr(win, "attach_btn") and win.attach_btn is not None
        assert hasattr(win, "mute_btn") and win.mute_btn is not None
        assert hasattr(win, "subtitle_label") and win.subtitle_label is not None
        assert hasattr(win, "version_label") and win.version_label is not None
        assert "RTX 5060 Ti" not in win.stat_box.text()

        # Switch across all 6 views cleanly without errors
        for key in ("ubuntu_live", "briefing", "vault", "web_portal", "settings", "assistant"):
            win.switch_view(key)
            assert win.view_stack.currentIndex() == win._view_index[key]

        # Theme toggle dark <-> light works cleanly
        win.apply_theme("light")
        assert win.theme == "light"
        win.apply_theme("dark")
        assert win.theme == "dark"

        # Text submission + mute contract
        win.input_box.setText("Hello Libra desktop")
        win.submit_typed_text()
        assert "USER:" in win.subtitle_label.text()
        win.toggle_mute(True)
        assert "MUTED" in win.mute_btn.text()
        win.toggle_mute(False)
        assert "Audio" in win.mute_btn.text()
    finally:
        win._quit_application()
        win.close()


def test_f12_ubuntu_live_guided_setup_preserves_web_auth_and_pauses_when_hidden(qt_app, tmp_path):
    # Pre-seed config.json + config.local.json with existing web_server auth secrets
    (tmp_path / "config.json").write_text(
        json.dumps({"web_server": {"host": "127.0.0.1", "port": 8765}, "remote_executor": {"enabled": False}}),
        encoding="utf-8",
    )
    (tmp_path / "config.local.json").write_text(
        json.dumps({"web_server": {"google_client_id": "keep-id", "google_client_secret": "keep-secret"}}),
        encoding="utf-8",
    )

    mock_llm = MagicMock()
    mock_llm.reload_remote_executor.return_value = {"mode": "remote", "online": False}

    ctrl = RemoteNodeController(
        project_root=str(tmp_path),
        llm_provider=lambda: mock_llm,
        snapshot_interval_ms=400,
        auto_poll=False,
    )
    view = UbuntuLiveView(controller=ctrl, web_engine_cls=None, theme="dark")
    try:
        # Unconfigured -> Guided Setup Form shown (page 0), zero raw config.local.json jargon
        assert view.stage_stack.currentIndex() == UbuntuLiveView.PAGE_SETUP

        # Fill Guided Setup Form and save
        view.label_input.setText("My Ubuntu Rig")
        view.host_input.setText("100.64.0.12")
        view.port_input.setValue(8790)
        view.novnc_port_input.setValue(6080)
        view.cdp_port_input.setValue(9222)
        view.token_input.setText("super_secret_ubuntu_token_99")
        view.keyring_checkbox.setChecked(False)
        view.enabled_checkbox.setChecked(True)

        res = view._on_save_and_connect()
        assert res["ok"] is True
        mock_llm.reload_remote_executor.assert_called_once()

        # Verify web_server auth secrets in config.local.json were NOT wiped!
        local_data = json.loads((tmp_path / "config.local.json").read_text(encoding="utf-8"))
        assert local_data["web_server"]["google_client_id"] == "keep-id"
        assert local_data["web_server"]["google_client_secret"] == "keep-secret"
        assert local_data["remote_executor"]["host"] == "100.64.0.12"
        assert local_data["remote_executor"]["enabled"] is True

        # Verify visibility-aware snapshot polling pauses when view hides
        ctrl.set_snapshot_mode(True)
        ctrl.set_active_view(True)
        assert ctrl.is_snapshot_polling_active() is True
        ctrl.set_active_view(False)
        assert ctrl.is_snapshot_polling_active() is False

        # Verify JPEG snapshot frame renders onto canvas
        img = Image.new("RGB", (320, 180), color=(225, 163, 71))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        view._on_frame_received(buf.getvalue())
        assert view.stage_stack.currentIndex() == UbuntuLiveView.PAGE_LIVE
        assert view._last_pixmap is not None and not view._last_pixmap.isNull()

        # Verify Action Feed & Offload Job Queue render records
        ctrl.record_action({"action": "click", "detail": "Clicked Search bar", "ok": True})
        assert len(ctrl.get_recent_actions()) >= 1
        job = ctrl.task_client.create_job(title="Analyze Logs on Ubuntu", target=ExecutionTarget.UBUNTU_REMOTE)
        assert job.status == JobStatus.QUEUED.value
        view._render_jobs(ctrl.list_jobs())
        assert "1 jobs" in view.offload_count_lbl.text()
    finally:
        ctrl.stop()
        view.close()


def test_f11_memory_vault_excludes_guest_namespaces(qt_app, tmp_path):
    with patch("core.memory.SemanticMemory.sync_all_to_vault_markdown"), \
         patch("core.memory.SemanticMemory.start_vault_watchdog"):
        mem = SemanticMemory(db_filename=":memory:")
        mem.vault_dir = str(tmp_path)
        mem.upsert_semantic_fact("user", "preferred_language", "Python 3.12", category="work", pinned=True)
        mem.upsert_semantic_fact("user:guest-1234@guest.libra.local", "note", "Guest private note", category="general", pinned=False)

        panel = MemoryVaultPanel(memory=mem, theme="dark")
        try:
            facts = panel._fetch_host_facts()
            values = [f["value"] for f in facts]
            assert "Python 3.12" in values
            assert "Guest private note" not in values
        finally:
            panel.close()


def test_f11_briefing_view_renders_unified_card_without_blocking(qt_app, tmp_path):
    with patch("core.memory.SemanticMemory.sync_all_to_vault_markdown"), \
         patch("core.memory.SemanticMemory.start_vault_watchdog"):
        mem = SemanticMemory(db_filename=":memory:")
        eng = BriefingAndWorkspaces(memory=mem, scheduler=None, monitor=None, llm=None)
        view = DailyBriefingView(briefing_provider=lambda: eng, memory_provider=lambda: mem, theme="dark")
        try:
            sample_card = {
                "date": "2026-12-06",
                "city": "Kuala Lumpur",
                "cached": True,
                "bullets": [
                    "• Kuala Lumpur weather sensor is currently offline.",
                    "• Local workstation vitals healthy (CPU 18%, RAM 40%).",
                    "• Working tree clean with 0 overdue reminders.",
                ],
                "spoken_text": "Good morning. Your workstation is healthy.",
                "telemetry": {
                    "weather": {"available": False, "city": "Kuala Lumpur", "temp_c": None, "rain_chance": None, "condition": ""},
                    "hardware": {"available": True, "cpu_percent": 18.0, "ram_percent": 40.0, "gpu_temp_c": None, "nvme_free_gb": 220.0},
                    "git": {"available": True, "branch": "main", "dirty_count": 0, "summary": "Clean"},
                    "reminders": {"available": True, "count": 0, "items": []},
                },
            }
            view._render_card(sample_card)
            assert "Kuala Lumpur" in view.meta_label.text()
            assert view.weather_tile[1].text() == "Unavailable"
            assert "CPU 18%" in view.hardware_tile[1].text()
            assert view.listen_btn.isEnabled() is True
        finally:
            view.close()


def test_f13_spotlight_threading_and_portable_bat(qt_app):
    # Verify SpotlightBar imports threading cleanly and exposes Gaming Shield model selector
    import ui.spotlight_bar as sb_mod
    assert hasattr(sb_mod, "threading")

    sb = SpotlightBar(theme="dark")
    try:
        model_name, opts = sb._resolve_ollama_model_and_options()
        assert isinstance(model_name, str) and len(model_name) > 0
        assert isinstance(opts, dict)
    finally:
        sb.cleanup()
        sb.close()

    # Verify start_libra.bat is portable (uses %~dp0, zero hardcoded drive paths)
    bat_text = (open(os.path.join(PROJECT_ROOT, "start_libra.bat"), encoding="utf-8").read())
    assert "%~dp0" in bat_text
    assert "C:\\Users\\chenx" not in bat_text
    assert "E:\\" not in bat_text


def test_f11_web_portal_public_url_save_and_clear(qt_app, tmp_path):
    from ui.views.web_portal_view import WebPortalView
    from core.config_manager import load_section

    (tmp_path / "config.json").write_text('{"web_server": {"port": 8765, "public_url": ""}}', encoding="utf-8")
    view = WebPortalView(project_root=str(tmp_path), theme="dark")
    emitted = []
    view.public_url_changed.connect(lambda val: emitted.append(val))
    try:
        assert not hasattr(view, "public_tunnel_cb")
        assert view.tunnel_status_pill.text() == "LOCAL ONLY"

        view.url_display.setText("https://libra-beta.note-loggerhead.ts.net/")
        view._on_save_public_url()
        assert emitted == ["https://libra-beta.note-loggerhead.ts.net"]
        cfg = load_section("web_server", project_root=str(tmp_path))
        assert cfg.get("public_url") == "https://libra-beta.note-loggerhead.ts.net"
        assert view.tunnel_status_pill.text() == "PUBLIC LIVE"

        view.url_display.setText("")
        view._on_save_public_url()
        assert emitted == ["https://libra-beta.note-loggerhead.ts.net", ""]
        assert view.tunnel_status_pill.text() == "LOCAL ONLY"
    finally:
        view.close()

