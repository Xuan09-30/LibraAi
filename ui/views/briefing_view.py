"""
Project Libra — Single Unified Daily Briefing View (F2 / F11)

Consumes `core.briefing.BriefingAndWorkspaces.generate_tactical_briefing` off the UI
thread so the Desktop GUI stays silky-responsive, renders the exact same 3-bullet
editorial digest and real telemetry as the Host Web Companion (zero fabricated numbers),
and supports one-click spoken playback via Kokoro TTS.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core.briefing import BriefingAndWorkspaces
from ui.tokens import FONT_DISPLAY, FONT_MONO, get_palette


class DailyBriefingView(QWidget):
    """Unified editorial Daily Briefing workspace for the Main PC Desktop GUI."""

    briefing_loaded = pyqtSignal(dict)
    briefing_failed = pyqtSignal(str)
    speak_requested = pyqtSignal(str)

    def __init__(
        self,
        *,
        briefing_provider: Optional[Callable[[], Any]] = None,
        memory_provider: Optional[Callable[[], Any]] = None,
        theme: str = "dark",
        parent=None,
    ):
        super().__init__(parent)
        self._briefing_provider = briefing_provider
        self._memory_provider = memory_provider
        self.theme = theme
        self._loading = False
        self._last_card: Optional[Dict[str, Any]] = None

        self.briefing_loaded.connect(self._render_card)
        self.briefing_failed.connect(self._render_error)

        self._init_ui()
        self.apply_theme(theme)

    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(14)

        # Header
        header = QHBoxLayout()
        header.setSpacing(12)

        t_col = QVBoxLayout()
        t_col.setSpacing(2)
        eyebrow = QLabel("UNIFIED MORNING DIGEST")
        eyebrow.setProperty("role", "eyebrow")
        title = QLabel("Daily Briefing")
        title.setProperty("role", "display")
        self.meta_label = QLabel("One unified briefing across Desktop & Host Web — cached daily for instant load.")
        self.meta_label.setProperty("role", "muted")
        t_col.addWidget(eyebrow)
        t_col.addWidget(title)
        t_col.addWidget(self.meta_label)
        header.addLayout(t_col)

        header.addStretch()

        self.listen_btn = QPushButton("Listen")
        self.listen_btn.setEnabled(False)
        self.listen_btn.clicked.connect(self._on_listen)
        header.addWidget(self.listen_btn)

        self.refresh_btn = QPushButton("Refresh Live")
        self.refresh_btn.setObjectName("primary")
        self.refresh_btn.clicked.connect(lambda: self.load_briefing(force=True))
        header.addWidget(self.refresh_btn)

        root.addLayout(header)

        div = QFrame()
        div.setProperty("divider", True)
        root.addWidget(div)

        # Scrollable Editorial Body
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 4, 4, 4)
        body_layout.setSpacing(16)

        # 1. Three-Bullet Editorial Digest Card
        self.digest_card = QFrame()
        self.digest_card.setProperty("card", True)
        d_layout = QVBoxLayout(self.digest_card)
        d_layout.setContentsMargins(22, 20, 22, 20)
        d_layout.setSpacing(12)

        d_head = QHBoxLayout()
        d_eyebrow = QLabel("TODAY'S THREE POINTS")
        d_eyebrow.setProperty("role", "eyebrow")
        d_head.addWidget(d_eyebrow)
        d_head.addStretch()
        self.cache_badge = QLabel("Ready")
        self.cache_badge.setProperty("role", "mono")
        d_head.addWidget(self.cache_badge)
        d_layout.addLayout(d_head)

        self.bullets_layout = QVBoxLayout()
        self.bullets_layout.setSpacing(10)
        placeholder = QLabel("Click 'Refresh Live' or open this view to load today's briefing.")
        placeholder.setProperty("role", "secondary")
        self.bullets_layout.addWidget(placeholder)
        d_layout.addLayout(self.bullets_layout)

        body_layout.addWidget(self.digest_card)

        # 2. Four Real Telemetry Tiles (zero fabricated metrics)
        tiles_grid = QGridLayout()
        tiles_grid.setSpacing(12)

        self.weather_tile = self._make_tile("WEATHER", "--", "Waiting for weather telemetry")
        self.hardware_tile = self._make_tile("WORKSTATION", "--", "Waiting for hardware sensors")
        self.git_tile = self._make_tile("GIT WORKSPACE", "--", "Checking repository")
        self.reminders_tile = self._make_tile("REMINDERS", "--", "Checking schedule")

        tiles_grid.addWidget(self.weather_tile[0], 0, 0)
        tiles_grid.addWidget(self.hardware_tile[0], 0, 1)
        tiles_grid.addWidget(self.git_tile[0], 1, 0)
        tiles_grid.addWidget(self.reminders_tile[0], 1, 1)
        body_layout.addLayout(tiles_grid)

        # 3. Upcoming Reminders List (flat section)
        self.reminders_list_card = QFrame()
        self.reminders_list_card.setProperty("card", True)
        rl_layout = QVBoxLayout(self.reminders_list_card)
        rl_layout.setContentsMargins(20, 16, 20, 16)
        rl_layout.setSpacing(8)
        rl_title = QLabel("ACTIVE REMINDERS")
        rl_title.setProperty("role", "eyebrow")
        rl_layout.addWidget(rl_title)
        self.reminders_items_layout = QVBoxLayout()
        self.reminders_items_layout.setSpacing(6)
        rl_layout.addLayout(self.reminders_items_layout)
        body_layout.addWidget(self.reminders_list_card)

        body_layout.addStretch()
        scroll.setWidget(body)
        root.addWidget(scroll, stretch=1)

    def _make_tile(self, kicker: str, value: str, sub: str):
        frame = QFrame()
        frame.setProperty("card", True)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 15, 18, 15)
        layout.setSpacing(4)

        k_lbl = QLabel(kicker)
        k_lbl.setProperty("role", "eyebrow")
        v_lbl = QLabel(value)
        v_lbl.setStyleSheet(f"font-family: {FONT_DISPLAY}; font-size: 20px; font-weight: 600;")
        s_lbl = QLabel(sub)
        s_lbl.setWordWrap(True)
        s_lbl.setProperty("role", "muted")

        layout.addWidget(k_lbl)
        layout.addWidget(v_lbl)
        layout.addWidget(s_lbl)
        return frame, v_lbl, s_lbl

    def apply_theme(self, theme: str):
        self.theme = theme
        if self._last_card:
            self._render_card(self._last_card)

    def _get_engine(self) -> BriefingAndWorkspaces:
        if callable(self._briefing_provider):
            eng = self._briefing_provider()
            if eng is not None:
                return eng
        mem = self._memory_provider() if callable(self._memory_provider) else None
        return BriefingAndWorkspaces(memory=mem)

    def load_briefing(self, force: bool = False):
        if self._loading:
            return
        self._loading = True
        self.refresh_btn.setEnabled(False)
        self.refresh_btn.setText("Refreshing..." if force else "Loading...")
        self.cache_badge.setText("Fetching telemetry...")

        def _worker():
            try:
                engine = self._get_engine()
                card = engine.generate_tactical_briefing(force=force, deliver_audio=False)
                if isinstance(card, dict):
                    self.briefing_loaded.emit(dict(card))
                elif hasattr(card, "_data") and isinstance(card._data, dict):
                    self.briefing_loaded.emit(dict(card._data))
                else:
                    self.briefing_loaded.emit({"bullets": [str(card)], "spoken_text": str(card)})
            except Exception as exc:
                self.briefing_failed.emit(str(exc))

        threading.Thread(target=_worker, daemon=True, name="DesktopBriefingWorker").start()

    def showEvent(self, event):
        super().showEvent(event)
        if self._last_card is None and not self._loading:
            self.load_briefing(force=False)

    def _clear_layout(self, layout: QVBoxLayout):
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

    def _render_card(self, card: Dict[str, Any]):
        self._loading = False
        self._last_card = card
        self.refresh_btn.setEnabled(True)
        self.refresh_btn.setText("Refresh Live")

        p = get_palette(self.theme)
        date_str = str(card.get("date") or "Today")
        city_str = str(card.get("city") or "Local")
        cached = bool(card.get("cached", False))
        deferred = bool(card.get("gaming_mode_deferred_llm", False))

        status_txt = "Cached today" if cached else "Freshly synthesized"
        if deferred:
            status_txt += " · Gaming Shield CPU-safe"
        self.meta_label.setText(f"{date_str} · {city_str} · {status_txt}")
        self.cache_badge.setText(status_txt)

        spoken = str(card.get("spoken_text") or "").strip()
        self.listen_btn.setEnabled(bool(spoken))

        # Render 3 editorial bullets
        self._clear_layout(self.bullets_layout)
        bullets: List[str] = card.get("bullets") or []
        if not bullets:
            bullets = ["• Daily briefing is ready, with no urgent items to flag today."]
        for b in bullets:
            clean = str(b).strip().lstrip("•-* ").strip()
            row = QFrame()
            row.setObjectName("BulletRow")
            row.setStyleSheet(
                f"QFrame#BulletRow {{ background: {p['bg_input']}; border: 1px solid {p['border_subtle']}; "
                f"border-left: 3px solid {p['accent']}; border-radius: 6px; }}"
                f"QFrame#BulletRow QLabel {{ background: transparent; border: none; }}"
            )
            rl = QHBoxLayout(row)
            rl.setContentsMargins(14, 10, 14, 10)
            lbl = QLabel(clean)
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {p['text_primary']}; font-size: 13.5px; line-height: 1.55;")
            rl.addWidget(lbl)
            self.bullets_layout.addWidget(row)

        # Render 4 telemetry tiles cleanly (zero fabricated numbers!)
        t = card.get("telemetry") or {}
        w = t.get("weather") or {}
        h = t.get("hardware") or {}
        g = t.get("git") or {}
        r = t.get("reminders") or {}

        if w.get("available") and w.get("temp_c") is not None:
            self.weather_tile[1].setText(f"{w['temp_c']}°C")
            rain_part = f" · {w['rain_chance']}% rain" if w.get("rain_chance") is not None else ""
            self.weather_tile[2].setText(f"{w.get('city') or city_str} — {w.get('condition') or 'Clear'}{rain_part}")
        else:
            self.weather_tile[1].setText("Unavailable")
            self.weather_tile[2].setText("Weather sensor offline (deterministic fallback)")

        if h.get("available"):
            cpu = h.get("cpu_percent")
            ram = h.get("ram_percent")
            gpu_t = h.get("gpu_temp_c")
            nvme = h.get("nvme_free_gb")
            self.hardware_tile[1].setText(f"CPU {round(float(cpu))}%" if cpu is not None else "Online")
            parts = []
            if ram is not None:
                parts.append(f"RAM {round(float(ram))}%")
            if gpu_t is not None:
                parts.append(f"GPU {round(float(gpu_t))}°C")
            if nvme is not None:
                parts.append(f"{float(nvme):.0f} GB free")
            self.hardware_tile[2].setText(" · ".join(parts) if parts else "Local sensors active")
        else:
            self.hardware_tile[1].setText("Unavailable")
            self.hardware_tile[2].setText("Hardware metrics unavailable")

        if g.get("available"):
            self.git_tile[1].setText(str(g.get("branch") or "Repository"))
            self.git_tile[2].setText(str(g.get("summary") or f"{g.get('dirty_count', 0)} modified files"))
        else:
            self.git_tile[1].setText("Unavailable")
            self.git_tile[2].setText("No git repository detected")

        if r.get("available"):
            cnt = int(r.get("count", 0))
            self.reminders_tile[1].setText(f"{cnt} Active")
            self.reminders_tile[2].setText("Queued for today" if cnt > 0 else "Clear schedule today")
        else:
            self.reminders_tile[1].setText("0 Active")
            self.reminders_tile[2].setText("Reminder schedule offline")

        # Reminder items list
        self._clear_layout(self.reminders_items_layout)
        items = r.get("items") or []
        if not items:
            none_lbl = QLabel("No overdue or due-today reminders.")
            none_lbl.setProperty("role", "muted")
            self.reminders_items_layout.addWidget(none_lbl)
        else:
            for item in items[:8]:
                if isinstance(item, dict):
                    txt = str(item.get("task") or item.get("title") or item)
                    due = str(item.get("due_time") or item.get("due") or "")
                    line = f"• {txt}" + (f"  ({due})" if due else "")
                else:
                    line = f"• {item}"
                lbl = QLabel(line)
                lbl.setWordWrap(True)
                lbl.setProperty("role", "secondary")
                self.reminders_items_layout.addWidget(lbl)

    def _render_error(self, message: str):
        self._loading = False
        self.refresh_btn.setEnabled(True)
        self.refresh_btn.setText("Refresh Live")
        self.cache_badge.setText("Error")
        self._clear_layout(self.bullets_layout)
        err = QLabel(f"Could not generate daily briefing: {message}")
        err.setWordWrap(True)
        err.setStyleSheet(f"color: {get_palette(self.theme)['danger']}; font-size: 13px;")
        self.bullets_layout.addWidget(err)

    def _on_listen(self):
        if self._last_card and self._last_card.get("spoken_text"):
            self.speak_requested.emit(str(self._last_card["spoken_text"]))
