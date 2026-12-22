"""
Project Libra — Friend Web Companion Portal View (F11)

Lets the Owner manage the optional friend-facing website from their Main PC Desktop GUI:
  - View & copy live tunnel URL (`cloudflare_info` / `tailscale_info` / local URL)
  - Toggle 1-click sandboxed Guest Trials (`allow_guest_trial`) on or off
  - Create, copy, and revoke named Guest Invite Links
  - Inspect & resolve friend bug reports (`logs/bug_reports.json`)
  - Explicitly reinforces the security boundary: Ubuntu Live is NEVER exposed on the web
"""

from __future__ import annotations

from datetime import datetime
import json
import os
import tempfile
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.config_manager import load_section, save_local_config_section
from ui.tokens import FONT_MONO, get_palette


class WebPortalView(QWidget):
    """Desktop control center for the embedded friend-facing Web Companion."""

    guest_trial_toggled = pyqtSignal(bool)
    public_url_changed = pyqtSignal(str)

    def __init__(
        self,
        *,
        memory_provider: Optional[Callable[[], Any]] = None,
        url_provider: Optional[Callable[[], str]] = None,
        project_root: Optional[str] = None,
        theme: str = "dark",
        parent=None,
    ):
        super().__init__(parent)
        self._memory_provider = memory_provider
        self._url_provider = url_provider
        self.project_root = project_root or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        self.theme = theme
        self._public_url = "http://127.0.0.1:8765"
        self._session_raw_tokens: Dict[str, str] = {}

        self._init_ui()
        self.apply_theme(theme)
        self.refresh_all()

    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(14)

        # Header
        header = QHBoxLayout()
        t_col = QVBoxLayout()
        t_col.setSpacing(2)
        eyebrow = QLabel("FRIEND-TRY COMPANION PORTAL")
        eyebrow.setProperty("role", "eyebrow")
        title = QLabel("Web Portal")
        title.setProperty("role", "display")
        sub = QLabel(
            "Share a sandboxed chat companion with friends. "
            "Your Ubuntu Live workspace and private desktop tools are strictly blocked on the web."
        )
        sub.setWordWrap(True)
        sub.setProperty("role", "muted")
        t_col.addWidget(eyebrow)
        t_col.addWidget(title)
        t_col.addWidget(sub)
        header.addLayout(t_col, stretch=1)

        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh_all)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        div = QFrame()
        div.setProperty("divider", True)
        root.addWidget(div)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 4, 4, 4)
        layout.setSpacing(16)

        # 1. Live Companion URL & Guest Trial Toggle Card
        url_card = QFrame()
        url_card.setProperty("card", True)
        u_layout = QVBoxLayout(url_card)
        u_layout.setContentsMargins(20, 18, 20, 18)
        u_layout.setSpacing(10)

        u_head = QHBoxLayout()
        u_eyebrow = QLabel("LIVE COMPANION ADDRESS")
        u_eyebrow.setProperty("role", "eyebrow")
        u_head.addWidget(u_eyebrow)
        u_head.addStretch()
        self.tunnel_status_pill = QLabel("LOCAL ONLY")
        self.tunnel_status_pill.setProperty("role", "mono")
        u_head.addWidget(self.tunnel_status_pill)
        self.security_pill = QLabel("Sandboxed · Zero Ubuntu Exposure")
        self.security_pill.setProperty("role", "mono")
        u_head.addWidget(self.security_pill)
        u_layout.addLayout(u_head)

        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.url_display = QLineEdit(self._public_url)
        self.url_display.setPlaceholderText("https://your-host.ts.net (Tailscale Funnel public URL)")
        url_row.addWidget(self.url_display, stretch=1)

        self.save_url_btn = QPushButton("Save URL")
        self.save_url_btn.clicked.connect(self._on_save_public_url)
        url_row.addWidget(self.save_url_btn)

        self.detect_funnel_btn = QPushButton("Auto-Detect")
        self.detect_funnel_btn.clicked.connect(self._on_detect_funnel_url)
        url_row.addWidget(self.detect_funnel_btn)

        self.copy_url_btn = QPushButton("Copy Link")
        self.copy_url_btn.setObjectName("primary")
        self.copy_url_btn.clicked.connect(self._copy_public_url)
        url_row.addWidget(self.copy_url_btn)
        u_layout.addLayout(url_row)

        self.guest_trial_cb = QCheckBox("Allow 1-Click Guest Trial ('Continue as Guest' on the web welcome screen)")
        self.guest_trial_cb.toggled.connect(self._on_guest_trial_toggled)
        u_layout.addWidget(self.guest_trial_cb)

        self.portal_notice = QLabel("")
        self.portal_notice.setProperty("role", "muted")
        self.portal_notice.hide()
        u_layout.addWidget(self.portal_notice)

        layout.addWidget(url_card)

        # 2. Named Guest Invite Links
        inv_card = QFrame()
        inv_card.setProperty("card", True)
        i_layout = QVBoxLayout(inv_card)
        i_layout.setContentsMargins(20, 18, 20, 18)
        i_layout.setSpacing(10)

        i_eyebrow = QLabel("NAMED GUEST INVITE LINKS")
        i_eyebrow.setProperty("role", "eyebrow")
        i_layout.addWidget(i_eyebrow)

        form_row = QHBoxLayout()
        form_row.setSpacing(8)
        self.invite_label_input = QLineEdit()
        self.invite_label_input.setPlaceholderText("Friend's name or label (e.g. Alex)")
        form_row.addWidget(self.invite_label_input, stretch=1)

        self.invite_days_spin = QSpinBox()
        self.invite_days_spin.setRange(1, 30)
        self.invite_days_spin.setValue(7)
        self.invite_days_spin.setSuffix(" days")
        form_row.addWidget(self.invite_days_spin)

        self.create_invite_btn = QPushButton("Create Invite")
        self.create_invite_btn.setObjectName("primary")
        self.create_invite_btn.clicked.connect(self._on_create_invite)
        form_row.addWidget(self.create_invite_btn)
        i_layout.addLayout(form_row)

        self.invites_list_layout = QVBoxLayout()
        self.invites_list_layout.setSpacing(8)
        i_layout.addLayout(self.invites_list_layout)

        layout.addWidget(inv_card)

        # 3. Friend Feedback & Bug Reports
        bugs_card = QFrame()
        bugs_card.setProperty("card", True)
        b_layout = QVBoxLayout(bugs_card)
        b_layout.setContentsMargins(20, 18, 20, 18)
        b_layout.setSpacing(10)

        b_head = QHBoxLayout()
        b_eyebrow = QLabel("FRIEND FEEDBACK & BUG REPORTS")
        b_eyebrow.setProperty("role", "eyebrow")
        b_head.addWidget(b_eyebrow)
        b_head.addStretch()
        self.bugs_count_label = QLabel("0 open")
        self.bugs_count_label.setProperty("role", "mono")
        b_head.addWidget(self.bugs_count_label)
        b_layout.addLayout(b_head)

        self.bugs_list_layout = QVBoxLayout()
        self.bugs_list_layout.setSpacing(8)
        b_layout.addLayout(self.bugs_list_layout)

        layout.addWidget(bugs_card)
        layout.addStretch()

        scroll.setWidget(body)
        root.addWidget(scroll, stretch=1)

    def apply_theme(self, theme: str):
        self.theme = theme
        p = get_palette(theme)
        self.security_pill.setStyleSheet(
            f"color: {p['ok']}; background: {p['ok_soft']}; border: 1px solid {p['border_subtle']}; "
            f"border-radius: 6px; padding: 3px 8px; font-family: {FONT_MONO}; font-size: 11px;"
        )
        self._update_tunnel_pill_style()

    def _update_tunnel_pill_style(self):
        p = get_palette(self.theme)
        is_public = self._public_url.startswith("https://")
        if is_public:
            self.tunnel_status_pill.setText("PUBLIC LIVE")
            self.tunnel_status_pill.setStyleSheet(
                f"color: {p['accent']}; background: {p['accent_soft']}; border: 1px solid {p['border_subtle']}; "
                f"border-radius: 6px; padding: 3px 8px; font-family: {FONT_MONO}; font-size: 11px;"
            )
        else:
            self.tunnel_status_pill.setText("LOCAL ONLY")
            self.tunnel_status_pill.setStyleSheet(
                f"color: {p['text_muted']}; background: {p['bg_elevated']}; border: 1px solid {p['border_subtle']}; "
                f"border-radius: 6px; padding: 3px 8px; font-family: {FONT_MONO}; font-size: 11px;"
            )

    def set_public_url(self, url: str):
        clean = str(url or "").strip()
        if clean:
            if not clean.startswith("http"):
                clean = f"http://{clean}"
            self._public_url = clean.rstrip("/")
            self.url_display.setText(self._public_url)
            self._update_tunnel_pill_style()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_all()

    def refresh_all(self):
        web_cfg = load_section(
            "web_server",
            defaults={"allow_guest_trial": True, "port": 8765, "public_url": ""},
            project_root=self.project_root,
        )
        configured_pub = str(web_cfg.get("public_url") or "").strip()
        port = int(web_cfg.get("port", 8765) or 8765)
        if configured_pub:
            self.set_public_url(configured_pub)
        elif callable(self._url_provider):
            u = self._url_provider()
            if u:
                self.set_public_url(u)
        else:
            self.set_public_url(f"http://127.0.0.1:{port}")

        self.guest_trial_cb.blockSignals(True)
        self.guest_trial_cb.setChecked(bool(web_cfg.get("allow_guest_trial", True)))
        self.guest_trial_cb.blockSignals(False)

        self._refresh_invites()
        self._refresh_bugs()

    def _copy_public_url(self):
        clip = QApplication.clipboard()
        if clip:
            clip.setText(self._public_url)
        self._show_notice("Copied Web Companion link to clipboard.")

    def _show_notice(self, text: str):
        self.portal_notice.setText(text)
        self.portal_notice.show()

    def _on_save_public_url(self):
        raw = self.url_display.text().strip().rstrip("/")
        if raw and not raw.startswith(("http://", "https://")):
            raw = f"https://{raw}"
        try:
            web_cfg = load_section("web_server", defaults={"port": 8765}, project_root=self.project_root)
            port = int(web_cfg.get("port", 8765) or 8765)
            save_local_config_section(
                "web_server",
                {"public_url": raw},
                merge=True,
                project_root=self.project_root,
            )
            effective = raw or f"http://127.0.0.1:{port}"
            self.set_public_url(effective)
            self.public_url_changed.emit(raw)
            self._refresh_invites()
            if raw:
                self._show_notice(f"Saved Tailscale Funnel public URL: {raw}")
            else:
                self._show_notice(f"Cleared public URL. Web Companion is local-only (127.0.0.1:{port}).")
        except Exception as exc:
            self._show_notice(f"Could not save public URL: {exc}")

    def _on_detect_funnel_url(self):
        try:
            from web.server import detect_tailscale_funnel_url

            detected = detect_tailscale_funnel_url(force_refresh=True)
            if detected:
                self.url_display.setText(detected)
                self._on_save_public_url()
            else:
                self._show_notice("No active Tailscale Funnel URL detected. Paste your https://*.ts.net URL and click Save URL.")
        except Exception as exc:
            self._show_notice(f"Tailscale Funnel detection failed: {exc}")

    def _on_guest_trial_toggled(self, enabled: bool):
        try:
            save_local_config_section(
                "web_server",
                {"allow_guest_trial": bool(enabled)},
                merge=True,
                project_root=self.project_root,
            )
            self.guest_trial_toggled.emit(bool(enabled))
            state_str = "enabled" if enabled else "disabled"
            self._show_notice(f"1-Click Guest Trial {state_str} for the Web Companion.")
        except Exception as exc:
            self._show_notice(f"Could not update guest trial setting: {exc}")

    def _clear_layout(self, layout: QVBoxLayout):
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _refresh_invites(self):
        self._clear_layout(self.invites_list_layout)
        mem = self._memory_provider() if callable(self._memory_provider) else None
        tokens: List[Dict[str, Any]] = []
        if mem is not None and hasattr(mem, "list_guest_tokens"):
            try:
                tokens = mem.list_guest_tokens() or []
            except Exception:
                tokens = []

        p = get_palette(self.theme)
        if not tokens:
            lbl = QLabel("No active named guest invite links yet.")
            lbl.setProperty("role", "muted")
            self.invites_list_layout.addWidget(lbl)
            return

        for tok in tokens[:20]:
            row = QFrame()
            row.setObjectName("InviteRow")
            row.setStyleSheet(
                f"QFrame#InviteRow {{ background: {p['bg_input']}; border: 1px solid {p['border_subtle']}; border-radius: 8px; }}"
                f"QFrame#InviteRow QLabel {{ background: transparent; border: none; }}"
            )
            rl = QHBoxLayout(row)
            rl.setContentsMargins(12, 8, 12, 8)
            rl.setSpacing(8)

            info_col = QVBoxLayout()
            info_col.setSpacing(2)
            lbl_name = QLabel(str(tok.get("label") or "Guest"))
            lbl_name.setStyleSheet(f"color: {p['text_primary']}; font-weight: 600; font-size: 13px;")
            exp = str(tok.get("expires_at") or "Active")[:16]
            lbl_meta = QLabel(f"Expires: {exp}")
            lbl_meta.setProperty("role", "muted")
            info_col.addWidget(lbl_name)
            info_col.addWidget(lbl_meta)
            rl.addLayout(info_col, stretch=1)

            raw_token = str(tok.get("token") or "")
            is_hashed = raw_token.startswith("sha256:")
            copyable_token = (
                self._session_raw_tokens.get(raw_token, "")
                if is_hashed
                else raw_token
            )
            if copyable_token and not tok.get("revoked"):
                copy_btn = QPushButton("Copy URL")
                copy_btn.clicked.connect(lambda _checked=False, t=copyable_token: self._copy_invite_token(t))
                rl.addWidget(copy_btn)
            elif is_hashed and not tok.get("revoked"):
                hashed_lbl = QLabel("Hashed (copy on create)")
                hashed_lbl.setProperty("role", "muted")
                rl.addWidget(hashed_lbl)

            tid = tok.get("id") or raw_token
            revoke_btn = QPushButton("Revoked" if tok.get("revoked") else "Revoke")
            revoke_btn.setEnabled(not bool(tok.get("revoked")))
            revoke_btn.setProperty("danger", True)
            revoke_btn.clicked.connect(lambda _checked=False, tok_id=tid: self._revoke_invite(tok_id))
            rl.addWidget(revoke_btn)
            self.invites_list_layout.addWidget(row)

    def _on_create_invite(self):
        mem = self._memory_provider() if callable(self._memory_provider) else None
        if mem is None or not hasattr(mem, "create_guest_token"):
            self._show_notice("Memory service is still initializing.")
            return
        label = self.invite_label_input.text().strip() or "Friend"
        days = int(self.invite_days_spin.value())
        rec = mem.create_guest_token(label=label, expires_in_days=days)
        self.invite_label_input.clear()
        if rec and rec.get("token"):
            tok_hash = str(rec.get("token_hash") or "")
            if tok_hash:
                self._session_raw_tokens[tok_hash] = str(rec["token"])
            self._copy_invite_token(rec["token"])
            self._show_notice(f"Created & copied invite link for '{label}' ({days}d).")
        self._refresh_invites()

    def _copy_invite_token(self, token: str):
        base = self.url_display.text().strip().rstrip("/") or "http://127.0.0.1:8765"
        link = f"{base}/?token={token}"
        clip = QApplication.clipboard()
        if clip:
            clip.setText(link)
        self._show_notice("Copied invite URL to clipboard.")

    def _revoke_invite(self, token_id: Any):
        mem = self._memory_provider() if callable(self._memory_provider) else None
        if mem is not None and hasattr(mem, "revoke_guest_token"):
            try:
                mem.revoke_guest_token(token_id)
            except Exception:
                pass
        self._refresh_invites()

    def _bugs_file_path(self) -> str:
        return os.path.join(self.project_root, "logs", "bug_reports.json")

    def _bugs_history_path(self) -> str:
        return os.path.join(self.project_root, "logs", "bug_history.json")

    @staticmethod
    def _atomic_write_json(path: str, payload: Any) -> None:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".bugs_", suffix=".json", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise

    @staticmethod
    def _format_bug_headline(rep: Dict[str, Any]) -> str:
        raw = str(rep.get("description") or rep.get("title") or rep.get("summary") or "Feedback report").strip()
        first_line = raw.splitlines()[0].strip() if raw else "Feedback report"
        return first_line if len(first_line) <= 90 else (first_line[:87] + "...")

    def _refresh_bugs(self):
        self._clear_layout(self.bugs_list_layout)
        path = self._bugs_file_path()
        hist_path = self._bugs_history_path()
        reports: List[Dict[str, Any]] = []
        resolved_history: List[Dict[str, Any]] = []
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    reports = data
            except Exception:
                reports = []
        if os.path.isfile(hist_path):
            try:
                with open(hist_path, "r", encoding="utf-8") as f:
                    hdata = json.load(f)
                if isinstance(hdata, list):
                    resolved_history = hdata
            except Exception:
                resolved_history = []

        open_count = sum(1 for r in reports if str(r.get("status", "open")).lower() != "resolved")
        total_count = len(reports) + len(resolved_history)
        self.bugs_count_label.setText(f"{open_count} open · {total_count} total")

        p = get_palette(self.theme)
        if not reports:
            lbl = QLabel("No active feedback or bug reports submitted yet.")
            lbl.setProperty("role", "muted")
            self.bugs_list_layout.addWidget(lbl)
            return

        # `web/server.py` prepends newest reports at index 0
        for rep in reports[:15]:
            status = str(rep.get("status") or "open").lower()
            cat_or_sev = str(rep.get("category") or rep.get("severity") or "General").upper()
            reporter = str(rep.get("reporter") or rep.get("reporter_email") or "guest")
            created_at = str(rep.get("created_at") or "")[:16]
            row = QFrame()
            row.setObjectName("BugRow")
            row.setStyleSheet(
                f"QFrame#BugRow {{ background: {p['bg_input']}; border: 1px solid {p['border_subtle']}; border-radius: 8px; }}"
                f"QFrame#BugRow QLabel {{ background: transparent; border: none; }}"
            )
            rl = QHBoxLayout(row)
            rl.setContentsMargins(12, 8, 12, 8)
            rl.setSpacing(10)

            col = QVBoxLayout()
            col.setSpacing(2)
            t = QLabel(self._format_bug_headline(rep))
            t.setStyleSheet(f"color: {p['text_primary']}; font-weight: 600; font-size: 13px;")
            meta_parts = [cat_or_sev, status.upper(), reporter]
            if created_at:
                meta_parts.append(created_at)
            meta = QLabel(" · ".join(meta_parts))
            meta.setProperty("role", "muted")
            col.addWidget(t)
            col.addWidget(meta)
            rl.addLayout(col, stretch=1)

            if status != "resolved":
                res_btn = QPushButton("Mark Resolved")
                rep_id = rep.get("id")
                res_btn.clicked.connect(lambda _c=False, rid=rep_id: self._resolve_bug(rid))
                rl.addWidget(res_btn)
            self.bugs_list_layout.addWidget(row)

    def _resolve_bug(self, bug_id: Any):
        path = self._bugs_file_path()
        hist_path = self._bugs_history_path()
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                reports = json.load(f)
            if not isinstance(reports, list):
                return
            remaining: List[Dict[str, Any]] = []
            newly_resolved: List[Dict[str, Any]] = []
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for r in reports:
                if r.get("id") == bug_id:
                    updated = dict(r)
                    updated["status"] = "resolved"
                    updated["resolved_at"] = now_str
                    newly_resolved.append(updated)
                else:
                    remaining.append(r)
            if newly_resolved:
                history: List[Dict[str, Any]] = []
                if os.path.isfile(hist_path):
                    try:
                        with open(hist_path, "r", encoding="utf-8") as hf:
                            loaded_h = json.load(hf)
                        if isinstance(loaded_h, list):
                            history = loaded_h
                    except Exception:
                        history = []
                self._atomic_write_json(path, remaining)
                self._atomic_write_json(hist_path, newly_resolved + history)
        except Exception:
            pass
        self._refresh_bugs()
