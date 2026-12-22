"""
Day 5 unit & integration tests covering all 7 Desktop <-> Web fixes:
  1. Unified Google OAuth config keys (`google_oauth.*` + keyring) in SettingsView.
  2. Gaming Shield `set_override_mode` (replacing broken `set_manual_override`) in `ui/gui.py`.
  3. Web Gaming Shield badge & modal keys (`gaming_shield_active`, `gaming_lite_mode`, `active_game`) in `web/static/app.js`.
  4. Guest invite URL hash protection (`list_guest_tokens()` never copies `/?token=sha256:...`).
  5. Bug Tracker schema alignment (`description`, `category`, `reporter`, `bug_history.json` archiving).
  6. `guest_trial_toggled` signal wired in `ui/gui.py` to live `app.state.allow_guest_trial`.
  7. Ubuntu Live danger button styling (`setProperty("danger", True)` on Stop and Reject buttons).
"""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtWidgets import QApplication, QLabel, QPushButton

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from ui.views.settings_view import SettingsView
from ui.views.ubuntu_live_view import UbuntuLiveView
from ui.views.web_portal_view import WebPortalView


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


# ---------------------------------------------------------------------------
# 1. Unified Google OAuth Config Keys (`google_oauth.*`)
# ---------------------------------------------------------------------------


def test_settings_view_saves_and_loads_unified_google_oauth_keys(qapp, tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps({"google_oauth": {"enabled": False, "client_id": "YOUR_GOOGLE_CLIENT_ID.apps.googleusercontent.com", "client_secret": "YOUR_GOOGLE_CLIENT_SECRET"}}),
        encoding="utf-8",
    )
    keyring_store = {}

    def _fake_set(svc, key, val):
        keyring_store[(svc, key)] = val
        return True

    def _fake_get(svc, key):
        return keyring_store.get((svc, key))

    with patch("ui.views.settings_view.set_secret", side_effect=_fake_set), \
         patch("ui.views.settings_view.get_secret", side_effect=_fake_get):
        view = SettingsView(project_root=str(tmp_path))
        try:
            # Placeholder in config.json must not populate input
            assert view.google_client_id_input.text() == ""

            view.google_client_id_input.setText("99999.apps.googleusercontent.com")
            view.google_client_secret_input.setText("GOCSPX-test-secret")
            view.google_keyring_cb.setChecked(True)
            view._on_save_google_oauth()

            local_data = json.loads((tmp_path / "config.local.json").read_text(encoding="utf-8"))
            assert "google_oauth" in local_data
            assert local_data["google_oauth"]["enabled"] is True
            assert local_data["google_oauth"]["client_id"] == "99999.apps.googleusercontent.com"
            assert local_data["google_oauth"]["client_secret"] == ""
            assert local_data["google_oauth"]["secret_in_keyring"] is True
            assert keyring_store[("libra_google_oauth", "client_id")] == "99999.apps.googleusercontent.com"
            assert keyring_store[("libra_google_oauth", "client_secret")] == "GOCSPX-test-secret"

            # Reloading populates Client ID and Configured badge from unified keys
            view.google_client_id_input.clear()
            view.load_values()
            assert view.google_client_id_input.text() == "99999.apps.googleusercontent.com"
            assert "Configured" in view.oauth_state_badge.text()
        finally:
            view.close()


# ---------------------------------------------------------------------------
# 2. Gaming Shield `set_override_mode` in `ui/gui.py`
# ---------------------------------------------------------------------------


def test_gui_gaming_override_calls_set_override_mode():
    from ui.gui import FuturisticVoiceAssistantUI

    fake_self = SimpleNamespace(
        worker=SimpleNamespace(llm=SimpleNamespace(model_mgr=MagicMock()))
    )
    fake_gov = MagicMock(spec=["set_override_mode"])

    with patch("core.vram_governor.get_vram_governor", return_value=fake_gov):
        FuturisticVoiceAssistantUI._on_gaming_override_changed(fake_self, "on")

    fake_gov.set_override_mode.assert_called_once_with("on")
    fake_self.worker.llm.model_mgr.set_game_mode.assert_called_once_with(True)


# ---------------------------------------------------------------------------
# 3. Web Gaming Shield Modal & Badge Keys in `web/static/app.js`
# ---------------------------------------------------------------------------


def test_web_app_js_uses_backend_gaming_status_keys():
    js_path = os.path.join(PROJECT_ROOT, "web", "static", "app.js")
    src = open(js_path, "r", encoding="utf-8").read()
    assert "g.gaming_shield_active" in src
    assert "g.gaming_lite_mode" in src
    assert "g.active_game" in src
    # Must no longer rely solely on `g.active ?` or `g.detected_game ||`
    assert "g.active ? 'Gaming Lite'" not in src
    assert "escapeHtml(g.detected_game || 'No game running')" not in src


# ---------------------------------------------------------------------------
# 4. Guest Invite URL Hash Protection (`list_guest_tokens()`)
# ---------------------------------------------------------------------------


def test_web_portal_never_copies_hashed_guest_token_and_caches_fresh_token(qapp, tmp_path):
    class _FakeMemory:
        def __init__(self):
            self._tokens = [
                {
                    "token": "sha256:deadbeefcafebabe1234567890",
                    "label": "Old Friend",
                    "expires_at": "2026-12-30 00:00:00",
                    "revoked": False,
                }
            ]

        def list_guest_tokens(self):
            return list(self._tokens)

        def create_guest_token(self, label="Friend", expires_in_days=7):
            raw = "libra_guest_freshraw123456"
            h = "sha256:freshhash999"
            self._tokens.insert(0, {
                "token": h,
                "label": label,
                "expires_at": "2026-12-31 00:00:00",
                "revoked": False,
            })
            return {"token": raw, "token_hash": h, "label": label}

    mem = _FakeMemory()
    view = WebPortalView(memory_provider=lambda: mem, project_root=str(tmp_path))
    try:
        # 1. Pre-existing hashed token from SQLite must NOT expose a Copy URL button
        btns = [b.text() for b in view.findChildren(QPushButton)]
        labels = [l.text() for l in view.findChildren(QLabel)]
        assert "Copy URL" not in btns
        assert any("Hashed" in txt for txt in labels)

        # 2. Creating a fresh invite copies the raw token (never sha256:) and exposes Copy URL for that session
        clipboard = QApplication.clipboard()
        clipboard.clear()
        view.invite_label_input.setText("New Friend")
        view._on_create_invite()
        assert "token=libra_guest_freshraw123456" in clipboard.text()
        assert "sha256:" not in clipboard.text()

        btns_after = [b.text() for b in view.findChildren(QPushButton)]
        assert "Copy URL" in btns_after
    finally:
        view.close()


# ---------------------------------------------------------------------------
# 5. Bug Tracker Schema Alignment (`bug_reports.json` + `bug_history.json`)
# ---------------------------------------------------------------------------


def test_web_portal_bug_tracker_reads_web_schema_and_archives_to_history(qapp, tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    reports_file = logs_dir / "bug_reports.json"
    history_file = logs_dir / "bug_history.json"

    reports_file.write_text(
        json.dumps([
            {
                "id": "bug_101",
                "description": "WebSocket reconnect banner stays stuck after sleep",
                "category": "UI",
                "reporter": "@tester",
                "reporter_email": "tester@example.com",
                "created_at": "2026-12-23 01:00:00",
                "status": "open",
            }
        ]),
        encoding="utf-8",
    )

    view = WebPortalView(project_root=str(tmp_path))
    try:
        labels = [l.text() for l in view.findChildren(QLabel)]
        assert any("WebSocket reconnect banner stays stuck" in txt for txt in labels)
        assert any("UI · OPEN · @tester" in txt for txt in labels)
        assert view.bugs_count_label.text() == "1 open · 1 total"

        # Resolving archives to bug_history.json and removes from bug_reports.json
        view._resolve_bug("bug_101")
        active_after = json.loads(reports_file.read_text(encoding="utf-8"))
        history_after = json.loads(history_file.read_text(encoding="utf-8"))
        assert active_after == []
        assert len(history_after) == 1
        assert history_after[0]["id"] == "bug_101"
        assert history_after[0]["status"] == "resolved"
        assert history_after[0]["resolved_at"]
        assert view.bugs_count_label.text() == "0 open · 1 total"
    finally:
        view.close()


# ---------------------------------------------------------------------------
# 6. `guest_trial_toggled` Signal Wired in `ui/gui.py`
# ---------------------------------------------------------------------------


def test_gui_guest_trial_toggled_updates_live_web_app_state():
    from ui.gui import FuturisticVoiceAssistantUI

    gui_src = open(os.path.join(PROJECT_ROOT, "ui", "gui.py"), "r", encoding="utf-8").read()
    assert "self.web_portal_view.guest_trial_toggled.connect(self._on_guest_trial_toggled)" in gui_src

    fake_app = SimpleNamespace(state=SimpleNamespace(allow_guest_trial=True))
    fake_self = SimpleNamespace(
        worker=SimpleNamespace(web_thread=SimpleNamespace(app=fake_app))
    )

    FuturisticVoiceAssistantUI._on_guest_trial_toggled(fake_self, False)
    assert fake_app.state.allow_guest_trial is False

    FuturisticVoiceAssistantUI._on_guest_trial_toggled(fake_self, True)
    assert fake_app.state.allow_guest_trial is True


# ---------------------------------------------------------------------------
# 7. Ubuntu Live Danger Button Styling (`setProperty("danger", True)`)
# ---------------------------------------------------------------------------


def test_ubuntu_live_danger_buttons_have_danger_property(qapp):
    fake_ctrl = MagicMock()
    view = UbuntuLiveView(controller=fake_ctrl)
    try:
        assert view.stop_task_btn.property("danger") is True
        assert view.reject_btn.property("danger") is True
    finally:
        view.close()
