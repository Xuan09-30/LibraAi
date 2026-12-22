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
from PyQt6.QtGui import QAction, QColor, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.remote_task_client import JobStatus, OffloadJobRecord
from ui.services.remote_node_controller import RemoteNodeController
from ui.tokens import FONT_DISPLAY, FONT_MONO, get_palette, get_shared_qss


def build_novnc_view_only_js(view_only: bool) -> str:
    """
    Returns deterministic JavaScript that toggles noVNC View-Only live WITHOUT reloading
    vnc.html (so VNC password prompts never re-appear), backed by a DOM input shield that
    always keeps #noVNC_credentials_dlg and #noVNC_control_bar_anchor interactive and
    mirrors the noVNC canvas cursor so remote/dot cursor feedback remains visible.
    """
    flag = "true" if view_only else "false"
    return f"""
(function() {{
  try {{
    var vo = {flag};
    if (window.UI && window.UI.rfb) {{
      window.UI.rfb.viewOnly = vo;
      window.UI.rfb.showDotCursor = true;
    }}
    var cb = document.getElementById('noVNC_setting_view_only');
    if (cb && cb.checked !== vo) {{
      cb.checked = vo;
      cb.dispatchEvent(new Event('change', {{ bubbles: true }}));
    }}
    var shield = document.getElementById('libra-view-only-shield');
    var syncCursor = function() {{
      if (!shield) return;
      var cvs = document.querySelector('#noVNC_screen canvas') || document.querySelector('canvas');
      var cur = (cvs && cvs.style && cvs.style.cursor) ? cvs.style.cursor : 'auto';
      shield.style.cursor = cur || 'auto';
    }};
    if (vo) {{
      if (!shield) {{
        shield = document.createElement('div');
        shield.id = 'libra-view-only-shield';
        shield.style.cssText = 'position:fixed;inset:0;z-index:50;background:transparent;cursor:auto;pointer-events:auto;';
        ['mousedown', 'mouseup', 'click', 'dblclick', 'contextmenu', 'wheel', 'keydown'].forEach(function(evt) {{
          shield.addEventListener(evt, function(e) {{ e.stopPropagation(); e.preventDefault(); }}, true);
        }});
        var host = document.getElementById('noVNC_screen') || document.body;
        if (host) host.appendChild(shield);
      }}
      shield.style.display = 'block';
      syncCursor();
      if (!shield._libraCursorObserver && typeof MutationObserver !== 'undefined') {{
        var cvsTarget = document.querySelector('#noVNC_screen canvas') || document.querySelector('canvas');
        if (cvsTarget) {{
          var obs = new MutationObserver(function() {{ syncCursor(); }});
          obs.observe(cvsTarget, {{ attributes: true, attributeFilter: ['style'] }});
          shield._libraCursorObserver = obs;
        }}
      }}
      ['noVNC_credentials_dlg', 'noVNC_connect_dlg', 'noVNC_control_bar_anchor'].forEach(function(id) {{
        var el = document.getElementById(id);
        if (el) {{
          el.style.zIndex = '99999';
          el.style.pointerEvents = 'auto';
        }}
      }});
    }} else if (shield) {{
      shield.style.display = 'none';
    }}
  }} catch (e) {{}}
}})();
""".strip()


def apply_novnc_view_only_js(web_view: Any, view_only: bool) -> bool:
    """Executes live View-Only JS inside a QWebEngineView without calling setUrl()."""
    if web_view is None:
        return False
    js = build_novnc_view_only_js(view_only)
    setattr(web_view, "_last_view_only_js", js)
    setattr(web_view, "_view_only_state", bool(view_only))
    if hasattr(web_view, "page"):
        try:
            pg = web_view.page()
            if pg is not None and hasattr(pg, "runJavaScript"):
                pg.runJavaScript(js)
                return True
        except Exception:
            return False
    return False


class UbuntuPopOutWindow(QMainWindow):
    """Dedicated resizable second-monitor viewer window for Ubuntu Live (zero-reload View-Only)."""

    def __init__(self, controller: RemoteNodeController, web_engine_cls: Any = None, theme: str = "dark", parent=None):
        super().__init__(parent)
        self.controller = controller
        self._web_engine_cls = web_engine_cls
        self.theme = theme
        self._view_only = False
        self._loaded_origin: Optional[str] = None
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

        self.view_only_btn = QPushButton("View-Only: Off")
        self.view_only_btn.setCheckable(True)
        self.view_only_btn.toggled.connect(self.set_view_only)
        bar.addWidget(self.view_only_btn)

        self.refresh_btn = QPushButton("Reconnect")
        self.refresh_btn.clicked.connect(lambda: self.reload_stream(force=True))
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
                if hasattr(wv, "loadFinished"):
                    try:
                        wv.loadFinished.connect(lambda _ok: apply_novnc_view_only_js(self.web_view, self._view_only))
                    except Exception:
                        pass
                self.web_view = wv
                layout.addWidget(self.web_view, stretch=1)
            except Exception:
                self.web_view = None

        if self.web_view is None:
            layout.addWidget(self.canvas_label, stretch=1)
            self.controller.frame_received.connect(self.update_snapshot_frame)

        self.reload_stream(force=False)

    def _current_origin_key(self) -> str:
        cfg = self.controller.get_config()
        return f"{cfg.get('scheme', 'http')}://{cfg.get('host', '')}:{cfg.get('novnc_port', 6080)}"

    def set_view_only(self, view_only: bool):
        """Toggles View-Only live via JS without calling setUrl() or prompting for VNC password again."""
        self._view_only = bool(view_only)
        if self.view_only_btn.isChecked() != self._view_only:
            self.view_only_btn.blockSignals(True)
            self.view_only_btn.setChecked(self._view_only)
            self.view_only_btn.blockSignals(False)
        self.view_only_btn.setText("View-Only: On" if self._view_only else "View-Only: Off")
        apply_novnc_view_only_js(self.web_view, self._view_only)

    def reload_stream(self, view_only: Optional[bool] = None, *, force: bool = False):
        if view_only is not None:
            self._view_only = bool(view_only)
            self.view_only_btn.setText("View-Only: On" if self._view_only else "View-Only: Off")
        if self.web_view is not None and hasattr(self.web_view, "setUrl"):
            origin = self._current_origin_key()
            if force or self._loaded_origin != origin:
                url = self.controller.get_novnc_url(view_only=False)
                if url:
                    self._loaded_origin = origin
                    self.web_view.setUrl(QUrl(url))
            apply_novnc_view_only_js(self.web_view, self._view_only)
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
    OFFLINE_STRIKE_THRESHOLD = 3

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
        self._loaded_novnc_origin: Optional[str] = None
        self._offline_strikes: int = 0
        self._pending_approval: Optional[Dict[str, Any]] = None
        self._verification_tone: str = "muted"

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
        root.setSpacing(10)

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

        # 2. Autonomous Task Command Bar (Primary General-Purpose Offload CTA — F24)
        cmd_frame = QFrame()
        cmd_frame.setProperty("card", True)
        cmd_outer = QVBoxLayout(cmd_frame)
        cmd_outer.setContentsMargins(12, 10, 12, 10)
        cmd_outer.setSpacing(8)

        cmd_row = QHBoxLayout()
        cmd_row.setSpacing(8)

        self.task_input = QLineEdit()
        self.task_input.setPlaceholderText(
            "Tell Libra what to do on Ubuntu (e.g. open Discord and type hi, go to WhatsApp and reply okay to my mom)..."
        )
        self.task_input.returnPressed.connect(self._on_run_autonomous_task)
        cmd_row.addWidget(self.task_input, stretch=1)

        self.pause_after_step_chk = QCheckBox("Pause after step")
        self.pause_after_step_chk.setToolTip("Automatically pause after each autonomous step so you can inspect or steer")
        cmd_row.addWidget(self.pause_after_step_chk)

        self.train_mode_chk = QCheckBox("Train Mode")
        self.train_mode_chk.setToolTip("Practice deliberate visual steps, record trial-and-error reflections, and save reusable UI skills")
        self.train_mode_chk.setChecked(self.controller.is_train_mode())
        self.train_mode_chk.toggled.connect(self._on_train_mode_checkbox_toggled)
        cmd_row.addWidget(self.train_mode_chk)

        self.run_task_btn = QPushButton("Run on Ubuntu")
        self.run_task_btn.setObjectName("primary")
        self.run_task_btn.clicked.connect(self._on_run_autonomous_task)
        cmd_row.addWidget(self.run_task_btn)
        cmd_outer.addLayout(cmd_row)

        # Live Task Controls Row (Pause / Pause After Step / Resume + Steering / Take Over / Stop)
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(6)

        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setToolTip("Immediately pause active Ubuntu automation and release all inputs")
        self.pause_btn.clicked.connect(self._on_pause_immediate)
        ctrl_row.addWidget(self.pause_btn)

        self.pause_step_btn = QPushButton("Pause After Step")
        self.pause_step_btn.setToolTip("Finish the current action step, then pause cleanly")
        self.pause_step_btn.clicked.connect(self._on_pause_after_step)
        ctrl_row.addWidget(self.pause_step_btn)

        self.steer_input = QLineEdit()
        self.steer_input.setPlaceholderText("Optional steering note when resuming...")
        self.steer_input.returnPressed.connect(self._on_resume_task)
        ctrl_row.addWidget(self.steer_input, stretch=1)

        self.resume_btn = QPushButton("Resume")
        self.resume_btn.clicked.connect(self._on_resume_task)
        ctrl_row.addWidget(self.resume_btn)

        self.takeover_btn = QPushButton("Take Over")
        self.takeover_btn.setCheckable(True)
        self.takeover_btn.setToolTip("Pause Libra and take manual mouse/keyboard control inside Ubuntu Live")
        self.takeover_btn.toggled.connect(self._on_takeover_toggled)
        ctrl_row.addWidget(self.takeover_btn)

        self.stop_task_btn = QPushButton("Stop")
        self.stop_task_btn.setObjectName("danger")
        self.stop_task_btn.setProperty("danger", True)
        self.stop_task_btn.setToolTip("Stop all active Ubuntu tasks and release all held inputs")
        self.stop_task_btn.clicked.connect(self._on_stop_task)
        ctrl_row.addWidget(self.stop_task_btn)
        cmd_outer.addLayout(ctrl_row)

        # Live Perceptual Verification & Trial-and-Error Reflection Strip (M6)
        verify_row = QHBoxLayout()
        verify_row.setSpacing(8)
        self.verification_pill = QLabel("Idle")
        self.verification_pill.setProperty("role", "mono")
        verify_row.addWidget(self.verification_pill, stretch=0)

        self.reflection_label = QLabel("")
        self.reflection_label.setWordWrap(True)
        self.reflection_label.setProperty("role", "muted")
        verify_row.addWidget(self.reflection_label, stretch=1)
        cmd_outer.addLayout(verify_row)

        root.addWidget(cmd_frame)

        # 2b. Inline Approval Banner (hidden until an Amber/Red step requests approval)
        self.approval_banner = QFrame()
        self.approval_banner.setObjectName("UbuntuApprovalBanner")
        ap_row = QHBoxLayout(self.approval_banner)
        ap_row.setContentsMargins(14, 10, 14, 10)
        ap_row.setSpacing(10)

        self.approval_tier_lbl = QLabel("APPROVAL REQUIRED")
        self.approval_tier_lbl.setProperty("role", "mono")
        ap_row.addWidget(self.approval_tier_lbl)

        self.approval_preview_lbl = QLabel("")
        self.approval_preview_lbl.setWordWrap(True)
        ap_row.addWidget(self.approval_preview_lbl, stretch=1)

        self.approve_btn = QPushButton("Approve")
        self.approve_btn.setObjectName("primary")
        self.approve_btn.clicked.connect(lambda: self._on_resolve_approval(True))
        ap_row.addWidget(self.approve_btn)

        self.reject_btn = QPushButton("Reject")
        self.reject_btn.setObjectName("danger")
        self.reject_btn.setProperty("danger", True)
        self.reject_btn.clicked.connect(lambda: self._on_resolve_approval(False))
        ap_row.addWidget(self.reject_btn)

        self.approval_banner.hide()
        root.addWidget(self.approval_banner)

        # 2c. Secondary Viewer & Quick Actions Toolbar
        toolbar_frame = QFrame()
        toolbar_frame.setProperty("card", True)
        tb = QHBoxLayout(toolbar_frame)
        tb.setContentsMargins(12, 6, 12, 6)
        tb.setSpacing(8)

        # Secondary Quick Actions menu (replaces standalone primary Launch Chrome CTA)
        self.quick_actions_btn = QPushButton("Quick Actions ▾")
        quick_menu = QMenu(self)
        for label, app_id in (
            ("Open Discord", "discord"),
            ("Open WhatsApp", "whatsapp"),
            ("Launch Chrome", "chrome"),
            ("Open Terminal", "terminal"),
            ("Open Files", "files"),
        ):
            act = QAction(label, quick_menu)
            if app_id == "chrome":
                act.triggered.connect(self._on_launch_chrome)
            else:
                act.triggered.connect(lambda _chk=False, a=app_id: self.controller.launch_app(a, async_call=True))
            quick_menu.addAction(act)
        self.quick_actions_btn.setMenu(quick_menu)
        tb.addWidget(self.quick_actions_btn)

        # Backward-compatible attribute handle (secondary, non-primary)
        self.launch_chrome_btn = QPushButton("Chrome")
        self.launch_chrome_btn.setToolTip("Quickly launch or focus Chrome on Ubuntu")
        self.launch_chrome_btn.clicked.connect(self._on_launch_chrome)
        self.launch_chrome_btn.hide()

        self.reconnect_btn = QPushButton("Reconnect")
        self.reconnect_btn.clicked.connect(self._on_reconnect)
        tb.addWidget(self.reconnect_btn)

        self.view_only_btn = QPushButton("View-Only: Off")
        self.view_only_btn.setCheckable(True)
        self.view_only_btn.setToolTip("Toggle Interactive vs View-Only live without reloading VNC or re-entering password")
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
                if hasattr(wv, "loadFinished"):
                    try:
                        wv.loadFinished.connect(lambda _ok: apply_novnc_view_only_js(self.novnc_view, self._view_only))
                    except Exception:
                        pass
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
        outer = QVBoxLayout(drawer)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        self.drawer_tabs = QTabWidget()

        # Tab 0: AI Offload Queue & Live Action Telemetry Feed
        queue_page = QWidget()
        layout = QVBoxLayout(queue_page)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setSpacing(10)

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
            "Tracks autonomous tasks routed from your Main PC to Ubuntu with live step progress, pause/resume, and result return."
        )
        self.offload_hint.setWordWrap(True)
        self.offload_hint.setProperty("role", "muted")
        layout.addWidget(self.offload_hint)

        self.jobs_scroll = QScrollArea()
        self.jobs_scroll.setWidgetResizable(True)
        self.jobs_scroll.setMinimumHeight(140)
        self.jobs_container = QWidget()
        self.jobs_layout = QVBoxLayout(self.jobs_container)
        self.jobs_layout.setContentsMargins(0, 0, 2, 0)
        self.jobs_layout.setSpacing(8)
        self.jobs_scroll.setWidget(self.jobs_container)
        layout.addWidget(self.jobs_scroll, stretch=1)

        div = QFrame()
        div.setProperty("divider", True)
        layout.addWidget(div)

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

        self.drawer_tabs.addTab(queue_page, "Queue && Feed")

        # Tab 1: Learned Ubuntu UI Skills
        skills_page = QWidget()
        sk_layout = QVBoxLayout(skills_page)
        sk_layout.setContentsMargins(4, 8, 4, 4)
        sk_layout.setSpacing(8)

        sk_head = QHBoxLayout()
        sk_eyebrow = QLabel("LEARNED SKILLS")
        sk_eyebrow.setProperty("role", "eyebrow")
        sk_head.addWidget(sk_eyebrow)
        sk_head.addStretch()
        self.skills_count_lbl = QLabel("0 skills")
        self.skills_count_lbl.setProperty("role", "mono")
        sk_head.addWidget(self.skills_count_lbl)
        sk_layout.addLayout(sk_head)

        self.skills_hint = QLabel(
            "One-by-one Ubuntu UI playbooks distilled from autonomous runs, Train Mode, and owner demonstrations."
        )
        self.skills_hint.setWordWrap(True)
        self.skills_hint.setProperty("role", "muted")
        sk_layout.addWidget(self.skills_hint)

        sk_btn_row = QHBoxLayout()
        self.save_last_skill_btn = QPushButton("Save Last Run as Skill")
        self.save_last_skill_btn.setToolTip("Persist the most recent completed Ubuntu run into Learned Skills")
        self.save_last_skill_btn.clicked.connect(self._on_save_last_skill)
        sk_btn_row.addWidget(self.save_last_skill_btn)
        sk_btn_row.addStretch()
        sk_layout.addLayout(sk_btn_row)

        self.skills_scroll = QScrollArea()
        self.skills_scroll.setWidgetResizable(True)
        self.skills_container = QWidget()
        self.skills_layout = QVBoxLayout(self.skills_container)
        self.skills_layout.setContentsMargins(0, 0, 2, 0)
        self.skills_layout.setSpacing(8)
        self.skills_scroll.setWidget(self.skills_container)
        sk_layout.addWidget(self.skills_scroll, stretch=1)

        self.drawer_tabs.addTab(skills_page, "Learned Skills")
        outer.addWidget(self.drawer_tabs, stretch=1)

        self._render_jobs(self.controller.list_jobs())
        self._render_actions(self.controller.get_recent_actions())
        self._render_skills(self.controller.list_learned_skills())
        return drawer

    # ------------------------------------------------------------------
    # Signal Wiring & Visibility Pause
    # ------------------------------------------------------------------

    def _connect_signals(self):
        self.controller.status_updated.connect(self._on_status_updated)
        self.controller.frame_received.connect(self._on_frame_received)
        self.controller.action_recorded.connect(self._on_action_recorded)
        self.controller.jobs_updated.connect(self._render_jobs)
        self.controller.job_step_updated.connect(self._on_job_step_updated)
        self.controller.approval_requested.connect(self._on_approval_requested)
        self.controller.job_completed.connect(self._on_job_completed)
        self.controller.task_paused_changed.connect(self._on_task_paused_changed)
        self.controller.test_connection_finished.connect(self._on_test_connection_result)
        self.controller.browser_launched.connect(self._on_browser_launched)
        self.controller.skills_updated.connect(self._render_skills)
        self.controller.train_mode_changed.connect(self._on_train_mode_changed)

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
        self.approval_banner.setStyleSheet(
            f"QFrame#UbuntuApprovalBanner {{ background: {p['warn_soft']}; border: 1px solid {p['warn']}; "
            f"border-radius: 9px; }}"
            f"QFrame#UbuntuApprovalBanner QLabel {{ background: transparent; border: none; color: {p['text_primary']}; }}"
        )
        self.drawer_tabs.setStyleSheet(
            f"QTabWidget::pane {{ border: 1px solid {p['border_subtle']}; border-radius: 8px; background: {p['bg_surface']}; }}"
            f"QTabBar::tab {{ background: {p['bg_input']}; color: {p['text_secondary']}; border: 1px solid {p['border_subtle']}; "
            f"border-bottom: none; border-top-left-radius: 6px; border-top-right-radius: 6px; padding: 5px 10px; margin-right: 4px; font-size: 11.5px; }}"
            f"QTabBar::tab:selected {{ background: {p['bg_surface']}; color: {p['accent']}; font-weight: 600; }}"
        )
        self._style_verification_pill(self.verification_pill.text() or "Idle", self._verification_tone)
        self._style_status_badge(self.controller.get_last_status())

    def _style_verification_pill(self, text: str, tone: str = "muted"):
        self._verification_tone = tone
        p = get_palette(self.theme)
        tone_map = {
            "ok": (p["ok"], p["ok_soft"]),
            "warn": (p["warn"], p["warn_soft"]),
            "danger": (p["danger"], p["danger_soft"]),
            "accent": (p["accent"], p["bg_input"]),
            "muted": (p["text_muted"], p["bg_input"]),
        }
        fg, bg = tone_map.get(tone, (p["text_muted"], p["bg_input"]))
        self.verification_pill.setText(text)
        self.verification_pill.setStyleSheet(
            f"color: {fg}; background: {bg}; border: 1px solid {p['border_subtle']}; "
            f"border-radius: 6px; padding: 2px 8px; font-family: {FONT_MONO}; font-size: 10.5px; font-weight: 600;"
        )

    def _style_status_badge(self, status: Dict[str, Any]):
        p = get_palette(self.theme)
        if status.get("online") and status.get("outdated"):
            fg, bg = p["warn"], p["warn_soft"]
            text = "● Outdated · Update Node"
        elif status.get("online"):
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
        if res.get("ok") and res.get("outdated"):
            warn = str(res.get("version_warning") or res.get("message") or "Ubuntu executor is outdated.")
            self._show_setup_feedback(warn, False)
        elif res.get("ok"):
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
    # Live Viewer Controls & Slots (F23 Zero-Reload View-Only + 3-Strike Debounce)
    # ------------------------------------------------------------------

    def _current_novnc_origin(self) -> str:
        cfg = self.controller.get_config()
        return f"{cfg.get('scheme', 'http')}://{cfg.get('host', '')}:{cfg.get('novnc_port', 6080)}"

    def _load_novnc_if_needed(self, *, force: bool = False):
        if self._display_mode == "novnc" and self.novnc_view is not None and hasattr(self.novnc_view, "setUrl"):
            origin = self._current_novnc_origin()
            if force or self._loaded_novnc_origin != origin:
                # Always load stable base URL (view_only=False) so View-Only toggle never changes URL / reloads vnc.html
                url = self.controller.get_novnc_url(view_only=False)
                if url:
                    self._loaded_novnc_origin = origin
                    self.novnc_view.setUrl(QUrl(url))
            apply_novnc_view_only_js(self.novnc_view, self._view_only)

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
            self._offline_strikes = 0
            self.stage_stack.setCurrentIndex(self.PAGE_SETUP)
        elif status.get("online"):
            self._offline_strikes = 0
            was_live = self.stage_stack.currentIndex() == self.PAGE_LIVE
            self.stage_stack.setCurrentIndex(self.PAGE_LIVE)
            if status.get("outdated"):
                warn_msg = str(
                    status.get("version_warning")
                    or status.get("status_copy")
                    or "Ubuntu executor is outdated. Copy remote_node/executor_server.py to the node and restart it."
                )
                self.status_badge.setToolTip(warn_msg)
                self.sys_info_label.setToolTip(warn_msg)
                self.snapshot_meta_label.setText(warn_msg)
            else:
                self.status_badge.setToolTip("")
                self.sys_info_label.setToolTip("")
            if not was_live:
                self._load_novnc_if_needed(force=False)
                if self._display_mode == "snapshot":
                    self.controller.request_snapshot()
        else:
            was_live = self.stage_stack.currentIndex() == self.PAGE_LIVE
            if was_live:
                self._offline_strikes += 1
                if self._offline_strikes < self.OFFLINE_STRIKE_THRESHOLD:
                    # Debounce transient Tailscale/network blips so live VNC session is NOT torn down
                    self.snapshot_meta_label.setText(
                        f"Reconnecting to Ubuntu node ({self._offline_strikes}/{self.OFFLINE_STRIKE_THRESHOLD})..."
                    )
                    return
            self.offline_title.setText(f"{status.get('label') or 'Ubuntu Executor'} Is Offline")
            detail = status.get("error") or status.get("status_copy") or "Could not connect to Ubuntu node."
            self.offline_detail.setText(str(detail))
            self.stage_stack.setCurrentIndex(self.PAGE_OFFLINE)

    def _on_frame_received(self, raw_bytes: bytes):
        if not raw_bytes:
            return
        pm = QPixmap()
        if pm.loadFromData(raw_bytes):
            self._offline_strikes = 0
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

    # ------------------------------------------------------------------
    # Autonomous Task Command Bar & Live Task Control Slots (F24)
    # ------------------------------------------------------------------

    def _on_train_mode_checkbox_toggled(self, checked: bool):
        self.controller.set_train_mode(bool(checked))

    def _on_train_mode_changed(self, enabled: bool):
        val = bool(enabled)
        if hasattr(self, "train_mode_chk") and self.train_mode_chk.isChecked() != val:
            self.train_mode_chk.blockSignals(True)
            self.train_mode_chk.setChecked(val)
            self.train_mode_chk.blockSignals(False)

    def _on_save_last_skill(self):
        res = self.controller.save_last_run_as_skill()
        if res.get("status") == "saved":
            sk = res.get("skill") or {}
            self.snapshot_meta_label.setText(f"Saved learned skill: {sk.get('title') or sk.get('slug', '')}")
            self._render_skills(self.controller.list_learned_skills())
        else:
            self.snapshot_meta_label.setText(str(res.get("error") or "No completed run to save yet."))

    def _on_run_skill(self, slug: str):
        self.reflection_label.clear()
        self._style_verification_pill("Running", "accent")
        self.snapshot_meta_label.setText(f"Replaying learned skill: {slug}")
        res = self.controller.run_learned_skill(
            slug,
            train_mode=bool(self.train_mode_chk.isChecked()),
            async_call=True,
        )
        if isinstance(res, dict) and res.get("status") == "error":
            self._style_verification_pill("Failed", "danger")
            self.snapshot_meta_label.setText(str(res.get("error") or f"Failed to run skill: {slug}"))

    def _on_forget_skill(self, slug: str):
        res = self.controller.delete_learned_skill(slug)
        if res.get("deleted"):
            self.snapshot_meta_label.setText(f"Forgot Ubuntu skill: {slug}")
        self._render_skills(self.controller.list_learned_skills())

    def _on_run_autonomous_task(self):
        goal = self.task_input.text().strip()
        if not goal:
            return
        pause_after = bool(self.pause_after_step_chk.isChecked())
        train_mode = bool(self.train_mode_chk.isChecked())
        self.task_input.clear()
        self.reflection_label.clear()
        self._style_verification_pill("Running", "accent")
        self.snapshot_meta_label.setText(f"Dispatching to Ubuntu: {goal[:90]}")
        submit_kwargs: Dict[str, Any] = {
            "pause_after_step": pause_after,
            "async_call": True,
        }
        if train_mode:
            submit_kwargs["train_mode"] = True
        self.controller.submit_autonomous_task(goal, **submit_kwargs)

    def _on_pause_immediate(self):
        self.controller.pause_task(after_current_step=False)
        self.snapshot_meta_label.setText("Ubuntu automation paused immediately.")

    def _on_pause_after_step(self):
        self.controller.pause_task(after_current_step=True)
        self.snapshot_meta_label.setText("Will pause cleanly after the current Ubuntu step finishes.")

    def _on_resume_task(self):
        steer = self.steer_input.text().strip() or None
        self.steer_input.clear()
        if self.takeover_btn.isChecked():
            self.takeover_btn.blockSignals(True)
            self.takeover_btn.setChecked(False)
            self.takeover_btn.setText("Take Over")
            self.takeover_btn.blockSignals(False)
        self.controller.resume_task(instruction=steer)
        self.snapshot_meta_label.setText(
            f"Resumed Ubuntu task with note: {steer}" if steer else "Resumed Ubuntu task."
        )

    def _on_takeover_toggled(self, active: bool):
        self.takeover_btn.setText("Hand Back" if active else "Take Over")
        if active and self._view_only:
            # Automatically exit View-Only (via zero-reload JS!) so owner can interact directly
            self.view_only_btn.setChecked(False)
        self.controller.takeover_task(active=bool(active))
        self.snapshot_meta_label.setText(
            "Manual Takeover active — Ubuntu automation paused and inputs released."
            if active
            else "Handed control back to Libra."
        )

    def _on_stop_task(self):
        self.approval_banner.hide()
        self._pending_approval = None
        if self.takeover_btn.isChecked():
            self.takeover_btn.blockSignals(True)
            self.takeover_btn.setChecked(False)
            self.takeover_btn.setText("Take Over")
            self.takeover_btn.blockSignals(False)
        self.controller.emergency_stop()
        self._style_verification_pill("Stopped", "danger")
        self.snapshot_meta_label.setText("Stopped active Ubuntu tasks and released all inputs.")

    def _on_approval_requested(self, req: Dict[str, Any]):
        self._pending_approval = dict(req)
        tier = str(req.get("tier") or "amber").upper()
        preview = str(req.get("preview") or req.get("reason") or "Confirm Ubuntu action")
        self.approval_tier_lbl.setText(f"{tier} APPROVAL")
        self.approval_preview_lbl.setText(preview)
        self.approval_banner.show()

    def _on_resolve_approval(self, approved: bool):
        req = self._pending_approval
        self._pending_approval = None
        self.approval_banner.hide()
        if not req:
            return
        self.controller.approve_task(
            str(req.get("job_id") or ""),
            str(req.get("approval_id") or ""),
            approved,
        )

    def _on_job_step_updated(self, _job_id: str, step_rec: Dict[str, Any]):
        thought = str(step_rec.get("thought") or step_rec.get("summary") or step_rec.get("action") or "")
        if thought:
            step_num = step_rec.get("step", "?")
            budget = step_rec.get("max_steps")
            step_lbl = f"Step {step_num}/{budget}" if budget else f"Step {step_num}"
            self.snapshot_meta_label.setText(f"{step_lbl}: {thought[:120]}")

        ver = str(step_rec.get("verification") or "").lower()
        status = str(step_rec.get("status") or "").lower()
        if ver == "no_change":
            self._style_verification_pill("Retrying (no screen change)", "warn")
        elif ver == "error" or status == "error":
            self._style_verification_pill("Step Error", "danger")
        elif ver == "verified":
            self._style_verification_pill("Verified ✓", "ok")
        else:
            self._style_verification_pill("Running", "accent")

        ref_txt = str(step_rec.get("reflection") or step_rec.get("retry_reason") or "").strip()
        self.reflection_label.setText(ref_txt[:180])

    def _on_job_completed(self, outcome: Dict[str, Any]):
        self.approval_banner.hide()
        self._pending_approval = None
        summary = str(outcome.get("summary") or outcome.get("status") or "Task finished.")
        self.snapshot_meta_label.setText(f"Ubuntu task finished: {summary[:120]}")
        status_low = str(outcome.get("status") or "").lower()
        if status_low == "failed":
            self._style_verification_pill("Failed", "danger")
        elif status_low in ("cancelled", "stopped"):
            self._style_verification_pill("Stopped", "danger")
        elif status_low in ("needs_help", "paused"):
            self._style_verification_pill("Needs Attention", "warn")
        else:
            self._style_verification_pill("Completed ✓", "ok")
        self._render_skills(self.controller.list_learned_skills())

    def _on_task_paused_changed(self, paused: bool):
        self.pause_btn.setText("Paused" if paused else "Pause")

    # ------------------------------------------------------------------
    # Viewer Toolbar Handlers (Zero-Reload View-Only & Single-Load Pop-Out)
    # ------------------------------------------------------------------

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
        self._offline_strikes = 0
        self.controller.refresh_status()
        self._load_novnc_if_needed(force=True)
        if self._display_mode == "snapshot":
            self.controller.request_snapshot()

    def _on_view_only_toggled(self, checked: bool):
        """
        F23 Zero-Reload View-Only: toggles noVNC viewOnly live via JS + DOM input shield
        WITHOUT calling setUrl() so the VNC session never drops or re-prompts for a password!
        """
        self._view_only = bool(checked)
        self.view_only_btn.setText("View-Only: On" if checked else "View-Only: Off")
        apply_novnc_view_only_js(self.novnc_view, self._view_only)
        if self._popout_window is not None and self._popout_window.isVisible():
            self._popout_window.set_view_only(self._view_only)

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
            # Preserves existing noVNC session if already loaded for same origin (force=False)
            self._load_novnc_if_needed(force=False)
        else:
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
            self._popout_window.set_view_only(self._view_only)
        else:
            self._popout_window.set_view_only(self._view_only)
            self._popout_window.reload_stream(force=False)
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
            empty = QLabel("No active Ubuntu offload jobs. Enter a goal above or ask Libra to run a task on Ubuntu.")
            empty.setWordWrap(True)
            empty.setProperty("role", "muted")
            self.jobs_layout.addWidget(empty)
        else:
            status_palette = {
                "completed": p["ok"],
                "running": p["accent"],
                "paused": p["warn"],
                "waiting_approval": p["warn"],
                "user_takeover": p["info"],
                "queued": p["info"],
                "failed": p["danger"],
                "cancelled": p["text_dim"],
            }
            active_states = {
                JobStatus.QUEUED.value,
                JobStatus.RUNNING.value,
                JobStatus.PAUSED.value,
                JobStatus.WAITING_APPROVAL.value,
                JobStatus.USER_TAKEOVER.value,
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
                s_lbl = QLabel(st.replace("_", " ").upper())
                s_lbl.setStyleSheet(f"color: {c}; font-family: {FONT_MONO}; font-size: 10px; font-weight: 700;")
                top.addWidget(t_lbl, stretch=1)
                top.addWidget(s_lbl, alignment=Qt.AlignmentFlag.AlignTop)
                cl.addLayout(top)

                step_txt = f"Step {rec.current_step}/{rec.max_steps} · " if rec.current_step else ""
                detail_txt = f"{step_txt}{rec.error or rec.summary or f'Target: {rec.target_node}'}"
                d_lbl = QLabel(detail_txt)
                d_lbl.setWordWrap(True)
                d_lbl.setStyleSheet(f"color: {p['text_muted']}; font-size: 11px;")
                cl.addWidget(d_lbl)

                if st in active_states:
                    mini_row = QHBoxLayout()
                    mini_row.setSpacing(4)
                    jid = rec.id
                    if st in (JobStatus.PAUSED.value, JobStatus.USER_TAKEOVER.value):
                        b_res = QPushButton("Resume")
                        b_res.clicked.connect(lambda _c=False, j=jid: self.controller.resume_task(j))
                        mini_row.addWidget(b_res)
                    else:
                        b_pas = QPushButton("Pause")
                        b_pas.clicked.connect(lambda _c=False, j=jid: self.controller.pause_task(j, after_current_step=False))
                        mini_row.addWidget(b_pas)
                    b_stp = QPushButton("Stop")
                    b_stp.clicked.connect(lambda _c=False, j=jid: self.controller.cancel_job(j))
                    mini_row.addWidget(b_stp)
                    mini_row.addStretch()
                    cl.addLayout(mini_row)

                self.jobs_layout.addWidget(card)
        self.jobs_layout.addStretch()

    def _render_skills(self, skills: List[Dict[str, Any]]):
        while self.skills_layout.count():
            item = self.skills_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        p = get_palette(self.theme)
        items = list(skills or [])
        self.skills_count_lbl.setText(f"{len(items)} skills")
        if not items:
            empty = QLabel(
                "No learned Ubuntu UI skills yet. Run a task with Train Mode enabled or click 'Save Last Run as Skill'."
            )
            empty.setWordWrap(True)
            empty.setProperty("role", "muted")
            self.skills_layout.addWidget(empty)
        else:
            for sk in items[:25]:
                slug = str(sk.get("slug") or sk.get("id") or "")
                title = str(sk.get("title") or slug)
                app_dom = str(sk.get("target_app") or sk.get("target_domain") or "desktop")
                wins = int(sk.get("success_count") or 0)
                step_cnt = len(sk.get("steps") or [])
                card = QFrame()
                card.setObjectName("SkillCard")
                card.setStyleSheet(
                    f"QFrame#SkillCard {{ background: {p['bg_input']}; border: 1px solid {p['border_subtle']}; "
                    f"border-left: 3px solid {p['accent']}; border-radius: 7px; }}"
                    f"QFrame#SkillCard QLabel {{ background: transparent; border: none; }}"
                )
                cl = QVBoxLayout(card)
                cl.setContentsMargins(10, 8, 10, 8)
                cl.setSpacing(4)

                t_lbl = QLabel(title)
                t_lbl.setWordWrap(True)
                t_lbl.setStyleSheet(f"color: {p['text_primary']}; font-weight: 600; font-size: 12px;")
                cl.addWidget(t_lbl)

                meta_lbl = QLabel(f"{app_dom} · {wins} wins · {step_cnt} steps")
                meta_lbl.setStyleSheet(f"color: {p['text_muted']}; font-family: {FONT_MONO}; font-size: 10.5px;")
                cl.addWidget(meta_lbl)

                raw_steps = sk.get("steps") or []
                step_parts = [
                    str(s.get("target_label") or s.get("action") or "").strip()
                    for s in raw_steps[:5]
                    if isinstance(s, dict) and (s.get("target_label") or s.get("action"))
                ]
                if step_parts:
                    steps_summary = " → ".join(step_parts)
                    if len(raw_steps) > 5:
                        steps_summary += " → …"
                    summary_lbl = QLabel(steps_summary)
                    summary_lbl.setObjectName("SkillStepSummary")
                    summary_lbl.setWordWrap(True)
                    summary_lbl.setStyleSheet(f"color: {p['text_secondary']}; font-size: 11px;")
                    cl.addWidget(summary_lbl)

                btn_row = QHBoxLayout()
                btn_row.setSpacing(6)
                run_btn = QPushButton("Run Skill")
                run_btn.setObjectName("primary")
                run_btn.clicked.connect(lambda _c=False, s=slug: self._on_run_skill(s))
                forget_btn = QPushButton("Forget")
                forget_btn.clicked.connect(lambda _c=False, s=slug: self._on_forget_skill(s))
                btn_row.addWidget(run_btn)
                btn_row.addWidget(forget_btn)
                btn_row.addStretch()
                cl.addLayout(btn_row)

                self.skills_layout.addWidget(card)
        self.skills_layout.addStretch()
