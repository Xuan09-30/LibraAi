"""
Project Libra — Primary Assistant View (Editorial Obsidian Linen & Warm Brass)

Houses:
  - Dark-backed WebGL Orb (zero white flash) OR high-craft native QPainter Warm Brass Orb fallback
  - Warm Brass audio amplitude visualizer
  - Multi-session Markdown-formatted conversation feed with collapsible Thinking/Step Trace
  - Real pipeline telemetry strip (no fake hardcoded GPU names)
  - Full backward-compatible widget hooks (`input_box`, `attach_btn`, `mute_btn`,
    `subtitle_label`, `status_banner`, `terminal`, `visualizer`, `orb_view`, `telemetry_labels`)
"""

from __future__ import annotations

import html
import json
import math
import os
import random
import re
import time
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPen,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ui.tokens import FONT_DISPLAY, FONT_MONO, get_palette, get_status_themes


def _render_simple_markdown(text: str, palette: Dict[str, str]) -> str:
    """Lightweight safe Markdown-to-HTML converter for QTextEdit editorial conversation prose."""
    raw = str(text or "")
    # Protect fenced code blocks first
    code_blocks: List[str] = []

    def _stash_code(m: re.Match) -> str:
        lang = html.escape((m.group(1) or "code").strip())
        code = html.escape(m.group(2).strip("\n"))
        idx = len(code_blocks)
        code_blocks.append(
            f"<div style='margin:8px 0;padding:10px 12px;background:{palette['bg_code']};"
            f"border:1px solid {palette['border_default']};border-radius:8px;'>"
            f"<div style='font-size:10px;color:{palette['text_muted']};text-transform:uppercase;"
            f"letter-spacing:0.6px;margin-bottom:4px;font-family:{FONT_MONO};'>{lang}</div>"
            f"<pre style='margin:0;white-space:pre-wrap;color:{palette['accent']};"
            f"font-family:{FONT_MONO};font-size:12px;'>{code}</pre></div>"
        )
        return f"@@CODEBLOCK{idx}@@"

    staged = re.sub(r"```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```", _stash_code, raw)
    safe = html.escape(staged)

    # Inline code
    safe = re.sub(
        r"`([^`\n]+)`",
        lambda m: (
            f"<code style='background:{palette['bg_code']};color:{palette['accent']};"
            f"padding:1px 5px;border-radius:4px;font-family:{FONT_MONO};font-size:12px;'>"
            f"{m.group(1)}</code>"
        ),
        safe,
    )
    # Bold & Italic
    safe = re.sub(r"\*\*([^\*\n]+)\*\*", r"<b>\1</b>", safe)
    safe = re.sub(r"\*([^\*\n]+)\*", r"<i>\1</i>", safe)
    # Line breaks
    safe = safe.replace("\n", "<br>")

    for idx, block in enumerate(code_blocks):
        safe = safe.replace(f"@@CODEBLOCK{idx}@@", block)
    return safe


class WarmBrassAudioVisualizer(QWidget):
    """Smooth brushed Warm Brass acoustic resonance bars (zero neon cyan/purple)."""

    def __init__(self, theme: str = "dark", parent=None):
        super().__init__(parent)
        self.theme = theme
        self.setFixedHeight(44)
        self.num_bars = 32
        self.bar_heights = [0.10] * self.num_bars
        self.target_heights = [0.10] * self.num_bars
        self.is_active = False

        self.anim_timer = QTimer(self)
        self.anim_timer.timeout.connect(self._animate_bars)
        self.anim_timer.start(35)

    def apply_theme(self, theme: str):
        self.theme = theme
        self.update()

    def set_active(self, active: bool):
        self.is_active = bool(active)

    def _animate_bars(self):
        now = time.time()
        for i in range(self.num_bars):
            if self.is_active:
                center_dist = abs(i - self.num_bars / 2) / (self.num_bars / 2)
                boost = max(0.22, 1.0 - (center_dist * 0.58))
                self.target_heights[i] = random.uniform(0.18, 0.94) * boost
            else:
                self.target_heights[i] = 0.08 + 0.045 * math.sin(now * 2.4 + i * 0.32)
            self.bar_heights[i] += (self.target_heights[i] - self.bar_heights[i]) * 0.32
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        p = get_palette(self.theme)
        accent_top = QColor(p["accent_hover"])
        accent_bot = QColor(p["accent"])
        idle_top = QColor(p["text_muted"])
        idle_top.setAlpha(90)
        idle_bot = QColor(p["bg_elevated"])
        idle_bot.setAlpha(140)

        gap = 3.0
        bar_width = max(2.0, (w - (self.num_bars * gap)) / self.num_bars)
        for i in range(self.num_bars):
            x = i * (bar_width + gap) + 1.5
            bar_h = max(3.0, self.bar_heights[i] * (h - 8))
            y = (h - bar_h) / 2.0

            grad = QLinearGradient(x, y, x, y + bar_h)
            if self.is_active:
                grad.setColorAt(0.0, accent_top)
                grad.setColorAt(1.0, accent_bot)
            else:
                grad.setColorAt(0.0, idle_top)
                grad.setColorAt(1.0, idle_bot)

            painter.setBrush(QBrush(grad))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRectF(x, y, bar_width, bar_h), 2.0, 2.0)


class NativeBrassOrbWidget(QWidget):
    """
    Native QPainter Warm Brass Geometric Orb — graceful zero-crash fallback when
    PyQt6-WebEngine is not installed or running headless.
    """

    MODE_COLORS = {
        "normal": "#e1a347",
        "idle": "#e1a347",
        "speaking": "#f0c274",
        "reasoning": "#d28a38",
        "research": "#68a3df",
        "data_science": "#68a3df",
        "urgent": "#de584a",
        "security": "#de584a",
        "gaming": "#45b983",
        "clarify": "#e6a238",
        "night": "#9c7c54",
    }

    def __init__(self, theme: str = "dark", parent=None):
        super().__init__(parent)
        self.theme = theme
        self.setMinimumHeight(250)
        self._phase = 0.0
        self._mic = 0.0
        self._target_mic = 0.0
        self._speaking = False
        self._mode = "normal"
        self._hud_summary = ""

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(40)

    def apply_theme(self, theme: str):
        self.theme = theme
        self.update()

    def set_speech_active(self, active: bool):
        self._speaking = bool(active)

    def set_mic_amplitude(self, val: float):
        try:
            self._target_mic = max(0.0, min(1.0, float(val)))
        except Exception:
            self._target_mic = 0.0

    def set_orb_state(self, mode: str):
        self._mode = str(mode or "normal").lower()
        self.update()

    def update_hud_card(self, card_type: str, payload_json: str):
        try:
            data = json.loads(payload_json) if isinstance(payload_json, str) else (payload_json or {})
        except Exception:
            data = {"summary": str(payload_json)}
        if isinstance(data, dict):
            self._hud_summary = str(data.get("title") or data.get("summary") or card_type).strip()[:64]
        self.update()

    def _tick(self):
        speed = 0.055 if self._speaking else (0.04 if self._mode == "reasoning" else 0.018)
        self._phase = (self._phase + speed) % (math.tau * 100)
        self._mic += (self._target_mic - self._mic) * 0.18
        self._target_mic *= 0.90
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return

        p = get_palette(self.theme)
        painter.fillRect(self.rect(), QColor(p["bg_stage"]))

        cx, cy = w / 2.0, h / 2.0 - 8.0
        base_r = max(44.0, min(w, h) * 0.29)
        accent_hex = self.MODE_COLORS.get(self._mode, p["accent"])
        accent = QColor(accent_hex)

        # Atmospheric warm radial halo
        halo = QRadialGradient(cx, cy, base_r * 1.95)
        glow = QColor(accent)
        glow.setAlpha(46 if self.theme == "dark" else 34)
        halo.setColorAt(0.0, glow)
        halo.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setBrush(QBrush(halo))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(cx, cy), base_r * 1.95, base_r * 1.95)

        # Outer hairline ring
        outer_r = base_r * (1.28 + self._mic * 0.12)
        ring_pen = QPen(accent)
        ring_color = QColor(accent)
        ring_color.setAlpha(75)
        ring_pen.setColor(ring_color)
        ring_pen.setWidthF(1.2)
        painter.setPen(ring_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(cx, cy), outer_r, outer_r)

        # Rotating precision brass arc
        arc_pen = QPen(accent)
        arc_pen.setWidthF(2.2)
        painter.setPen(arc_pen)
        arc_rect = QRectF(cx - base_r, cy - base_r, base_r * 2, base_r * 2)
        start_deg = int((self._phase * 42) % 360)
        painter.drawArc(arc_rect, start_deg * 16, 115 * 16)
        painter.drawArc(arc_rect, ((start_deg + 180) % 360) * 16, 80 * 16)

        # Constellation nodes around inner sphere
        pulse = 1.0 + math.sin(self._phase * 1.8) * 0.04 + self._mic * 0.22
        inner_r = base_r * 0.66 * pulse
        node_count = 14
        pts: List[QPointF] = []
        for i in range(node_count):
            ang = self._phase * 0.6 + (i * math.tau / node_count)
            r_mod = inner_r * (0.88 + 0.12 * math.sin(self._phase * 1.3 + i))
            pts.append(QPointF(cx + math.cos(ang) * r_mod, cy + math.sin(ang) * r_mod * 0.86))

        mesh_color = QColor(accent)
        mesh_color.setAlpha(60)
        painter.setPen(QPen(mesh_color, 1.0))
        for i in range(node_count):
            painter.drawLine(pts[i], pts[(i + 1) % node_count])
            painter.drawLine(pts[i], pts[(i + 3) % node_count])

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(accent))
        for pt in pts:
            painter.drawEllipse(pt, 2.3, 2.3)

        # Center brass medallion
        core_r = base_r * 0.24 * pulse
        core_grad = QRadialGradient(cx - core_r * 0.25, cy - core_r * 0.25, core_r * 1.2)
        core_grad.setColorAt(0.0, QColor("#f5d9a8"))
        core_grad.setColorAt(0.7, accent)
        core_grad.setColorAt(1.0, QColor(accent).darker(145))
        painter.setBrush(QBrush(core_grad))
        painter.drawEllipse(QPointF(cx, cy), core_r, core_r)

        # State caption at bottom
        mode_text = self._mode.replace("_", " ").upper()
        caption = f"RESONANCE CORE · {mode_text}"
        if self._hud_summary:
            caption = f"{mode_text} · {self._hud_summary}"
        painter.setPen(QColor(p["text_muted"]))
        painter.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
        painter.drawText(
            QRectF(12, h - 28, w - 24, 20),
            Qt.AlignmentFlag.AlignCenter,
            caption,
        )


class AssistantView(QWidget):
    """Primary desktop conversation, voice orb, and telemetry workspace."""

    text_submitted = pyqtSignal(str)
    attach_requested = pyqtSignal()
    mute_toggled = pyqtSignal(bool)
    session_changed = pyqtSignal(str)
    new_session_requested = pyqtSignal()

    def __init__(
        self,
        *,
        web_engine_cls: Any = None,
        orb_html_path: str = "",
        theme: str = "dark",
        parent=None,
    ):
        super().__init__(parent)
        self.theme = theme
        self._web_engine_cls = web_engine_cls
        self._orb_html_path = orb_html_path
        self._using_native_orb = False
        self._trace_entries: List[str] = []

        self._init_ui()
        self.apply_theme(theme)

    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(12)

        # 1. Top Header Bar
        header = QHBoxLayout()
        header.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        eyebrow = QLabel("LOCAL WORKSTATION COMPANION")
        eyebrow.setProperty("role", "eyebrow")
        heading = QLabel("Assistant")
        heading.setProperty("role", "display")
        title_col.addWidget(eyebrow)
        title_col.addWidget(heading)
        header.addLayout(title_col)

        header.addStretch()

        self.session_combo = QComboBox()
        self.session_combo.setMinimumWidth(185)
        self.session_combo.addItem("Main Workstation Thread", "default")
        self.session_combo.currentIndexChanged.connect(self._on_session_selected)
        header.addWidget(self.session_combo)

        self.new_chat_btn = QPushButton("+ New Thread")
        self.new_chat_btn.clicked.connect(self.new_session_requested.emit)
        header.addWidget(self.new_chat_btn)

        self.stat_box = QLabel("● Online · Local Workstation")
        self.stat_box.setObjectName("StatPill")
        header.addWidget(self.stat_box)

        self.clock_label = QLabel("")
        self.clock_label.setProperty("role", "mono")
        header.addWidget(self.clock_label)

        root.addLayout(header)

        # 2. Status Banner
        self.status_banner = QLabel("Ready — Say 'Hey Libra' or type below")
        self.status_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.status_banner)

        # 3. Main Split: Orb + Pipeline Vitals (Left) | Editorial Conversation + Trace (Right)
        workspace = QHBoxLayout()
        workspace.setSpacing(14)

        # Left Column
        left_col = QVBoxLayout()
        left_col.setSpacing(10)

        self.orb_container = QFrame()
        self.orb_container.setProperty("stage", True)
        orb_layout = QVBoxLayout(self.orb_container)
        orb_layout.setContentsMargins(6, 6, 6, 6)

        self.orb_view = self._build_orb_widget()
        orb_layout.addWidget(self.orb_view)
        left_col.addWidget(self.orb_container, stretch=5)

        self.visualizer = WarmBrassAudioVisualizer(theme=self.theme, parent=self)
        left_col.addWidget(self.visualizer)

        # Pipeline Telemetry Card
        self.metrics_card = QFrame()
        self.metrics_card.setProperty("card", True)
        m_layout = QVBoxLayout(self.metrics_card)
        m_layout.setContentsMargins(14, 12, 14, 12)
        m_layout.setSpacing(6)

        m_title_row = QHBoxLayout()
        m_title = QLabel("PIPELINE VITALS")
        m_title.setProperty("role", "eyebrow")
        m_title_row.addWidget(m_title)
        m_title_row.addStretch()
        self.interrupt_badge = QLabel("Ctrl+Space Interrupt")
        self.interrupt_badge.setProperty("role", "mono")
        m_title_row.addWidget(self.interrupt_badge)
        m_layout.addLayout(m_title_row)

        self.telemetry_labels: Dict[str, QLabel] = {}
        keys = [
            "WAKEWORD",
            "STT_ENGINE",
            "STT_LATENCY",
            "LLM_CORE",
            "LLM_LATENCY",
            "TTS_ENGINE",
            "VAD_DETECTOR",
            "WEB_AGENT",
        ]
        for idx in range(0, len(keys), 2):
            row = QHBoxLayout()
            row.setSpacing(12)
            for key in keys[idx : idx + 2]:
                cell = QVBoxLayout()
                cell.setSpacing(1)
                k_lbl = QLabel(key.replace("_", " "))
                k_lbl.setProperty("role", "muted")
                k_lbl.setStyleSheet("font-size: 10px;")
                v_lbl = QLabel("--")
                v_lbl.setProperty("role", "mono")
                v_lbl.setStyleSheet("font-size: 11px; font-weight: 600;")
                cell.addWidget(k_lbl)
                cell.addWidget(v_lbl)
                row.addLayout(cell, stretch=1)
                self.telemetry_labels[key] = v_lbl
            m_layout.addLayout(row)

        left_col.addWidget(self.metrics_card, stretch=4)
        workspace.addLayout(left_col, stretch=4)

        # Right Column: Editorial Conversation Feed + Collapsible Thinking Trace
        right_col = QVBoxLayout()
        right_col.setSpacing(8)

        self.trace_toggle_btn = QPushButton("▸ Thinking && Action Trace (0)")
        self.trace_toggle_btn.setCheckable(True)
        self.trace_toggle_btn.setProperty("flat", True)
        self.trace_toggle_btn.toggled.connect(self._toggle_trace_drawer)
        self.trace_toggle_btn.hide()
        right_col.addWidget(self.trace_toggle_btn, alignment=Qt.AlignmentFlag.AlignLeft)

        self.trace_box = QTextEdit()
        self.trace_box.setReadOnly(True)
        self.trace_box.setMaximumHeight(130)
        self.trace_box.hide()
        right_col.addWidget(self.trace_box)

        self.terminal = QTextEdit()
        self.terminal.setReadOnly(True)
        self.terminal.setObjectName("ConversationFeed")
        right_col.addWidget(self.terminal, stretch=1)

        workspace.addLayout(right_col, stretch=7)
        root.addLayout(workspace, stretch=1)

        # 4. Transcript / Attachment Subtitle
        self.subtitle_label = QLabel("Ready — Awaiting vocal prompt, typed command, or file drop")
        self.subtitle_label.setObjectName("SubtitleBar")
        root.addWidget(self.subtitle_label)

        # 5. Bottom Command Composer Bar
        composer_frame = QFrame()
        composer_frame.setProperty("card", True)
        composer_layout = QHBoxLayout(composer_frame)
        composer_layout.setContentsMargins(10, 8, 10, 8)
        composer_layout.setSpacing(8)

        self.attach_btn = QPushButton("Attach")
        self.attach_btn.setToolTip("Attach a local file (.pdf, .docx, .txt, .py, .csv) for security scan & Q&A")
        self.attach_btn.clicked.connect(self.attach_requested.emit)
        composer_layout.addWidget(self.attach_btn)

        self.input_box = QLineEdit()
        self.input_box.setPlaceholderText("Message Libra, or drop a file anywhere in this window...")
        self.input_box.returnPressed.connect(self._emit_text)
        composer_layout.addWidget(self.input_box, stretch=1)

        self.send_btn = QPushButton("Send")
        self.send_btn.setObjectName("primary")
        self.send_btn.clicked.connect(self._emit_text)
        composer_layout.addWidget(self.send_btn)

        self.mute_btn = QPushButton("Audio On")
        self.mute_btn.setCheckable(True)
        self.mute_btn.setToolTip("Toggle silent text-only replies (Mute Kokoro TTS)")
        self.mute_btn.toggled.connect(self.mute_toggled.emit)
        composer_layout.addWidget(self.mute_btn)

        root.addWidget(composer_frame)

    def _build_orb_widget(self) -> QWidget:
        cls = self._web_engine_cls
        if cls is not None and cls is not QWidget:
            try:
                view = cls()
                if hasattr(view, "page"):
                    try:
                        pg = view.page()
                        if pg is not None and hasattr(pg, "setBackgroundColor"):
                            pg.setBackgroundColor(QColor("#141210"))
                    except Exception:
                        pass
                view.setStyleSheet("background: #141210; border: none;")
                if hasattr(view, "setUrl") and self._orb_html_path and os.path.exists(self._orb_html_path):
                    view.setUrl(QUrl.fromLocalFile(self._orb_html_path))
                self._using_native_orb = False
                return view
            except Exception:
                pass
        self._using_native_orb = True
        return NativeBrassOrbWidget(theme=self.theme, parent=self)

    def _emit_text(self):
        self.text_submitted.emit(self.input_box.text())

    def _on_session_selected(self, idx: int):
        sid = self.session_combo.itemData(idx)
        if sid:
            self.session_changed.emit(str(sid))

    def set_sessions(self, sessions: List[Dict[str, Any]], active_id: str = "default"):
        self.session_combo.blockSignals(True)
        self.session_combo.clear()
        seen = set()
        if not sessions:
            self.session_combo.addItem("Main Workstation Thread", "default")
            seen.add("default")
        for s in sessions:
            sid = str(s.get("session_id") or s.get("id") or "")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            title = str(s.get("title") or "Conversation")[:36]
            self.session_combo.addItem(title, sid)
        idx = self.session_combo.findData(active_id)
        if idx >= 0:
            self.session_combo.setCurrentIndex(idx)
        self.session_combo.blockSignals(False)

    def clear_conversation(self) -> None:
        """Clears the conversation feed and collapses/resets the thinking trace drawer."""
        self.terminal.clear()
        self.trace_box.clear()
        self._trace_entries.clear()
        self.trace_toggle_btn.blockSignals(True)
        self.trace_toggle_btn.setChecked(False)
        self.trace_toggle_btn.blockSignals(False)
        self.trace_toggle_btn.setText("▸ Thinking && Action Trace (0)")
        self.trace_toggle_btn.hide()
        self.trace_box.hide()
        self.subtitle_label.setText("New thread ready — Say 'Hey Libra' or type below")

    def load_session_messages(self, messages: List[Dict[str, Any]]) -> None:
        """Clears current view and renders persisted user/assistant turns for a selected thread."""
        self.clear_conversation()
        if not messages:
            return
        for msg in messages:
            role = str(msg.get("role") or "assistant").lower()
            content = str(msg.get("content") or msg.get("text") or "").strip()
            if not content:
                continue
            if role == "user":
                self.append_message("USER", content)
            elif role == "system":
                self.append_message("SYSTEM", content)
            else:
                self.append_message("LIBRA", content)

    def set_worker_ready_state(self, state: str, detail: str = "") -> None:
        """Updates top status pill & banner with truthful worker lifecycle state."""
        p = get_palette(self.theme)
        st = str(state or "ready").strip().lower()
        if st == "initializing":
            label = detail or "Initializing engines…"
            self.stat_box.setText("● Initializing · Local Workstation")
            self.stat_box.setStyleSheet(
                f"color: {p['warn']}; background: {p['warn_soft']}; "
                f"border: 1px solid {p['border_default']}; border-radius: 7px; padding: 5px 11px; font-weight: 600; font-size: 12px;"
            )
            self.update_status_banner(label)
        elif st == "error":
            label = detail or "Worker Offline — Restarting or check Ollama"
            self.stat_box.setText("● Error · Worker Offline")
            self.stat_box.setStyleSheet(
                f"color: {p['danger']}; background: {p['danger_soft']}; "
                f"border: 1px solid {p['danger']}; border-radius: 7px; padding: 5px 11px; font-weight: 600; font-size: 12px;"
            )
            self.update_status_banner(f"Error: {label}" if not label.lower().startswith("error") else label)
        else:
            label = detail or "Ready — Say 'Hey Libra' or type below"
            self.stat_box.setText("● Online · Local Workstation")
            self.stat_box.setStyleSheet(
                f"color: {p['ok']}; background: {p['ok_soft']}; "
                f"border: 1px solid {p['border_default']}; border-radius: 7px; padding: 5px 11px; font-weight: 600; font-size: 12px;"
            )
            self.update_status_banner(label)

    def _toggle_trace_drawer(self, checked: bool):
        self.trace_box.setVisible(checked)
        prefix = "▾" if checked else "▸"
        self.trace_toggle_btn.setText(f"{prefix} Thinking && Action Trace ({len(self._trace_entries)})")

    def apply_theme(self, theme: str):
        self.theme = theme
        p = get_palette(theme)
        self.visualizer.apply_theme(theme)
        if isinstance(self.orb_view, NativeBrassOrbWidget):
            self.orb_view.apply_theme(theme)

        self.stat_box.setStyleSheet(
            f"color: {p['ok']}; background: {p['ok_soft']}; "
            f"border: 1px solid {p['border_default']}; border-radius: 7px; padding: 5px 11px; font-weight: 600; font-size: 12px;"
        )
        self.terminal.setStyleSheet(
            f"""
            QTextEdit#ConversationFeed {{
                background-color: {p['bg_surface']};
                color: {p['text_primary']};
                border: 1px solid {p['border_subtle']};
                border-top: 1px solid {p['border_specular']};
                border-radius: 12px;
                padding: 16px;
                font-size: 13.5px;
            }}
            """
        )
        self.trace_box.setStyleSheet(
            f"""
            QTextEdit {{
                background-color: {p['bg_code']};
                color: {p['text_secondary']};
                border: 1px solid {p['border_subtle']};
                border-radius: 10px;
                padding: 10px;
                font-family: {FONT_MONO};
                font-size: 11.5px;
            }}
            """
        )
        self.subtitle_label.setStyleSheet(
            f"background-color: {p['bg_rail']}; color: {p['text_muted']}; "
            f"border: 1px solid {p['border_subtle']}; border-radius: 8px; padding: 7px 12px; font-size: 12px;"
        )
        self.update_status_banner(self.status_banner.text())

    def update_status_banner(self, text: str):
        self.status_banner.setText(text)
        themes = get_status_themes(self.theme)
        p = get_palette(self.theme)
        upper = str(text or "").upper()
        if "ERROR" in upper or "OFFLINE" in upper or "FAILED" in upper:
            t = {"bg": p["danger_soft"], "color": p["danger"], "border": p["danger"]}
        elif "SPEAKING" in upper:
            t = themes["SPEAKING"]
        elif "RECORDING" in upper or "FOLLOW-UP" in upper or "LISTENING" in upper:
            t = themes["LISTENING"]
        elif "PROCESSING" in upper or "TRANSCRIBING" in upper or "THINKING" in upper or "INITIALIZING" in upper:
            t = themes["THINKING"]
        else:
            t = themes["IDLE"]
        self.status_banner.setStyleSheet(
            f"background: {t['bg']}; color: {t['color']}; "
            f"border: 1px solid {t['border']}; border-radius: 8px; padding: 7px 12px; font-weight: 600; font-size: 12.5px;"
        )

    def _run_orb_js(self, js_cmd: str):
        if hasattr(self.orb_view, "page"):
            try:
                pg = self.orb_view.page()
                if pg is not None and hasattr(pg, "runJavaScript"):
                    pg.runJavaScript(js_cmd)
            except Exception:
                pass

    def set_speech_active(self, active: bool):
        self.visualizer.set_active(active)
        if isinstance(self.orb_view, NativeBrassOrbWidget):
            self.orb_view.set_speech_active(active)
        else:
            self._run_orb_js(f"if (window.setSpeechActive) {{ window.setSpeechActive({str(active).lower()}); }}")

    def set_mic_level(self, level: float):
        if isinstance(self.orb_view, NativeBrassOrbWidget):
            self.orb_view.set_mic_amplitude(level)
        else:
            self._run_orb_js(f"if (window.setMicAmplitude) {{ window.setMicAmplitude({float(level):.3f}); }}")

    def update_hud_card(self, card_type: str, payload_json: str):
        if isinstance(self.orb_view, NativeBrassOrbWidget):
            self.orb_view.update_hud_card(card_type, payload_json)
        else:
            safe_type = json.dumps(card_type)
            safe_payload = json.dumps(payload_json)
            self._run_orb_js(f"if (window.updateHUDCard) {{ window.updateHUDCard({safe_type}, {safe_payload}); }}")

    def set_orb_state(self, mode: str):
        if isinstance(self.orb_view, NativeBrassOrbWidget):
            self.orb_view.set_orb_state(mode)
        else:
            safe_mode = json.dumps(mode)
            self._run_orb_js(f"if (window.setOrbState) {{ window.setOrbState({safe_mode}); }}")

    def append_trace(self, label: str, detail: str, accent_key: str = "accent"):
        p = get_palette(self.theme)
        c = p.get(accent_key, p["accent"])
        entry = (
            f"<div style='margin-bottom:5px;padding:4px 8px;border-left:2px solid {c};'>"
            f"<span style='color:{c};font-weight:600;'>[{html.escape(label)}]</span> "
            f"<span style='color:{p['text_secondary']};'>{html.escape(detail)}</span></div>"
        )
        self._trace_entries.append(entry)
        self.trace_box.append(entry)
        self.trace_toggle_btn.show()
        prefix = "▾" if self.trace_toggle_btn.isChecked() else "▸"
        self.trace_toggle_btn.setText(f"{prefix} Thinking && Action Trace ({len(self._trace_entries)})")

    def append_message(self, sender: str, msg: str):
        p = get_palette(self.theme)
        raw = str(msg or "")

        if sender == "STEP":
            try:
                st = json.loads(raw) if raw.startswith("{") else {}
            except Exception:
                st = {}
            step_i = st.get("step", 1)
            action = str(st.get("action", "act")).upper()
            thought = str(st.get("thought", raw))
            self.append_trace(f"STEP {step_i} · {action}", thought, "accent")
            self.subtitle_label.setText(f"LIBRA [STEP {step_i}]: {thought[:110]}")
            return

        if sender == "THOUGHT_STEP":
            try:
                st = json.loads(raw) if raw.startswith("{") else {}
            except Exception:
                st = {}
            title = str(st.get("title", "THOUGHT"))
            detail = str(st.get("detail", raw))
            self.append_trace(title, detail, "warn")
            return

        if sender == "THOUGHT":
            self.append_trace("THINKING", raw, "warn")
            return

        if sender == "LIBRA":
            # Extract optional <think>...</think> into collapsible trace drawer
            think_matches = re.findall(r"<think>([\s\S]*?)</think>", raw, flags=re.IGNORECASE)
            for t in think_matches:
                if t.strip():
                    self.append_trace("REASONING", t.strip(), "warn")
            clean_body = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.IGNORECASE).strip() or raw
            body_html = _render_simple_markdown(clean_body, p)
            flat_preview = re.sub(r"```[\s\S]*?```", "", clean_body)
            flat_preview = re.sub(r"[*_`#]+", "", flat_preview)
            flat_preview = re.sub(r"\s+", " ", flat_preview).strip()
            self.subtitle_label.setText(f"LIBRA: {flat_preview[:135]}")
            entry = (
                f"<div style='margin:0 0 14px 0;padding:10px 14px;background:{p['bg_canvas']};"
                f"border-left:2px solid {p['accent']};border-radius:8px;'>"
                f"<div style='font-size:11px;font-weight:700;letter-spacing:0.6px;color:{p['accent']};"
                f"margin-bottom:4px;'>LIBRA</div>"
                f"<div style='color:{p['text_primary']};line-height:1.6;'>{body_html}</div></div>"
            )
        elif sender == "USER":
            self.subtitle_label.setText(f"USER: {raw}")
            entry = (
                f"<div style='margin:0 0 12px 0;padding:10px 14px;background:{p['bg_bubble_user']};"
                f"border:1px solid {p['border_subtle']};border-radius:10px;'>"
                f"<div style='font-size:11px;font-weight:600;letter-spacing:0.5px;color:{p['text_muted']};"
                f"margin-bottom:3px;'>YOU</div>"
                f"<div style='color:{p['text_primary']};line-height:1.55;'>{html.escape(raw)}</div></div>"
            )
        elif sender in ("SECURITY", "ERROR"):
            color = p["danger"]
            bg = p["danger_soft"]
            self.subtitle_label.setText(f"{sender}: {raw[:120]}")
            entry = (
                f"<div style='margin:0 0 10px 0;padding:8px 12px;background:{bg};"
                f"border-left:3px solid {color};border-radius:6px;'>"
                f"<span style='color:{color};font-weight:700;font-size:11.5px;'>[{sender}]</span> "
                f"<span style='color:{p['text_primary']};'>{html.escape(raw)}</span></div>"
            )
        else:
            entry = (
                f"<div style='margin:0 0 10px 0;padding:7px 12px;background:{p['bg_rail']};"
                f"border-left:2px solid {p['warn']};border-radius:6px;'>"
                f"<span style='color:{p['warn']};font-weight:600;font-size:11px;'>[{html.escape(sender)}]</span> "
                f"<span style='color:{p['text_secondary']};font-size:12.5px;'>{html.escape(raw)}</span></div>"
            )

        self.terminal.append(entry)
        sb = self.terminal.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())
