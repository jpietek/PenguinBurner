"""Shared stylesheet for the Game Library and In-Game Overlay pages."""

from __future__ import annotations

from types import SimpleNamespace

from ui.design.style import COL, GAP, RAD, TYPE, control_icons, mix


def library_stylesheet() -> str:
    """Game Library and In-Game Overlay base rules in the current theme."""
    c, t, sp, r = (SimpleNamespace(**roles) for roles in (COL, TYPE, GAP, RAD))
    icons = control_icons()
    return f"""
QLabel, QLineEdit, QComboBox, QDoubleSpinBox, QSpinBox, QPushButton, QToolButton, QMenu {{
    font-family: "{t.family}"; font-size: {t.body}px; color: {c.ink};
}}
/* The selected game is the detail's heading, under the page title. */
QLabel#gameTitle {{ font-size: {t.section}px; font-weight: 700; color: {c.ink}; }}
QLabel#libraryPaneTitle, QLabel#cardHeading, QLabel#libraryLoadingTitle {{
    font-size: {t.section}px; font-weight: 600; color: {c.ink};
}}
QLabel#prefRowTitle {{ font-size: {t.body}px; color: {c.ink}; }}
QLabel#prefRowTitle:disabled, QLabel#prefRowSubtitle:disabled {{ color: {c.quiet}; }}
QLabel#prefRowSubtitle, QLabel#gameMetadata, QLabel#overlayMuted, QLabel#overlaySampleValue,
QLabel#libraryStatus, QLabel#gameTargetFollow, QLabel#overlayMetricCount,
QLabel#overlayPreviewCaption, QLabel#libraryPlaceholder, QLabel#gameCompatibility,
QLabel#libraryLoadingSources, QLabel#libraryFilterLabel {{ font-size: {t.caption}px; color: {c.secondary}; }}
QWidget#overlayConfigPanel, QWidget#overlayPage, QWidget#overlayGrid, QFrame#gameDetailsPane {{ background: {c.window}; }}
QWidget#cardHead {{ background: transparent; }}
QFrame#libraryPane, QFrame#prefGroupCard, QFrame#overlayPreviewCard {{
    background: {c.panel}; border: 1px solid {c.border}; border-radius: {r.panel}px;
}}
QFrame#prefRow[hasSeparator="true"] {{ border-top: 1px solid {c.divider}; }}
QComboBox, QLineEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox, QPushButton, QToolButton {{
    background: {c.control}; border: 1px solid {c.border}; border-radius: {r.control}px; padding: 6px {sp.md}px;
}}
QPushButton:hover, QToolButton:hover, QComboBox:hover {{ background: {c.controlHover}; border-color: {c.quiet}; }}
QPushButton:pressed, QToolButton:pressed {{ background: {c.raised}; }}
/* One filled primary per view: Play. History and Live preview are secondary. */
QPushButton#gamePlayButton {{
    background: {c.primary}; border-color: {c.primaryBorder}; color: {c.onPrimary}; font-weight: 600;
}}
QPushButton#gamePlayButton:hover {{ background: {c.primaryHover}; border-color: {c.primaryBorder}; }}
QPushButton#gamePlayButton:pressed {{ background: {c.primaryPressed}; }}
QPushButton#gamePlayButton[playState="running"], QPushButton#gamePlayButton[playState="stopping"] {{
    background: {c.control}; border-color: {c.loss}; color: {c.loss};
}}
QPushButton#gamePlayButton:disabled {{ background: {c.control}; border-color: {c.divider}; color: {c.quiet}; }}
QPushButton#gamePerfProfileButton {{ font-weight: 600; }}
QPushButton#libraryWriteAction {{ border-color: {c.accent}; }}
QLabel#gameLaunchWarning {{ font-size: {t.caption}px; color: {c.loss}; }}
QPushButton#overlayEditMetrics {{
    background: {c.control}; color: {c.ink}; border: 1px solid {c.border}; font-size: {t.caption}px; padding: 4px {sp.sm}px;
}}
QPushButton:disabled, QToolButton:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QLineEdit:disabled {{
    background: {c.control}; color: {c.quiet}; border-color: {c.divider};
}}
QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus, QToolButton:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border: 2px solid {c.focus};
}}
QPushButton:focus {{ border: 2px solid {c.focus}; padding: 5px {sp.md - 1}px; }}
QListWidget#gameList {{
    font-family: "{t.family}"; font-size: {t.body}px;
    background: {c.panel}; alternate-background-color: {mix(c.panel, c.ink, 0.02)};
    border: none; outline: 0;
}}
QListWidget#gameList::item {{ padding: 5px 26px 5px 3px; border-radius: {r.control}px; }}
QListWidget#gameList::item:hover {{ background: {c.controlHover}; }}
QListWidget#gameList::item:selected, QComboBox QAbstractItemView::item:selected, QMenu::item:selected {{
    background: {c.selection}; color: {c.ink};
}}
QDialog {{ background: {c.window}; color: {c.ink}; }}
QFrame#libraryFilters {{ background: {c.raised}; border-radius: {r.panel}px; }}
QComboBox#librarySort:!hover:!focus, QToolButton#libraryAllGamesButton:!hover:!focus,
QPushButton#libraryFiltersButton[expanded="false"]:!hover:!focus {{ border-color: transparent; }}
QPushButton#libraryFiltersButton[expanded="true"] {{ border-color: {c.accent}; }}
QComboBox#librarySort, QPushButton#libraryFiltersButton, QToolButton#libraryAllGamesButton,
QFrame#libraryFilters QComboBox, QFrame#libraryFilters QPushButton {{
    font-size: {t.caption}px; padding-top: 4px; padding-bottom: 4px;
}}
QComboBox#librarySort, QFrame#libraryFilters QComboBox {{ padding-left: {sp.sm}px; }}
QFrame#libraryFilters QPushButton, QPushButton#libraryFiltersButton {{ padding-left: {sp.sm}px; padding-right: {sp.sm}px; }}
QPushButton#libraryFiltersButton:focus {{ padding-left: {sp.sm - 1}px; padding-right: {sp.sm - 1}px; padding-top: 3px; padding-bottom: 3px; }}
QToolButton#libraryAllGamesButton {{ padding-left: {sp.sm}px; padding-right: 26px; }}
QToolButton#libraryAllGamesButton::menu-indicator {{
    image: url({icons["chevron-down"]}); width: 10px; height: 5px;
    subcontrol-origin: padding; subcontrol-position: center right; right: 10px;
}}
QToolButton#libraryAllGamesButton::menu-indicator:disabled {{ image: url({icons["chevron-down-quiet"]}); }}
QSpinBox {{ padding-right: 24px; }}
"""
