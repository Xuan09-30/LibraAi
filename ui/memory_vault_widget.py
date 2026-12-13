"""
Project Libra — Inspectable Memory Vault (Embedded Panel + Dialog Wrapper)
Obsidian Linen & Warm Brass (Dark) · Alabaster Folio & Deep Ink (Light)
Uses shared MemoryCore with `exclude_guest_namespaces=True` so Host's Desktop
Vault never leaks guest-namespaced facts (`user:*`).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.memory import MemoryCore, SemanticMemory
from ui.tokens import FONT_DISPLAY, FONT_MONO, get_palette, get_shared_qss


def _open_directory_cross_platform(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    norm = os.path.normpath(path)
    try:
        if sys.platform == "win32":
            os.startfile(norm)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", norm])
        else:
            subprocess.Popen(["xdg-open", norm])
        return True
    except Exception:
        return False


class FactCard(QFrame):
    pin_toggled = pyqtSignal(int, bool)
    edit_requested = pyqtSignal(dict)
    delete_requested = pyqtSignal(int)

    def __init__(self, fact: Dict[str, Any], theme: str = "dark", parent=None):
        super().__init__(parent)
        self.fact = fact
        self.fact_id = fact["id"]
        self.pinned = bool(fact.get("pinned", False))
        self.theme = theme
        self.init_ui()

    def init_ui(self):
        p = get_palette(self.theme)
        self.setObjectName("FactCard")
        border_color = p["accent_border"] if self.pinned else p["border_subtle"]
        bg_color = p["bg_elevated"] if self.pinned else p["bg_surface"]

        self.setStyleSheet(
            f"""
            QFrame#FactCard {{
                background-color: {bg_color};
                border: 1px solid {border_color};
                border-top: 1px solid {p['border_specular']};
                border-radius: 10px;
            }}
            QFrame#FactCard:hover {{
                border-color: {p['border_strong']};
            }}
            QFrame#FactCard QLabel {{
                background: transparent;
            }}
            """
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        header.setSpacing(8)

        self.pin_btn = QPushButton("★" if self.pinned else "☆")
        self.pin_btn.setFixedSize(28, 28)
        pin_color = p["accent"] if self.pinned else p["text_dim"]
        self.pin_btn.setStyleSheet(
            f"""
            QPushButton {{
                background: transparent;
                color: {pin_color};
                border: none;
                font-size: 15px;
                padding: 0;
                min-height: 24px;
            }}
            QPushButton:hover {{ color: {p['accent_hover']}; }}
            """
        )
        self.pin_btn.setToolTip("Pin or unpin note")
        self.pin_btn.clicked.connect(self._toggle_pin)
        header.addWidget(self.pin_btn)

        key_label = QLabel(f"{self.fact.get('entity', '')}.{self.fact.get('relation', '')}")
        key_label.setStyleSheet(f"color: {p['text_muted']}; font-family: {FONT_MONO}; font-size: 11.5px;")
        header.addWidget(key_label)

        header.addStretch()

        cat_name = str(self.fact.get("category", "general") or "general").capitalize()
        cat_badge = QLabel(cat_name)
        cat_badge.setStyleSheet(
            f"color: {p['accent']}; background: {p['accent_soft']}; "
            f"border: 1px solid {p['accent_border']}; padding: 2px 8px; border-radius: 5px; font-size: 11px; font-weight: 600;"
        )
        header.addWidget(cat_badge)

        time_str = str(self.fact.get("updated_at", ""))[:16]
        time_lbl = QLabel(time_str)
        time_lbl.setStyleSheet(f"color: {p['text_dim']}; font-size: 11px;")
        header.addWidget(time_lbl)

        layout.addLayout(header)

        self.body_label = QLabel(str(self.fact.get("value", "")))
        self.body_label.setWordWrap(True)
        self.body_label.setStyleSheet(f"color: {p['text_primary']}; font-size: 13.5px; line-height: 1.5;")
        layout.addWidget(self.body_label)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        actions.addStretch()

        edit_btn = QPushButton("Edit")
        edit_btn.setStyleSheet(
            f"""
            QPushButton {{
                background-color: {p['bg_input']};
                color: {p['text_secondary']};
                border: 1px solid {p['border_default']};
                border-radius: 6px;
                padding: 4px 12px;
                min-height: 26px;
                font-size: 12px;
            }}
            QPushButton:hover {{
                background-color: {p['bg_hover']};
                color: {p['text_primary']};
            }}
            """
        )
        edit_btn.clicked.connect(lambda: self.edit_requested.emit(self.fact))
        actions.addWidget(edit_btn)

        del_btn = QPushButton("Delete")
        del_btn.setStyleSheet(
            f"""
            QPushButton {{
                background-color: transparent;
                color: {p['text_muted']};
                border: 1px solid {p['border_subtle']};
                border-radius: 6px;
                padding: 4px 12px;
                min-height: 26px;
                font-size: 12px;
            }}
            QPushButton:hover {{
                background-color: {p['danger_soft']};
                color: {p['danger']};
                border-color: {p['danger']};
            }}
            """
        )
        del_btn.clicked.connect(lambda: self.delete_requested.emit(self.fact_id))
        actions.addWidget(del_btn)

        layout.addLayout(actions)

    def _toggle_pin(self):
        self.pin_toggled.emit(self.fact_id, not self.pinned)


class EditFactDialog(QDialog):
    def __init__(self, fact: Dict[str, Any], theme: str = "dark", parent=None):
        super().__init__(parent)
        self.fact = fact
        self.theme = theme
        self.setWindowTitle("Edit memory note")
        self.resize(520, 300)
        self.setStyleSheet(get_shared_qss(theme))
        self.init_ui()

    def init_ui(self):
        p = get_palette(self.theme)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        title = QLabel(f"Memory Note · {self.fact.get('entity', '')}.{self.fact.get('relation', '')}")
        title.setStyleSheet(f"font-family: {FONT_DISPLAY}; font-size: 17px; font-weight: 600; color: {p['text_primary']};")
        layout.addWidget(title)

        cat_layout = QHBoxLayout()
        cat_lbl = QLabel("Category")
        cat_lbl.setProperty("role", "secondary")
        self.cat_edit = QLineEdit(str(self.fact.get("category", "general") or "general"))
        cat_layout.addWidget(cat_lbl)
        cat_layout.addWidget(self.cat_edit, stretch=1)
        layout.addLayout(cat_layout)

        self.text_edit = QTextEdit()
        self.text_edit.setPlainText(str(self.fact.get("value", "")))
        layout.addWidget(self.text_edit, stretch=1)

        btns = QHBoxLayout()
        btns.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(cancel_btn)

        save_btn = QPushButton("Save note")
        save_btn.setObjectName("primary")
        save_btn.clicked.connect(self.accept)
        btns.addWidget(save_btn)

        layout.addLayout(btns)

    def get_data(self) -> Dict[str, str]:
        return {
            "value": self.text_edit.toPlainText().strip(),
            "category": self.cat_edit.text().strip() or "general",
        }


class MemoryVaultPanel(QWidget):
    """Embeddable Host-only Memory Vault view for the primary Desktop Workstation."""

    def __init__(self, memory: Optional[SemanticMemory] = None, theme: str = "dark", parent=None):
        super().__init__(parent)
        self.memory = memory or SemanticMemory()
        self.theme = theme
        self._init_ui()
        self.refresh_facts()

    def set_memory(self, memory: Optional[SemanticMemory]):
        if memory is not None:
            self.memory = memory
            self.refresh_facts()

    def apply_theme(self, theme: str):
        self.theme = theme
        self.setStyleSheet(get_shared_qss(theme))
        self.refresh_facts()

    def _init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(24, 22, 24, 20)
        main_layout.setSpacing(14)

        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)

        eyebrow = QLabel("HOST PERSONAL CONTEXT")
        eyebrow.setProperty("role", "eyebrow")
        title = QLabel("Memory Vault")
        title.setProperty("role", "display")
        sub = QLabel("Saved notes, pinned preferences, and Markdown-synced facts. Sandboxed guest notes stay isolated.")
        sub.setProperty("role", "muted")

        title_box.addWidget(eyebrow)
        title_box.addWidget(title)
        title_box.addWidget(sub)
        header.addLayout(title_box)

        header.addStretch()

        self.vault_path_btn = QPushButton("Open vault folder")
        self.vault_path_btn.clicked.connect(self._open_vault_folder)
        header.addWidget(self.vault_path_btn)

        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh_facts)
        header.addWidget(self.refresh_btn)

        main_layout.addLayout(header)

        divider = QFrame()
        divider.setProperty("divider", True)
        main_layout.addWidget(divider)

        controls = QHBoxLayout()
        controls.setSpacing(10)

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("Search saved memory notes...")
        self.search_box.textChanged.connect(self.refresh_facts)
        controls.addWidget(self.search_box, stretch=6)

        self.cat_filter = QComboBox()
        self.cat_filter.addItem("All categories")
        self.cat_filter.currentTextChanged.connect(self.refresh_facts)
        controls.addWidget(self.cat_filter, stretch=3)

        add_btn = QPushButton("+ Add note")
        add_btn.setObjectName("primary")
        add_btn.clicked.connect(self._create_fact_dialog)
        controls.addWidget(add_btn, stretch=2)

        main_layout.addLayout(controls)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll_content = QWidget()
        self.cards_layout = QVBoxLayout(self.scroll_content)
        self.cards_layout.setContentsMargins(0, 4, 4, 4)
        self.cards_layout.setSpacing(10)
        self.scroll.setWidget(self.scroll_content)

        main_layout.addWidget(self.scroll, stretch=1)

    def _fetch_host_facts(self, query: Optional[str] = None, category: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetches facts while strictly excluding sandboxed guest `user:*` namespaces."""
        if not self.memory:
            return []
        if hasattr(self.memory, "get_all_vault_facts"):
            try:
                facts = self.memory.get_all_vault_facts(
                    query=query,
                    category=category,
                    exclude_guest_namespaces=True,
                )
            except TypeError:
                facts = self.memory.get_all_vault_facts(query=query, category=category)
        elif hasattr(self.memory, "get_vault_facts"):
            try:
                facts = self.memory.get_vault_facts(
                    query=query,
                    category=category,
                    exclude_guest_namespaces=True,
                )
            except TypeError:
                facts = self.memory.get_vault_facts(query=query, category=category)
        else:
            facts = []

        # Defensive client-side exclusion of guest-namespaced keys (`user:<email>` / `guest-`)
        filtered: List[Dict[str, Any]] = []
        for f in facts or []:
            ent = str(f.get("entity", "") or "").lower()
            rel = str(f.get("relation", "") or "").lower()
            if ent.startswith("user:") or rel.startswith("user:") or "guest.libra.local" in ent or "guest.libra.local" in rel:
                continue
            filtered.append(f)
        return filtered

    def refresh_facts(self):
        while self.cards_layout.count():
            item = self.cards_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

        query = self.search_box.text().strip()
        cat_text = self.cat_filter.currentText()
        category = None if cat_text in ("", "All categories", "ALL CATEGORIES") else cat_text.lower()

        facts = self._fetch_host_facts(query=query or None, category=category)
        all_facts = self._fetch_host_facts()

        all_categories = sorted(
            {str(f.get("category", "general") or "general").lower() for f in all_facts}
        )
        current_cat = self.cat_filter.currentText()
        self.cat_filter.blockSignals(True)
        self.cat_filter.clear()
        self.cat_filter.addItem("All categories")
        for c in all_categories:
            if c:
                self.cat_filter.addItem(c.capitalize())
        idx = self.cat_filter.findText(current_cat)
        if idx >= 0:
            self.cat_filter.setCurrentIndex(idx)
        self.cat_filter.blockSignals(False)

        if not facts:
            no_data = QLabel("No memory notes match this filter yet. Click '+ Add note' to save context for Libra.")
            no_data.setProperty("role", "muted")
            no_data.setAlignment(Qt.AlignmentFlag.AlignCenter)
            no_data.setStyleSheet("padding: 36px 16px;")
            self.cards_layout.addWidget(no_data)
        else:
            for fact in facts:
                card = FactCard(fact, theme=self.theme, parent=self.scroll_content)
                card.pin_toggled.connect(self._on_pin_toggled)
                card.edit_requested.connect(self._on_edit_fact)
                card.delete_requested.connect(self._on_delete_fact)
                self.cards_layout.addWidget(card)

        self.cards_layout.addStretch()

    def _on_pin_toggled(self, fact_id: int, new_pinned: bool):
        if hasattr(self.memory, "pin_vault_fact"):
            self.memory.pin_vault_fact(fact_id, new_pinned)
        elif hasattr(self.memory, "update_vault_fact"):
            self.memory.update_vault_fact(fact_id, value=None, pinned=new_pinned)
        self.refresh_facts()

    def _on_edit_fact(self, fact: Dict[str, Any]):
        dlg = EditFactDialog(fact, theme=self.theme, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            data = dlg.get_data()
            if data["value"]:
                self.memory.update_vault_fact(fact["id"], data["value"], category=data["category"])
                self.refresh_facts()

    def _on_delete_fact(self, fact_id: int):
        reply = QMessageBox.question(
            self,
            "Delete memory note",
            "Permanently delete this memory note from your vault?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.memory.delete_vault_fact(fact_id)
            self.refresh_facts()

    def _create_fact_dialog(self):
        new_fact = {
            "id": 0,
            "entity": "user",
            "relation": "note",
            "value": "",
            "category": "general",
            "pinned": False,
        }
        dlg = EditFactDialog(new_fact, theme=self.theme, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            data = dlg.get_data()
            if data["value"]:
                self.memory.upsert_semantic_fact(
                    entity="user",
                    relation=f"fact_{int(time.time())}",
                    value=data["value"],
                    category=data["category"],
                    pinned=False,
                )
                self.refresh_facts()

    def _open_vault_folder(self):
        vault_dir = getattr(self.memory, "vault_dir", None)
        if vault_dir:
            _open_directory_cross_platform(vault_dir)


class MemoryVaultWidget(QDialog):
    """
    Backward-compatible standalone Dialog wrapper around `MemoryVaultPanel`.
    Preserves `MemoryVaultWidget(memory=..., parent=...)`, `refresh_facts()`,
    `search_box`, `cat_filter`, and `_open_vault_folder()`.
    """

    def __init__(self, memory: Optional[SemanticMemory] = None, theme: str = "dark", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Memory Vault — Project Libra")
        self.resize(920, 680)
        self.setStyleSheet(get_shared_qss(theme))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.panel = MemoryVaultPanel(memory=memory, theme=theme, parent=self)
        layout.addWidget(self.panel)

        # Expose panel attributes for backward compatibility
        self.memory = self.panel.memory
        self.search_box = self.panel.search_box
        self.cat_filter = self.panel.cat_filter
        self.vault_path_btn = self.panel.vault_path_btn
        self.cards_layout = self.panel.cards_layout

    def refresh_facts(self):
        self.panel.refresh_facts()

    def _open_vault_folder(self):
        self.panel._open_vault_folder()
