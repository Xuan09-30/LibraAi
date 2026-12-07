"""
Project Libra — Exclusive Owner-Only Desktop Ubuntu Live Workspace (F12)

Lives EXCLUSIVELY inside the Owner's Main PC PyQt6 Desktop GUI (never exposed on
the friend-facing website). Provides:
  - Dual-mode Live Desktop Viewer:
      1. Interactive noVNC via QWebEngineView (with View-Only lock toggle)
      2. Native throttled HTTP JPEG Snapshot Stream fallback (auto-pauses when hidden)
  - Toolbar: Launch Chrome, Reconnect, View-Only toggle, Mode toggle, Pop-Out second
    monitor window, Fullscreen, Setup, Activity & Offload Queue toggle
  - Guided Setup Form: Host IP, Executor Port, noVNC Port, CDP Port, Token (with OS
    keyring option), Enable toggle, Test Connection, and Save & Connect (hot-reloads
    LocalLLM without restart and ZERO raw config-file jargon!)
  - Offline Recovery Card with 1-click Retry & copyable Ubuntu server commands
  - Collapsible right-hand Activity & Offload Queue drawer backed by RemoteTaskClient
    and OffloadJobRecord for upcoming Main PC -> Ubuntu AI task offloading
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.remote_task_client import OffloadJobRecord
from ui.services.remote_node_controller import RemoteNodeController
from ui.tokens import FONT_DISPLAY, FONT_MONO, get_palette, get_shared_qss


class UbuntuPopOutWindow(QMainWindow):
    """Dedicated resizable second-monitor viewer window for Ubuntu Live."""

    def __init__(self, controller: RemoteNodeController, web_engine_cls: Any = None, theme: str = "dark", parent=None):
        super().__init__(parent)
        self.controller = controller
        self._web_engine_cls = web_engine_cls
        self.theme = theme
        self.setWindowTitle("Ubuntu Live — Project Libra (Second Monitor)")
        self.resize(1180, 740)
        self.setStyleSheet(get_shared_qss(theme))

        central = QWidget(self)
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        bar = QHBoxLayout()
        self.info_label = QLabel("Ubuntu Live · Pop-Out Monitor")
        self.info_label.setProperty("role", "eyebrow")
        bar.addWidget(self.info_label)
        bar.addStretch()

        self.refresh_btn = QPushButton("Reconnect")
        self.refresh_btn.clicked.connect(self.reload_stream)
        bar.addWidget(self.refresh_btn)

        self.fs_btn = QPushButton("Fullscreen")
        self.fs_btn.clicked.connect(self._toggle_fullscreen)
        bar.addWidget(self.fs_btn)
        layout.addLayout(bar)

        self.canvas_label = QLabel("Waiting for Ubuntu desktop frames...")
        self.canvas_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas_label.setProperty("role", "muted")
        self.canvas_label.setStyleSheet("background: #171513; border-radius: 10px;")

        self.web_view = None
        if web_engine_cls is not None and web_engine_cls is not QWidget:
            try:
                wv = web_engine_cls()
                if hasattr(wv, "page"):
                    pg = wv.page()
                    if pg is not None and hasattr(pg, "setBackgroundColor"):
                        pg.setBackgroundColor(QColor("#141210"))
                self.web_view = wv
                layout.addWidget(self.web_view, stretch=1)
            except Exception:
                self.web_view = None

        if self.web_view is None:
            layout.addWidget(self.canvas_label, stretch=1)
            self.controller.frame_received.connect(self.update_snapshot_frame)

        self.reload_stream()

    def reload_stream(self, view_only: bool = False):
        if self.web_view is not None and hasattr(self.web_view, "setUrl"):
            url = self.controller.get_novnc_url(view_only=view_only)
            if url:
                self.web_view.setUrl(QUrl(url))
        else:
            self.controller.request_snapshot()

    def update_snapshot_frame(self, raw_bytes: bytes):
        if not raw_bytes or self.web_view is not None:
            return
        pm = QPixmap()
        if pm.loadFromData(raw_bytes):
            scaled = pm.scaled(
                self.canvas_label.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.canvas_label.setPixmap(scaled)

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            self.fs_btn.setText("Fullscreen")
        else:
            self.showFullScreen()
            self.fs_btn.setText("Exit Fullscreen")


class UbuntuLiveView(QWidget):
    """Owner-Only Main PC Desktop view for monitoring & operating the remote Ubuntu execution node."""

    PAGE_SETUP = 0
    PAGE_OFFLINE = 1
    PAGE_LIVE = 2

    def __init__(
        self,
        controller: RemoteNodeController,
        *,
        web_engine_cls: Any = None,
        theme: str = "dark",
        parent=None,
    ):
        super().__init__(parent)
        self.controller = controller
        self._web_engine_cls = web_engine_cls
        self.theme = theme
        self._view_only = False
        self._has_webengine = bool(web_engine_cls is not None and web_engine_cls is not QWidget)
        self._display_mode = "novnc" if self._has_webengine else "snapshot"
        self._last_pixmap: Optional[QPixmap] = None
        self._popout_window: Optional[UbuntuPopOutWindow] = None
        self._setup_forced = False

        self._init_ui()
        self._connect_signals()
        self.load_form_from_config()
        self.apply_theme(theme)

        # Initial page state based on config (no blocking network call in __init__)
        if self.controller.is_configured():
            self.stage_stack.setCurrentIndex(self.PAGE_OFFLINE)
            self.status_badge.setText("Checking node...")
        else:
            self.stage_stack.setCurrentIndex(self.PAGE_SETUP)
            self.status_badge.setText("Setup Needed")

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(12)

        # 1. Header Row
        header = QHBoxLayout()
        header.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        eyebrow = QLabel("OWNER DESKTOP ONLY · PRIVATE TAILSCALE NODE")
        eyebrow.setProperty("role", "eyebrow")
        title = QLabel("Ubuntu Live")
        title.setProperty("role", "display")
        title_col.addWidget(eyebrow)
        title_col.addWidget(title)
        header.addLayout(title_col)

        header.addStretch()

        self.sys_info_label = QLabel("Not connected")
        self.sys_info_label.setProperty("role", "mono")
        header.addWidget(self.sys_info_label)

        self.status_badge = QLabel("Setup Needed")
        self.status_badge.setObjectName("UbuntuStatusBadge")
        header.addWidget(self.status_badge)

        root.addLayout(header)

        # 2. Control Toolbar
        toolbar_frame = QFrame()
        toolbar_frame.setProperty("card", True)
        tb = QHBoxLayout(toolbar_frame)
        tb.setContentsMargins(12, 8, 12, 8)
        tb.setSpacing(8)

        self.launch_chrome_btn = QPushButton("Launch Chrome")
        self.launch_chrome_btn.setObjectName("primary")
        self.launch_chrome_btn.clicked.connect(self._on_launch_chrome)
        tb.addWidget(self.launch_chrome_btn)

        self.reconnect_btn = QPushButton("Reconnect")
        self.reconnect_btn.clicked.connect(self._on_reconnect)
        tb.addWidget(self.reconnect_btn)

        self.view_only_btn = QPushButton("View-Only: Off")
        self.view_only_btn.setCheckable(True)
        self.view_only_btn.setToolTip("Toggle between Interactive remote control and View-Only monitoring")
        self.view_only_btn.toggled.connect(self._on_view_only_toggled)
        tb.addWidget(self.view_only_btn)

        self.mode_toggle_btn = QPushButton("Mode: Live noVNC" if self._has_webengine else "Mode: Snapshot Stream")
        self.mode_toggle_btn.setToolTip("Switch between embedded noVNC and native JPEG snapshot stream")
        self.mode_toggle_btn.clicked.connect(self._on_toggle_display_mode)
        tb.addWidget(self.mode_toggle_btn)

        tb.addStretch()

        self.popout_btn = QPushButton("Pop Out")
        self.popout_btn.setToolTip("Open Ubuntu Live in a separate window for a second monitor")
        self.popout_btn.clicked.connect(self._on_pop_out)
        tb.addWidget(self.popout_btn)

        self.fullscreen_btn = QPushButton("Fullscreen")
        self.fullscreen_btn.clicked.connect(self._on_toggle_fullscreen)
        tb.addWidget(self.fullscreen_btn)

        self.setup_btn = QPushButton("Setup")
        self.setup_btn.clicked.connect(self.show_setup_form)
        tb.addWidget(self.setup_btn)

        self.drawer_toggle_btn = QPushButton("Activity && Offload")
        self.drawer_toggle_btn.setCheckable(True)
        self.drawer_toggle_btn.setChecked(True)
        self.drawer_toggle_btn.toggled.connect(self._on_toggle_drawer)
        tb.addWidget(self.drawer_toggle_btn)

        root.addWidget(toolbar_frame)

        # 3. Body: Stage Stack (Left) + Collapsible Activity & Offload Drawer (Right)
        body = QHBoxLayout()
        body.setSpacing(14)

        self.stage_stack = QStackedWidget()
        self.stage_stack.addWidget(self._build_setup_page())    # 0
        self.stage_stack.addWidget(self._build_offline_page())  # 1
        self.stage_stack.addWidget(self._build_live_page())     # 2
        body.addWidget(self.stage_stack, stretch=7)

        self.activity_drawer = self._build_activity_drawer()
        self.activity_drawer.setFixedWidth(315)
        body.addWidget(self.activity_drawer, stretch=0)

        root.addLayout(body, stretch=1)

    def _build_setup_page(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer = QWidget()
        outer_layout = QVBoxLayout(outer)
        outer_layout.setContentsMargins(0, 4, 0, 4)

        card = QFrame()
        card.setProperty("card", True)
        card.setMaximumWidth(660)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(14)

        eyebrow = QLabel("GUIDED CONNECTION SETUP")
        eyebrow.setProperty("role", "eyebrow")
        title = QLabel("Connect Your Ubuntu Execution Node")
        title.setStyleSheet(f"font-family: {FONT_DISPLAY}; font-size: 20px; font-weight: 600;")
        desc = QLabel(
            "Point Libra to your private Ubuntu server over Tailscale. "
            "Your credentials are stored locally on this workstation without touching your other authentication settings, "
            "and Ubuntu Live is never exposed on the friend-facing website."
        )
        desc.setWordWrap(True)
        desc.setProperty("role", "secondary")

        layout.addWidget(eyebrow)
        layout.addWidget(title)
        layout.addWidget(desc)

        div = QFrame()
        div.setProperty("divider", True)
        layout.addWidget(div)

        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.label_input = QLineEdit()
        self.label_input.setPlaceholderText("Ubuntu Executor")
        form.addRow("Node Label", self.label_input)

        self.host_input = QLineEdit()
        self.host_input.setPlaceholderText("Tailscale IP or hostname (e.g. 100.x.y.z)")
        form.addRow("Ubuntu Host IP", self.host_input)

        ports_row = QHBoxLayout()
        ports_row.setSpacing(8)
        self.port_input = QSpinBox()
        self.port_input.setRange(1, 65535)
        self.port_input.setValue(8790)
        self.port_input.setPrefix("API ")

        self.novnc_port_input = QSpinBox()
        self.novnc_port_input.setRange(1, 65535)
        self.novnc_port_input.setValue(6080)
        self.novnc_port_input.setPrefix("noVNC ")

        self.cdp_port_input = QSpinBox()
        self.cdp_port_input.setRange(1, 65535)
        self.cdp_port_input.setValue(9222)
        self.cdp_port_input.setPrefix("CDP ")

        ports_row.addWidget(self.port_input)
        ports_row.addWidget(self.novnc_port_input)
        ports_row.addWidget(self.cdp_port_input)
        form.addRow("Service Ports", ports_row)

        token_row = QHBoxLayout()
        token_row.setSpacing(6)
        self.token_input = QLineEdit()
        self.token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_input.setPlaceholderText("Paste executor access token (leave blank to keep saved token)")
        self.reveal_token_btn = QPushButton("Show")
        self.reveal_token_btn.setCheckable(True)
        self.reveal_token_btn.toggled.connect(self._toggle_token_visibility)
        token_row.addWidget(self.token_input, stretch=1)
        token_row.addWidget(self.reveal_token_btn)
        form.addRow("Access Token", token_row)

        self.keyring_checkbox = QCheckBox("Store access token in OS Keyring when available")
        self.keyring_checkbox.setChecked(True)
        form.addRow("", self.keyring_checkbox)

        self.enabled_checkbox = QCheckBox("Enable Ubuntu Executor for remote desktop && offload tasks")
        self.enabled_checkbox.setChecked(True)
        form.addRow("", self.enabled_checkbox)

        layout.addLayout(form)

        self.setup_feedback_label = QLabel("")
        self.setup_feedback_label.setWordWrap(True)
        self.setup_feedback_label.hide()
        layout.addWidget(self.setup_feedback_label)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self.test_conn_btn = QPushButton("Test Connection")
        self.test_conn_btn.clicked.connect(self._on_test_connection)
        btn_row.addWidget(self.test_conn_btn)

        btn_row.addStretch()

        self.cancel_setup_btn = QPushButton("Back to Live View")
        self.cancel_setup_btn.clicked.connect(self._on_cancel_setup)
        btn_row.addWidget(self.cancel_setup_btn)

        self.save_connect_btn = QPushButton("Save && Connect")
        self.save_connect_btn.setObjectName("primary")
        self.save_connect_btn.clicked.connect(self._on_save_and_connect)
        btn_row.addWidget(self.save_connect_btn)

        layout.addLayout(btn_row)

        outer_layout.addWidget(card, alignment=Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        outer_layout.addStretch()
        scroll.setWidget(outer)
        return scroll

    def _build_offline_page(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame()
        card.setProperty("card", True)
        card.setMaximumWidth(600)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(28, 26, 28, 26)
        layout.setSpacing(14)

        eyebrow = QLabel("CONNECTION RECOVERY")
        eyebrow.setProperty("role", "eyebrow")
        self.offline_title = QLabel("Ubuntu Node Is Currently Offline")
        self.offline_title.setStyleSheet(f"font-family: {FONT_DISPLAY}; font-size: 20px; font-weight: 600;")
        self.offline_detail = QLabel(
            "Unable to reach your Ubuntu executor over Tailscale. Make sure the server is awake and the executor service is running."
        )
        self.offline_detail.setWordWrap(True)
        self.offline_detail.setProperty("role", "secondary")

        layout.addWidget(eyebrow)
        layout.addWidget(self.offline_title)
        layout.addWidget(self.offline_detail)

        self.cmd_box = QLabel("bash remote_node/start_ubuntu_executor.sh\ntailscale status")
        self.cmd_box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.cmd_box)

        actions = QHBoxLayout()
        actions.setSpacing(10)

        self.retry_btn = QPushButton("Retry Connection")
        self.retry_btn.setObjectName("primary")
        self.retry_btn.clicked.connect(self._on_reconnect)
        actions.addWidget(self.retry_btn)

        self.copy_cmd_btn = QPushButton("Copy Start Command")
        self.copy_cmd_btn.clicked.connect(self._on_copy_start_cmd)
        actions.addWidget(self.copy_cmd_btn)

        self.edit_setup_btn = QPushButton("Edit Connection")
        self.edit_setup_btn.clicked.connect(self.show_setup_form)
        actions.addWidget(self.edit_setup_btn)

        actions.addStretch()
        layout.addLayout(actions)

        outer.addWidget(card)
        return page

    def _build_live_page(self) -> QWidget:
        container = QFrame()
        container.setProperty("stage", True)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        self.viewer_stack = QStackedWidget()

        # Sub-page 0: Native JPEG Snapshot Stream
        snap_page = QWidget()
        snap_layout = QVBoxLayout(snap_page)
        snap_layout.setContentsMargins(0, 0, 0, 0)
        snap_layout.setSpacing(6)

        self.snapshot_label = QLabel("Waiting for live Ubuntu desktop snapshot...")
        self.snapshot_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.snapshot_label.setProperty("role", "muted")
        self.snapshot_label.setMinimumHeight(320)
        snap_layout.addWidget(self.snapshot_label, stretch=1)

        self.snapshot_meta_label = QLabel("Snapshot stream · pauses automatically when this view is hidden")
        self.snapshot_meta_label.setProperty("role", "mono")
        snap_layout.addWidget(self.snapshot_meta_label)
        self.viewer_stack.addWidget(snap_page)

        # Sub-page 1: Embedded noVNC WebEngine (when available)
        self.novnc_view = None
        if self._has_webengine:
            try:
                wv = self._web_engine_cls()
                if hasattr(wv, "page"):
                    pg = wv.page()
                    if pg is not None and hasattr(pg, "setBackgroundColor"):
                        pg.setBackgroundColor(QColor("#141210"))
                wv.setStyleSheet("background: #141210; border: none;")
                self.novnc_view = wv
                self.viewer_stack.addWidget(wv)
            except Exception:
                self._has_webengine = False
                self._display_mode = "snapshot"

        self.viewer_stack.setCurrentIndex(1 if (self._display_mode == "novnc" and self.novnc_view is not None) else 0)
        layout.addWidget(self.viewer_stack, stretch=1)
        return container

    def _build_activity_drawer(self) -> QFrame:
        drawer = QFrame()
        drawer.setProperty("card", True)
        layout = QVBoxLayout(drawer)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        # Top: AI Offload Queue (Upcoming Main PC -> Ubuntu AI task offloading runway)
        offload_head = QHBoxLayout()
        offload_eyebrow = QLabel("AI OFFLOAD QUEUE")
        offload_eyebrow.setProperty("role", "eyebrow")
        offload_head.addWidget(offload_eyebrow)
        offload_head.addStretch()
        self.offload_count_lbl = QLabel("0 jobs")
        self.offload_count_lbl.setProperty("role", "mono")
        offload_head.addWidget(self.offload_count_lbl)
        layout.addLayout(offload_head)

        self.offload_hint = QLabel(
            "Tracks tasks routed from your Main PC to Ubuntu. Ready for autonomous remote AI execution & result return."
        )
        self.offload_hint.setWordWrap(True)
        self.offload_hint.setProperty("role", "muted")
        layout.addWidget(self.offload_hint)

        self.jobs_scroll = QScrollArea()
        self.jobs_scroll.setWidgetResizable(True)
        self.jobs_scroll.setMinimumHeight(150)
        self.jobs_container = QWidget()
        self.jobs_layout = QVBoxLayout(self.jobs_container)
        self.jobs_layout.setContentsMargins(0, 0, 2, 0)
        self.jobs_layout.setSpacing(8)
        self.jobs_scroll.setWidget(self.jobs_container)
        layout.addWidget(self.jobs_scroll, stretch=1)

        div = QFrame()
        div.setProperty("divider", True)
        layout.addWidget(div)

        # Bottom: Live Action Telemetry Feed
        act_head = QHBoxLayout()
        act_eyebrow = QLabel("LIVE ACTION FEED")
        act_eyebrow.setProperty("role", "eyebrow")
        act_head.addWidget(act_eyebrow)
        act_head.addStretch()
        self.act_count_lbl = QLabel("0 events")
        self.act_count_lbl.setProperty("role", "mono")
        act_head.addWidget(self.act_count_lbl)
        layout.addLayout(act_head)

        self.actions_scroll = QScrollArea()
        self.actions_scroll.setWidgetResizable(True)
        self.actions_container = QWidget()
        self.actions_layout = QVBoxLayout(self.actions_container)
        self.actions_layout.setContentsMargins(0, 0, 2, 0)
        self.actions_layout.setSpacing(6)
        self.actions_scroll.setWidget(self.actions_container)
        layout.addWidget(self.actions_scroll, stretch=1)

        self._render_jobs(self.controller.list_jobs())
        self._render_actions(self.controller.get_recent_actions())
        return drawer

    # ------------------------------------------------------------------
    # Signal Wiring & Visibility Pause
    # ------------------------------------------------------------------

    def _connect_signals(self):
        self.controller.status_updated.connect(self._on_status_updated)
        self.controller.frame_received.connect(self._on_frame_received)
        self.controller.action_recorded.connect(self._on_action_recorded)
        self.controller.jobs_updated.connect(self._render_jobs)
        self.controller.test_connection_finished.connect(self._on_test_connection_result)
        self.controller.browser_launched.connect(self._on_browser_launched)

    def showEvent(self, event):
        super().showEvent(event)
        self.controller.set_snapshot_mode(self._display_mode == "snapshot")
        self.controller.set_active_view(True)

    def hideEvent(self, event):
        super().hideEvent(event)
        self.controller.set_active_view(False)

    def apply_theme(self, theme: str):
        self.theme = theme
        p = get_palette(theme)
        self.cmd_box.setStyleSheet(
            f"background: {p['bg_code']}; color: {p['accent']}; border: 1px solid {p['border_default']}; "
            f"border-radius: 8px; padding: 10px 12px; font-family: {FONT_MONO}; font-size: 12px;"
        )
        self._style_status_badge(self.controller.get_last_status())

    def _style_status_badge(self, status: Dict[str, Any]):
        p = get_palette(self.theme)
        if status.get("online"):
            fg, bg = p["ok"], p["ok_soft"]
            text = f"● Online · {status.get('label') or 'Ubuntu'}"
        elif status.get("configured"):
            fg, bg = p["danger"], p["danger_soft"]
            text = "● Offline"
        else:
            fg, bg = p["warn"], p["warn_soft"]
            text = "● Setup Needed"
        self.status_badge.setText(text)
        self.status_badge.setStyleSheet(
            f"color: {fg}; background: {bg}; border: 1px solid {p['border_default']}; "
            f"border-radius: 7px; padding: 5px 12px; font-weight: 600; font-size: 12px;"
        )
        self.status_badge.adjustSize()

    # ------------------------------------------------------------------
    # Setup Form Helpers
    # ------------------------------------------------------------------

    def load_form_from_config(self):
        cfg = self.controller.get_config()
        self.label_input.setText(str(cfg.get("label") or "Ubuntu Executor"))
        self.host_input.setText(str(cfg.get("host") or ""))
        self.port_input.setValue(int(cfg.get("port", 8790)))
        self.novnc_port_input.setValue(int(cfg.get("novnc_port", 6080)))
        self.cdp_port_input.setValue(int(cfg.get("cdp_port", 9222)))
        self.token_input.clear()
        if cfg.get("token_configured"):
            self.token_input.setPlaceholderText("Saved token active (leave blank to keep, or enter new token)")
        else:
            self.token_input.setPlaceholderText("Paste your Ubuntu executor access token")
        self.enabled_checkbox.setChecked(bool(cfg.get("enabled", False) or not cfg.get("host")))
        self.cancel_setup_btn.setVisible(self.controller.is_configured())

    def _collect_form_config(self) -> Dict[str, Any]:
        cfg: Dict[str, Any] = {
            "label": self.label_input.text().strip() or "Ubuntu Executor",
            "host": self.host_input.text().strip(),
            "port": int(self.port_input.value()),
            "novnc_port": int(self.novnc_port_input.value()),
            "cdp_port": int(self.cdp_port_input.value()),
            "enabled": bool(self.enabled_checkbox.isChecked()),
        }
        tok = self.token_input.text().strip()
        if tok:
            cfg["token"] = tok
        return cfg

    def show_setup_form(self):
        self._setup_forced = True
        self.load_form_from_config()
        self.setup_feedback_label.hide()
        self.stage_stack.setCurrentIndex(self.PAGE_SETUP)

    def _on_cancel_setup(self):
        self._setup_forced = False
        last = self.controller.get_last_status()
        if last.get("online"):
            self.stage_stack.setCurrentIndex(self.PAGE_LIVE)
        elif self.controller.is_configured():
            self.stage_stack.setCurrentIndex(self.PAGE_OFFLINE)
        else:
            self.stage_stack.setCurrentIndex(self.PAGE_SETUP)

    def _toggle_token_visibility(self, show: bool):
        self.token_input.setEchoMode(QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password)
        self.reveal_token_btn.setText("Hide" if show else "Show")

    def _show_setup_feedback(self, text: str, ok: bool):
        p = get_palette(self.theme)
        fg = p["ok"] if ok else p["danger"]
        bg = p["ok_soft"] if ok else p["danger_soft"]
        self.setup_feedback_label.setText(text)
        self.setup_feedback_label.setStyleSheet(
            f"color: {fg}; background: {bg}; border: 1px solid {fg}; border-radius: 8px; padding: 8px 12px; font-size: 12.5px;"
        )
        self.setup_feedback_label.show()

    def _on_test_connection(self):
        self.test_conn_btn.setEnabled(False)
        self.test_conn_btn.setText("Testing...")
        self._show_setup_feedback("Probing Ubuntu node health & capabilities...", True)
        self.controller.test_connection_async(self._collect_form_config())

    def _on_test_connection_result(self, res: Dict[str, Any]):
        self.test_conn_btn.setEnabled(True)
        self.test_conn_btn.setText("Test Connection")
        if res.get("ok"):
            caps = res.get("capabilities") or {}
            cap_hint = " · Offload ready" if caps.get("task_offload_ready") else ""
            self._show_setup_feedback(f"{res.get('message', 'Connection verified.')}{cap_hint}", True)
        else:
            self._show_setup_feedback(str(res.get("error") or "Unable to connect to Ubuntu node."), False)

    def _on_save_and_connect(self):
        cfg = self._collect_form_config()
        try:
            res = self.controller.save_and_reload(
                cfg,
                store_token_in_keyring=bool(self.keyring_checkbox.isChecked()),
            )
            self._setup_forced = False
            self._show_setup_feedback("Settings saved and hot-reloaded. Connecting to Ubuntu node...", True)
            if self.controller.is_configured():
                self.stage_stack.setCurrentIndex(self.PAGE_OFFLINE)
                self._load_novnc_if_needed()
                self.controller.refresh_status()
            return res
        except Exception as exc:
            self._show_setup_feedback(f"Could not save settings: {exc}", False)
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Live Viewer Controls & Slots
    # ------------------------------------------------------------------

    def _load_novnc_if_needed(self):
        if self._display_mode == "novnc" and self.novnc_view is not None and hasattr(self.novnc_view, "setUrl"):
            url = self.controller.get_novnc_url(view_only=self._view_only)
            if url:
                self.novnc_view.setUrl(QUrl(url))

    def _on_status_updated(self, status: Dict[str, Any]):
        self._style_status_badge(status)
        host = status.get("host") or ""
        sys_info = status.get("system") or {}
        caps = status.get("capabilities") or {}
        parts = []
        if host:
            parts.append(f"{host}:{status.get('port', 8790)}")
        if sys_info.get("cpu_percent") is not None:
            parts.append(f"CPU {round(float(sys_info['cpu_percent']))}%")
        if sys_info.get("ram_percent") is not None:
            parts.append(f"RAM {round(float(sys_info['ram_percent']))}%")
        if caps.get("task_offload_ready"):
            parts.append("Offload Ready")
        self.sys_info_label.setText(" · ".join(parts) if parts else "Not connected")

        if self._setup_forced:
            return

        if not status.get("configured"):
            self.stage_stack.setCurrentIndex(self.PAGE_SETUP)
        elif status.get("online"):
            was_live = self.stage_stack.currentIndex() == self.PAGE_LIVE
            self.stage_stack.setCurrentIndex(self.PAGE_LIVE)
            if not was_live:
                self._load_novnc_if_needed()
                if self._display_mode == "snapshot":
                    self.controller.request_snapshot()
        else:
            self.offline_title.setText(f"{status.get('label') or 'Ubuntu Executor'} Is Offline")
            detail = status.get("error") or status.get("status_copy") or "Could not connect to Ubuntu node."
            self.offline_detail.setText(str(detail))
            self.stage_stack.setCurrentIndex(self.PAGE_OFFLINE)

    def _on_frame_received(self, raw_bytes: bytes):
        if not raw_bytes:
            return
        pm = QPixmap()
        if pm.loadFromData(raw_bytes):
            self._last_pixmap = pm
            self._render_scaled_snapshot()
            ts = datetime.now().strftime("%H:%M:%S")
            self.snapshot_meta_label.setText(
                f"Snapshot stream · {pm.width()}×{pm.height()} · updated {ts}"
            )
            if not self._setup_forced and self.stage_stack.currentIndex() != self.PAGE_LIVE:
                self.stage_stack.setCurrentIndex(self.PAGE_LIVE)

    def _render_scaled_snapshot(self):
        if self._last_pixmap is None:
            return
        target_size = self.snapshot_label.size()
        if target_size.width() < 20 or target_size.height() < 20:
            return
        scaled = self._last_pixmap.scaled(
            target_size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.snapshot_label.setPixmap(scaled)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._render_scaled_snapshot()

    def closeEvent(self, event):
        if self._popout_window is not None:
            try:
                self._popout_window.close()
            except Exception:
                pass
            self._popout_window = None
        self.controller.set_active_view(False)
        super().closeEvent(event)

    def _on_launch_chrome(self):
        self.controller.launch_chrome(async_call=True)

    def _on_browser_launched(self, res: Dict[str, Any]):
        if res.get("status") in ("error", "failed") or res.get("error"):
            self.snapshot_meta_label.setText(f"Browser launch notice: {res.get('error') or res.get('message')}")
        else:
            self.snapshot_meta_label.setText("Chrome launched on Ubuntu node.")
            if self._display_mode == "snapshot":
                self.controller.request_snapshot()

    def _on_reconnect(self):
        self._setup_forced = False
        self.controller.refresh_status()
        self._load_novnc_if_needed()
        if self._display_mode == "snapshot":
            self.controller.request_snapshot()

    def _on_view_only_toggled(self, checked: bool):
        self._view_only = bool(checked)
        self.view_only_btn.setText("View-Only: On" if checked else "View-Only: Off")
        self._load_novnc_if_needed()
        if self._popout_window is not None and self._popout_window.isVisible():
            self._popout_window.reload_stream(view_only=self._view_only)

    def _on_toggle_display_mode(self):
        if self._display_mode == "novnc":
            self._display_mode = "snapshot"
            self.mode_toggle_btn.setText("Mode: Snapshot Stream")
            self.viewer_stack.setCurrentIndex(0)
            self.controller.set_snapshot_mode(True)
        elif self._has_webengine and self.novnc_view is not None:
            self._display_mode = "novnc"
            self.mode_toggle_btn.setText("Mode: Live noVNC")
            self.viewer_stack.setCurrentIndex(1)
            self.controller.set_snapshot_mode(False)
            self._load_novnc_if_needed()
        else:
            # Stay in snapshot stream when QWebEngineView is unavailable
            self._display_mode = "snapshot"
            self.mode_toggle_btn.setText("Mode: Snapshot Stream")
            self.snapshot_meta_label.setText("Embedded WebEngine not installed — using native JPEG snapshot stream.")

    def _on_pop_out(self):
        if self._popout_window is None:
            self._popout_window = UbuntuPopOutWindow(
                controller=self.controller,
                web_engine_cls=self._web_engine_cls,
                theme=self.theme,
                parent=None,
            )
        self._popout_window.reload_stream(view_only=self._view_only)
        self._popout_window.show()
        self._popout_window.raise_()
        self._popout_window.activateWindow()

    def _on_toggle_fullscreen(self):
        win = self.window()
        if win is None:
            return
        if win.isFullScreen():
            win.showNormal()
            self.fullscreen_btn.setText("Fullscreen")
        else:
            win.showFullScreen()
            self.fullscreen_btn.setText("Exit Fullscreen")

    def _on_toggle_drawer(self, checked: bool):
        self.activity_drawer.setVisible(bool(checked))

    def _on_copy_start_cmd(self):
        clip = QApplication.clipboard()
        if clip:
            clip.setText("bash remote_node/start_ubuntu_executor.sh")
        self.copy_cmd_btn.setText("Copied")

    # ------------------------------------------------------------------
    # Activity Feed & Offload Job Queue Rendering
    # ------------------------------------------------------------------

    def _on_action_recorded(self, _event: Dict[str, Any]):
        self._render_actions(self.controller.get_recent_actions())

    def _render_actions(self, actions: List[Dict[str, Any]]):
        while self.actions_layout.count():
            item = self.actions_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        p = get_palette(self.theme)
        self.act_count_lbl.setText(f"{len(actions)} events")
        if not actions:
            empty = QLabel("No remote actions recorded yet.")
            empty.setProperty("role", "muted")
            self.actions_layout.addWidget(empty)
        else:
            for ev in actions[:30]:
                row = QFrame()
                row.setObjectName("ActionCard")
                color = p["ok"] if ev.get("ok", True) else p["danger"]
                row.setStyleSheet(
                    f"QFrame#ActionCard {{ background: {p['bg_input']}; border: 1px solid {p['border_subtle']}; "
                    f"border-left: 3px solid {color}; border-radius: 7px; }}"
                    f"QFrame#ActionCard QLabel {{ background: transparent; border: none; }}"
                )
                rl = QVBoxLayout(row)
                rl.setContentsMargins(10, 8, 10, 8)
                rl.setSpacing(3)
                ts = str(ev.get("timestamp", ""))[11:19]
                head = QLabel(f"{str(ev.get('action', 'action')).upper()} · {ts}")
                head.setStyleSheet(f"color: {color}; font-family: {FONT_MONO}; font-size: 10.5px; font-weight: 600;")
                body = QLabel(str(ev.get("detail", "")))
                body.setWordWrap(True)
                body.setStyleSheet(f"color: {p['text_secondary']}; font-size: 11.5px;")
                rl.addWidget(head)
                rl.addWidget(body)
                self.actions_layout.addWidget(row)
        self.actions_layout.addStretch()

    def _render_jobs(self, jobs: List[OffloadJobRecord]):
        while self.jobs_layout.count():
            item = self.jobs_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        p = get_palette(self.theme)
        self.offload_count_lbl.setText(f"{len(jobs)} jobs")
        if not jobs:
            empty = QLabel("No active Ubuntu offload jobs. Heavy tasks sent to Ubuntu will track progress & results here.")
            empty.setWordWrap(True)
            empty.setProperty("role", "muted")
            self.jobs_layout.addWidget(empty)
        else:
            status_palette = {
                "completed": p["ok"],
                "running": p["accent"],
                "queued": p["info"],
                "failed": p["danger"],
                "cancelled": p["text_dim"],
            }
            for rec in jobs[:15]:
                st = str(rec.status).lower()
                c = status_palette.get(st, p["accent"])
                card = QFrame()
                card.setObjectName("JobCard")
                card.setStyleSheet(
                    f"QFrame#JobCard {{ background: {p['bg_input']}; border: 1px solid {p['border_subtle']}; "
                    f"border-left: 3px solid {c}; border-radius: 7px; }}"
                    f"QFrame#JobCard QLabel {{ background: transparent; border: none; }}"
                )
                cl = QVBoxLayout(card)
                cl.setContentsMargins(10, 8, 10, 8)
                cl.setSpacing(4)

                top = QHBoxLayout()
                top.setSpacing(6)
                t_lbl = QLabel(rec.title)
                t_lbl.setWordWrap(True)
                t_lbl.setStyleSheet(f"color: {p['text_primary']}; font-weight: 600; font-size: 12px;")
                s_lbl = QLabel(st.upper())
                s_lbl.setStyleSheet(f"color: {c}; font-family: {FONT_MONO}; font-size: 10px; font-weight: 700;")
                top.addWidget(t_lbl, stretch=1)
                top.addWidget(s_lbl, alignment=Qt.AlignmentFlag.AlignTop)
                cl.addLayout(top)

                detail_txt = rec.error or rec.summary or f"Target: {rec.target_node}"
                d_lbl = QLabel(detail_txt)
                d_lbl.setWordWrap(True)
                d_lbl.setStyleSheet(f"color: {p['text_muted']}; font-size: 11px;")
                cl.addWidget(d_lbl)
                self.jobs_layout.addWidget(card)
        self.jobs_layout.addStretch()
