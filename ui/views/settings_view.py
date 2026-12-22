"""
Project Libra — Categorized Desktop Settings View (F11)

Clean flat horizontal dividers (zero triple-nested cards, zero raw JSON editing):
  1. Appearance: Obsidian Linen & Warm Brass (Dark) / Alabaster Folio & Deep Ink (Light)
  2. Profile & Daily Briefing: Display name, City (`profile_city`), Gaming Shield override
  3. Google OAuth (One-Time Setup): Persisted once to local config / OS Keyring
  4. GitHub Issue Sync: Repository + PAT persisted safely without touching auth secrets
  5. Ubuntu Execution Node: Status overview + shortcut button into Ubuntu Live
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core.config_manager import get_secret, load_section, save_local_config_section, set_secret
from ui.tokens import get_palette


class SettingsView(QWidget):
    """Categorized Desktop Settings view backed by atomic core.config_manager."""

    theme_changed = pyqtSignal(str)
    open_ubuntu_live_requested = pyqtSignal()
    profile_updated = pyqtSignal(dict)
    gaming_override_changed = pyqtSignal(str)

    def __init__(
        self,
        *,
        memory_provider: Optional[Callable[[], Any]] = None,
        project_root: Optional[str] = None,
        theme: str = "dark",
        parent=None,
    ):
        super().__init__(parent)
        self._memory_provider = memory_provider
        self.project_root = project_root or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        self.theme = theme

        self._init_ui()
        self.load_values()
        self.apply_theme(theme)

    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(14)

        header = QVBoxLayout()
        header.setSpacing(2)
        eyebrow = QLabel("WORKSTATION PREFERENCES")
        eyebrow.setProperty("role", "eyebrow")
        title = QLabel("Settings")
        title.setProperty("role", "display")
        sub = QLabel("All credentials and local preferences save safely without modifying tracked defaults or overwriting other sections.")
        sub.setWordWrap(True)
        sub.setProperty("role", "muted")
        header.addWidget(eyebrow)
        header.addWidget(title)
        header.addWidget(sub)
        root.addLayout(header)

        top_div = QFrame()
        top_div.setProperty("divider", True)
        root.addWidget(top_div)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 6, 8, 12)
        layout.setSpacing(20)

        # ---- 1. APPEARANCE ----
        sec_app = QVBoxLayout()
        sec_app.setSpacing(10)
        lbl_app = QLabel("APPEARANCE")
        lbl_app.setProperty("role", "eyebrow")
        sec_app.addWidget(lbl_app)

        theme_row = QHBoxLayout()
        theme_desc = QLabel("Color Theme")
        theme_desc.setProperty("role", "secondary")
        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Obsidian Linen & Warm Brass (Dark)", "dark")
        self.theme_combo.addItem("Alabaster Folio & Deep Ink (Light)", "light")
        self.theme_combo.currentIndexChanged.connect(self._on_theme_selected)
        theme_row.addWidget(theme_desc)
        theme_row.addStretch()
        theme_row.addWidget(self.theme_combo)
        sec_app.addLayout(theme_row)
        layout.addLayout(sec_app)
        layout.addWidget(self._make_divider())

        # ---- 2. PROFILE, DAILY BRIEFING & GAMING SHIELD ----
        sec_prof = QVBoxLayout()
        sec_prof.setSpacing(10)
        lbl_prof = QLabel("PROFILE, BRIEFING & GAMING SHIELD")
        lbl_prof.setProperty("role", "eyebrow")
        sec_prof.addWidget(lbl_prof)

        prof_form = QFormLayout()
        prof_form.setSpacing(10)
        self.display_name_input = QLineEdit()
        self.display_name_input.setPlaceholderText("Your name (e.g. Chen Xuan)")
        prof_form.addRow("Display Name", self.display_name_input)

        self.city_input = QLineEdit()
        self.city_input.setPlaceholderText("City for Daily Briefing weather (e.g. Kuala Lumpur)")
        prof_form.addRow("Briefing City", self.city_input)

        self.gaming_combo = QComboBox()
        self.gaming_combo.addItem("Auto-Detect Protected Games", "auto")
        self.gaming_combo.addItem("Force Gaming Light Mode (0 VRAM)", "on")
        self.gaming_combo.addItem("Force Normal Full GPU Mode", "off")
        prof_form.addRow("Gaming Shield", self.gaming_combo)
        sec_prof.addLayout(prof_form)

        prof_btn_row = QHBoxLayout()
        self.profile_status_lbl = QLabel("")
        self.profile_status_lbl.setProperty("role", "muted")
        self.save_profile_btn = QPushButton("Save Profile")
        self.save_profile_btn.setObjectName("primary")
        self.save_profile_btn.clicked.connect(self._on_save_profile)
        prof_btn_row.addWidget(self.profile_status_lbl, stretch=1)
        prof_btn_row.addWidget(self.save_profile_btn)
        sec_prof.addLayout(prof_btn_row)
        layout.addLayout(sec_prof)
        layout.addWidget(self._make_divider())

        # ---- 3. GOOGLE OAUTH (ONE-TIME SETUP) ----
        sec_oauth = QVBoxLayout()
        sec_oauth.setSpacing(10)
        oauth_head = QHBoxLayout()
        lbl_oauth = QLabel("GOOGLE SIGN-IN (ONE-TIME SETUP)")
        lbl_oauth.setProperty("role", "eyebrow")
        self.oauth_state_badge = QLabel("Not configured")
        self.oauth_state_badge.setProperty("role", "mono")
        oauth_head.addWidget(lbl_oauth)
        oauth_head.addStretch()
        oauth_head.addWidget(self.oauth_state_badge)
        sec_oauth.addLayout(oauth_head)

        oauth_note = QLabel("Save your Google OAuth credentials once here — Libra remembers them across restarts so you never have to re-paste them.")
        oauth_note.setWordWrap(True)
        oauth_note.setProperty("role", "muted")
        sec_oauth.addWidget(oauth_note)

        oauth_form = QFormLayout()
        oauth_form.setSpacing(10)
        self.google_client_id_input = QLineEdit()
        self.google_client_id_input.setPlaceholderText("xxxxxx.apps.googleusercontent.com")
        oauth_form.addRow("Client ID", self.google_client_id_input)

        self.google_client_secret_input = QLineEdit()
        self.google_client_secret_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.google_client_secret_input.setPlaceholderText("GOCSPX-... (leave blank to keep saved secret)")
        oauth_form.addRow("Client Secret", self.google_client_secret_input)

        self.google_keyring_cb = QCheckBox("Store Client Secret in OS Keyring when available")
        self.google_keyring_cb.setChecked(True)
        oauth_form.addRow("", self.google_keyring_cb)
        sec_oauth.addLayout(oauth_form)

        oauth_btn_row = QHBoxLayout()
        self.oauth_status_lbl = QLabel("")
        self.oauth_status_lbl.setProperty("role", "muted")
        self.save_oauth_btn = QPushButton("Save Google Sign-In")
        self.save_oauth_btn.setObjectName("primary")
        self.save_oauth_btn.clicked.connect(self._on_save_google_oauth)
        oauth_btn_row.addWidget(self.oauth_status_lbl, stretch=1)
        oauth_btn_row.addWidget(self.save_oauth_btn)
        sec_oauth.addLayout(oauth_btn_row)
        layout.addLayout(sec_oauth)
        layout.addWidget(self._make_divider())

        # ---- 4. GITHUB ISSUE SYNC ----
        sec_gh = QVBoxLayout()
        sec_gh.setSpacing(10)
        lbl_gh = QLabel("GITHUB ISSUE SYNC")
        lbl_gh.setProperty("role", "eyebrow")
        sec_gh.addWidget(lbl_gh)

        gh_form = QFormLayout()
        gh_form.setSpacing(10)
        self.github_repo_input = QLineEdit()
        self.github_repo_input.setPlaceholderText("owner/LibraAi")
        gh_form.addRow("Repository", self.github_repo_input)

        self.github_token_input = QLineEdit()
        self.github_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.github_token_input.setPlaceholderText("ghp_... (leave blank to keep saved token)")
        gh_form.addRow("Access Token", self.github_token_input)
        sec_gh.addLayout(gh_form)

        gh_btn_row = QHBoxLayout()
        self.github_status_lbl = QLabel("")
        self.github_status_lbl.setProperty("role", "muted")
        self.save_github_btn = QPushButton("Save GitHub Sync")
        self.save_github_btn.clicked.connect(self._on_save_github)
        gh_btn_row.addWidget(self.github_status_lbl, stretch=1)
        gh_btn_row.addWidget(self.save_github_btn)
        sec_gh.addLayout(gh_btn_row)
        layout.addLayout(sec_gh)
        layout.addWidget(self._make_divider())

        # ---- 5. UBUNTU EXECUTOR SHORTCUT ----
        sec_ub = QHBoxLayout()
        ub_col = QVBoxLayout()
        ub_col.setSpacing(2)
        lbl_ub = QLabel("UBUNTU EXECUTION NODE (OWNER ONLY)")
        lbl_ub.setProperty("role", "eyebrow")
        self.ubuntu_summary_lbl = QLabel("Configure your private Tailscale Ubuntu server and live desktop viewer.")
        self.ubuntu_summary_lbl.setProperty("role", "muted")
        ub_col.addWidget(lbl_ub)
        ub_col.addWidget(self.ubuntu_summary_lbl)
        sec_ub.addLayout(ub_col, stretch=1)

        self.open_ubuntu_btn = QPushButton("Open Ubuntu Live Setup")
        self.open_ubuntu_btn.clicked.connect(self.open_ubuntu_live_requested.emit)
        sec_ub.addWidget(self.open_ubuntu_btn)
        layout.addLayout(sec_ub)

        layout.addStretch()
        scroll.setWidget(body)
        root.addWidget(scroll, stretch=1)

    def _make_divider(self) -> QFrame:
        f = QFrame()
        f.setProperty("divider", True)
        return f

    def apply_theme(self, theme: str):
        self.theme = theme
        idx = self.theme_combo.findData(theme)
        if idx >= 0:
            self.theme_combo.blockSignals(True)
            self.theme_combo.setCurrentIndex(idx)
            self.theme_combo.blockSignals(False)

    def load_values(self):
        # Unified Google OAuth config (`google_oauth.*` + OS keyring, with legacy `web_server` read fallback)
        oauth_cfg = load_section("google_oauth", project_root=self.project_root)
        web_cfg = load_section("web_server", project_root=self.project_root)
        kr_cid = str(get_secret("libra_google_oauth", "client_id") or "").strip()
        kr_csec = str(get_secret("libra_google_oauth", "client_secret") or "").strip()

        def _non_placeholder(val: Any) -> str:
            s = str(val or "").strip()
            if not s or s.upper().startswith(("YOUR_", "REDACTED", "REPLACE_")):
                return ""
            return s

        cid = (
            _non_placeholder(kr_cid)
            or _non_placeholder(oauth_cfg.get("client_id"))
            or _non_placeholder(web_cfg.get("google_client_id"))
        )
        has_sec = bool(
            _non_placeholder(kr_csec)
            or _non_placeholder(oauth_cfg.get("client_secret"))
            or oauth_cfg.get("secret_in_keyring")
            or _non_placeholder(web_cfg.get("google_client_secret"))
            or web_cfg.get("google_secret_in_keyring")
        )
        self.google_client_id_input.setText(cid)
        self.oauth_state_badge.setText("Configured ✓" if (cid and has_sec) else ("Client ID saved" if cid else "Not configured"))

        # Desktop UI preferences (gaming_override, display_name, briefing_city)
        ui_cfg = load_section("desktop_ui", project_root=self.project_root)
        saved_gaming = str(ui_cfg.get("gaming_override") or "auto").strip().lower()
        g_idx = self.gaming_combo.findData(saved_gaming)
        if g_idx >= 0:
            self.gaming_combo.blockSignals(True)
            self.gaming_combo.setCurrentIndex(g_idx)
            self.gaming_combo.blockSignals(False)

        # GitHub config
        gh_cfg = load_section("github", project_root=self.project_root)
        repo = str(gh_cfg.get("repo") or "").strip()
        if repo and "REDACTED" not in repo:
            self.github_repo_input.setText(repo)

        # Remote executor summary
        rem_cfg = load_section("remote_executor", project_root=self.project_root)
        if rem_cfg.get("enabled") and rem_cfg.get("host"):
            self.ubuntu_summary_lbl.setText(f"Configured node: {rem_cfg.get('label') or 'Ubuntu Executor'} ({rem_cfg.get('host')})")
        else:
            self.ubuntu_summary_lbl.setText("Ubuntu node is not yet connected. Open Ubuntu Live to complete guided setup.")

        # Memory profile preferences (fall back to desktop_ui saved defaults)
        city = str(ui_cfg.get("briefing_city") or "")
        name = str(ui_cfg.get("display_name") or "")
        mem = self._memory_provider() if callable(self._memory_provider) else None
        if mem is not None and hasattr(mem, "get_preference"):
            try:
                city = str(mem.get_preference("profile_city") or city)
                name = str(mem.get_preference("profile_name") or name)
            except Exception:
                pass
        self.city_input.setText(city)
        self.display_name_input.setText(name)

    def _on_theme_selected(self, idx: int):
        chosen = self.theme_combo.itemData(idx)
        if chosen in ("dark", "light"):
            self.theme = chosen
            try:
                save_local_config_section("desktop_ui", {"theme": chosen}, merge=True, project_root=self.project_root)
            except Exception:
                pass
            self.theme_changed.emit(chosen)

    def _on_save_profile(self):
        name = self.display_name_input.text().strip()
        city = self.city_input.text().strip()
        gaming_mode = str(self.gaming_combo.currentData() or "auto")

        mem = self._memory_provider() if callable(self._memory_provider) else None
        if mem is not None and hasattr(mem, "set_preference"):
            try:
                if city:
                    mem.set_preference("profile_city", city)
                if name:
                    mem.set_preference("profile_name", name)
            except Exception:
                pass

        try:
            save_local_config_section(
                "desktop_ui",
                {"display_name": name, "briefing_city": city, "gaming_override": gaming_mode},
                merge=True,
                project_root=self.project_root,
            )
            self.profile_status_lbl.setText("Profile & briefing settings saved.")
            self.profile_updated.emit({"display_name": name, "city": city, "gaming_override": gaming_mode})
            self.gaming_override_changed.emit(gaming_mode)
        except Exception as exc:
            self.profile_status_lbl.setText(f"Could not save profile: {exc}")

    def _on_save_google_oauth(self):
        cid = self.google_client_id_input.text().strip()
        csec = self.google_client_secret_input.text().strip()
        if not cid:
            self.oauth_status_lbl.setText("Enter your Google OAuth Client ID first.")
            return
        use_keyring = self.google_keyring_cb.isChecked()
        if use_keyring:
            set_secret("libra_google_oauth", "client_id", cid)
        updates: Dict[str, Any] = {
            "enabled": True,
            "client_id": cid,
        }
        if csec:
            stored_kr = set_secret("libra_google_oauth", "client_secret", csec) if use_keyring else False
            updates["client_secret"] = "" if stored_kr else csec
            updates["secret_in_keyring"] = stored_kr
        try:
            save_local_config_section("google_oauth", updates, merge=True, project_root=self.project_root)
            self.google_client_secret_input.clear()
            self.oauth_state_badge.setText("Configured ✓")
            self.oauth_status_lbl.setText("Google Sign-In saved permanently.")
        except Exception as exc:
            self.oauth_status_lbl.setText(f"Could not save Google OAuth: {exc}")

    def _on_save_github(self):
        repo = self.github_repo_input.text().strip()
        token = self.github_token_input.text().strip()
        updates: Dict[str, Any] = {"enabled": bool(repo)}
        if repo:
            updates["repo"] = repo
        if token:
            updates["token"] = token
        try:
            save_local_config_section("github", updates, merge=True, project_root=self.project_root)
            self.github_token_input.clear()
            self.github_status_lbl.setText("GitHub issue sync settings saved.")
        except Exception as exc:
            self.github_status_lbl.setText(f"Could not save GitHub config: {exc}")
