"""
Project Libra — Editorial Design Tokens & PyQt6 QSS Theme Engine (v12.0.0)
Identity:
  - Dark (Default): Obsidian Linen & Warm Brass
  - Light:          Alabaster Folio & Deep Ink
Zero purple-on-dark, zero neon cyan, warm layered elevation & crisp hairlines.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict

_TOKENS_PATH = os.path.join(os.path.dirname(__file__), "tokens.json")

FONT_SANS = '"Segoe UI Variable", "DM Sans", "Segoe UI", "Inter", sans-serif'
FONT_DISPLAY = '"Georgia", "Fraunces", serif'
FONT_MONO = '"JetBrains Mono", "Cascadia Code", Consolas, monospace'

DEFAULT_DARK_PALETTE: Dict[str, str] = {
    "bg_canvas": "#141210",
    "bg_app": "#141210",
    "bg_rail": "#1c1917",
    "bg_surface": "#24201d",
    "bg_card": "#24201d",
    "bg_elevated": "#2e2925",
    "bg_card_hover": "#37312c",
    "bg_hover": "#37312c",
    "bg_input": "#1a1816",
    "bg_bubble_user": "#322b25",
    "bg_code": "#171513",
    "bg_stage": "#171513",
    "bg_scrim": "rgba(12, 10, 8, 0.78)",
    "border_subtle": "rgba(232, 224, 214, 0.075)",
    "border_default": "rgba(232, 224, 214, 0.13)",
    "border_medium": "rgba(232, 224, 214, 0.13)",
    "border_strong": "rgba(232, 224, 214, 0.22)",
    "border_hover": "rgba(232, 224, 214, 0.22)",
    "border_specular": "rgba(241, 237, 232, 0.18)",
    "border_focus": "rgba(225, 163, 71, 0.55)",
    "accent": "#e1a347",
    "accent_hover": "#ebb35c",
    "accent_fg": "#19140f",
    "accent_soft": "rgba(225, 163, 71, 0.13)",
    "accent_border": "rgba(225, 163, 71, 0.36)",
    "ok": "#45b983",
    "ok_soft": "rgba(69, 185, 131, 0.13)",
    "warn": "#e6a238",
    "warn_soft": "rgba(230, 162, 56, 0.14)",
    "danger": "#de584a",
    "danger_soft": "rgba(222, 88, 74, 0.14)",
    "info": "#68a3df",
    "info_soft": "rgba(104, 163, 223, 0.13)",
    "text_primary": "#f1ede8",
    "text_secondary": "#beb8b0",
    "text_muted": "#928b83",
    "text_dim": "#6d6760",
}

DEFAULT_LIGHT_PALETTE: Dict[str, str] = {
    "bg_canvas": "#f8f6f2",
    "bg_app": "#f8f6f2",
    "bg_rail": "#f0ece4",
    "bg_surface": "#fdfcfa",
    "bg_card": "#fdfcfa",
    "bg_elevated": "#ffffff",
    "bg_card_hover": "#f2eee7",
    "bg_hover": "#f2eee7",
    "bg_input": "#fcfbf8",
    "bg_bubble_user": "#eae4da",
    "bg_code": "#f2eee7",
    "bg_stage": "#f0ece4",
    "bg_scrim": "rgba(36, 30, 25, 0.42)",
    "border_subtle": "rgba(36, 30, 25, 0.08)",
    "border_default": "rgba(36, 30, 25, 0.14)",
    "border_medium": "rgba(36, 30, 25, 0.14)",
    "border_strong": "rgba(36, 30, 25, 0.24)",
    "border_hover": "rgba(36, 30, 25, 0.24)",
    "border_specular": "rgba(255, 255, 255, 0.85)",
    "border_focus": "rgba(177, 100, 26, 0.55)",
    "accent": "#b1641a",
    "accent_hover": "#9a5513",
    "accent_fg": "#fcfaf6",
    "accent_soft": "rgba(177, 100, 26, 0.10)",
    "accent_border": "rgba(177, 100, 26, 0.34)",
    "ok": "#23885b",
    "ok_soft": "rgba(35, 136, 91, 0.11)",
    "warn": "#b97312",
    "warn_soft": "rgba(185, 115, 18, 0.12)",
    "danger": "#be3a2d",
    "danger_soft": "rgba(190, 58, 45, 0.11)",
    "info": "#2e6da9",
    "info_soft": "rgba(46, 109, 169, 0.11)",
    "text_primary": "#241e19",
    "text_secondary": "#5f5750",
    "text_muted": "#8a8179",
    "text_dim": "#aba49c",
}


def load_tokens() -> Dict[str, Any]:
    """Loads design tokens from ui/tokens.json with Obsidian Linen fallback."""
    if os.path.isfile(_TOKENS_PATH):
        try:
            with open(_TOKENS_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "version": "12.0.0",
        "colors": {
            "dark": dict(DEFAULT_DARK_PALETTE),
            "light": dict(DEFAULT_LIGHT_PALETTE),
        },
        "typography": {
            "font_sans": FONT_SANS,
            "font_display": FONT_DISPLAY,
            "font_mono": FONT_MONO,
        },
    }


def get_palette(theme: str = "dark") -> Dict[str, str]:
    """Returns the resolved color palette dictionary for 'dark' or 'light'."""
    mode = "light" if str(theme or "").strip().lower() == "light" else "dark"
    tokens = load_tokens()
    base = dict(DEFAULT_LIGHT_PALETTE if mode == "light" else DEFAULT_DARK_PALETTE)
    loaded = tokens.get("colors", {}).get(mode, {})
    if isinstance(loaded, dict):
        base.update(loaded)
    return base


def get_status_themes(theme: str = "dark") -> Dict[str, Dict[str, str]]:
    """Returns harmonized status banner palettes for IDLE / LISTENING / THINKING / SPEAKING."""
    p = get_palette(theme)
    return {
        "IDLE": {
            "text": "Ready (Alt+Space)",
            "color": p["text_secondary"],
            "bg": p["bg_surface"],
            "border": p["border_subtle"],
        },
        "LISTENING": {
            "text": "Listening...",
            "color": p["accent"],
            "bg": p["accent_soft"],
            "border": p["accent_border"],
        },
        "THINKING": {
            "text": "Thinking...",
            "color": p["warn"],
            "bg": p["warn_soft"],
            "border": p["accent_border"],
        },
        "SPEAKING": {
            "text": "Speaking...",
            "color": p["ok"],
            "bg": p["ok_soft"],
            "border": p["ok"],
        },
    }


# Default dark status banner map (backward compatible symbol)
STATUS_THEMES = get_status_themes("dark")


def get_shared_qss(theme: str = "dark") -> str:
    """Returns the unified editorial stylesheet for PyQt6 windows and sub-views."""
    p = get_palette(theme)
    return f"""
    /* Project Libra — Unified Editorial QSS ({theme}) */
    QWidget {{
        background-color: {p['bg_canvas']};
        color: {p['text_primary']};
        font-family: {FONT_SANS};
        font-size: 13px;
        selection-background-color: {p['accent']};
        selection-color: {p['accent_fg']};
    }}

    QMainWindow, QDialog {{
        background-color: {p['bg_canvas']};
    }}

    /* Left Navigation Rail */
    QFrame#NavRail {{
        background-color: {p['bg_rail']};
        border-right: 1px solid {p['border_subtle']};
    }}

    QFrame#NavRail QLabel {{
        background: transparent;
    }}

    QPushButton[navItem="true"] {{
        background-color: transparent;
        color: {p['text_secondary']};
        border: 1px solid transparent;
        border-left: 3px solid transparent;
        border-radius: 8px;
        padding: 9px 12px;
        text-align: left;
        font-weight: 500;
        font-size: 13px;
        min-height: 36px;
    }}

    QPushButton[navItem="true"]:hover {{
        background-color: {p['bg_surface']};
        color: {p['text_primary']};
    }}

    QPushButton[navItem="true"][active="true"] {{
        background-color: {p['bg_surface']};
        color: {p['text_primary']};
        border: 1px solid {p['border_default']};
        border-left: 3px solid {p['accent']};
        font-weight: 600;
    }}

    /* Elevated Surface Cards (single crisp layer, specular top edge) */
    QFrame[card="true"] {{
        background-color: {p['bg_surface']};
        border: 1px solid {p['border_subtle']};
        border-top: 1px solid {p['border_specular']};
        border-radius: 12px;
    }}

    QFrame[card="true"] QLabel {{
        background: transparent;
    }}

    QFrame[stage="true"] {{
        background-color: {p['bg_stage']};
        border: 1px solid {p['border_default']};
        border-radius: 12px;
    }}

    QFrame[divider="true"] {{
        background-color: {p['border_subtle']};
        max-height: 1px;
        min-height: 1px;
        border: none;
    }}

    /* Typography Roles */
    QLabel[role="display"] {{
        font-family: {FONT_DISPLAY};
        font-size: 22px;
        font-weight: 600;
        color: {p['text_primary']};
        background: transparent;
    }}

    QLabel[role="eyebrow"] {{
        font-size: 11px;
        font-weight: 600;
        letter-spacing: 0.9px;
        color: {p['accent']};
        background: transparent;
    }}

    QLabel[role="muted"] {{
        color: {p['text_muted']};
        font-size: 12px;
        background: transparent;
    }}

    QLabel[role="secondary"] {{
        color: {p['text_secondary']};
        font-size: 13px;
        background: transparent;
    }}

    QLabel[role="mono"] {{
        font-family: {FONT_MONO};
        font-size: 12px;
        color: {p['text_secondary']};
        background: transparent;
    }}

    /* Inputs */
    QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QComboBox {{
        background-color: {p['bg_input']};
        color: {p['text_primary']};
        border: 1px solid {p['border_default']};
        border-radius: 8px;
        padding: 8px 12px;
        font-size: 13px;
    }}

    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QComboBox:focus {{
        border: 1px solid {p['accent']};
        background-color: {p['bg_surface']};
    }}

    QComboBox::drop-down {{
        border: none;
        width: 24px;
    }}

    QComboBox QAbstractItemView {{
        background-color: {p['bg_elevated']};
        color: {p['text_primary']};
        border: 1px solid {p['border_default']};
        selection-background-color: {p['accent_soft']};
        selection-color: {p['text_primary']};
    }}

    QCheckBox {{
        spacing: 8px;
        color: {p['text_primary']};
        background: transparent;
    }}

    QCheckBox::indicator {{
        width: 17px;
        height: 17px;
        border-radius: 4px;
        border: 1px solid {p['border_strong']};
        background-color: {p['bg_input']};
    }}

    QCheckBox::indicator:checked {{
        background-color: {p['accent']};
        border-color: {p['accent']};
    }}

    /* Buttons */
    QPushButton {{
        background-color: {p['bg_surface']};
        color: {p['text_primary']};
        border: 1px solid {p['border_default']};
        border-radius: 8px;
        padding: 7px 14px;
        font-weight: 500;
        font-size: 13px;
        min-height: 34px;
    }}

    QPushButton:hover {{
        background-color: {p['bg_hover']};
        border-color: {p['border_strong']};
    }}

    QPushButton:pressed {{
        background-color: {p['bg_input']};
    }}

    QPushButton:disabled {{
        color: {p['text_dim']};
        background-color: {p['bg_rail']};
        border-color: {p['border_subtle']};
    }}

    QPushButton#primary, QPushButton[accent="true"] {{
        background-color: {p['accent']};
        color: {p['accent_fg']};
        font-weight: 600;
        border: 1px solid {p['accent']};
        border-radius: 8px;
    }}

    QPushButton#primary:hover, QPushButton[accent="true"]:hover {{
        background-color: {p['accent_hover']};
        border-color: {p['accent_hover']};
    }}

    QPushButton[danger="true"] {{
        background-color: {p['danger_soft']};
        color: {p['danger']};
        border: 1px solid {p['danger']};
    }}

    QPushButton[danger="true"]:hover {{
        background-color: {p['danger']};
        color: #ffffff;
    }}

    QPushButton[flat="true"], QPushButton#tertiary {{
        background: transparent;
        color: {p['text_muted']};
        border: none;
        padding: 4px 8px;
        min-height: 26px;
    }}

    QPushButton[flat="true"]:hover, QPushButton#tertiary:hover {{
        color: {p['text_primary']};
        background-color: {p['bg_surface']};
    }}

    /* Scroll Areas & Scrollbars */
    QScrollArea {{
        background: transparent;
        border: none;
    }}

    QScrollBar:vertical {{
        background: transparent;
        width: 8px;
        margin: 2px;
        border-radius: 4px;
    }}

    QScrollBar::handle:vertical {{
        background: {p['border_strong']};
        min-height: 28px;
        border-radius: 4px;
    }}

    QScrollBar::handle:vertical:hover {{
        background: {p['accent']};
    }}

    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
    }}

    QScrollBar:horizontal {{
        background: transparent;
        height: 8px;
        margin: 2px;
        border-radius: 4px;
    }}

    QScrollBar::handle:horizontal {{
        background: {p['border_strong']};
        min-width: 28px;
        border-radius: 4px;
    }}

    QScrollBar::handle:horizontal:hover {{
        background: {p['accent']};
    }}

    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
        width: 0px;
    }}

    /* Tooltips */
    QToolTip {{
        background-color: {p['bg_elevated']};
        color: {p['text_primary']};
        border: 1px solid {p['border_strong']};
        border-radius: 6px;
        padding: 6px 10px;
        font-size: 12px;
    }}
    """
