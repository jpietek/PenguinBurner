"""Profiles styling and the Game Library tier marker."""

from __future__ import annotations

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from ui.design.style import COL, RAD, TIER_COLORS, TYPE, WEIGHT, focus_visible, qcolor

ROW_HEIGHT = 32
PILL_HEIGHT = 20
# Pill tones -> (text/dot token, outline token).
TONES = {
    "accent": ("accent", "primaryBorder"),
    "warning": ("warning", "warning"),
    "quiet": ("secondary", "border"),
    "loss": ("loss", "loss"),
}


def tier_color(tier: str) -> str:
    return TIER_COLORS.get(str(tier).strip().title(), COL["accent"])


def profiles_stylesheet() -> str:
    c, t, w, r = COL, TYPE, WEIGHT, RAD
    return f"""
        QWidget#profilesPage, QScrollArea#profilesScroll, QWidget#profilesBody {{background:{c["window"]}}}
        QScrollArea#profilesScroll {{border:none}}
        QFrame#profilesCard {{background:{c["panel"]};border:1px solid {c["border"]};border-radius:{r["panel"]}px}}
        QToolBar#profileActions {{background:transparent; border:none; spacing:4px; padding:0}}
        QToolBar#profileActions QToolButton {{padding:3px; border:1px solid transparent; background:transparent}}
        QToolBar#profileActions QToolButton#qt_toolbar_ext_button {{padding:0}}
        QToolBar#profileActions QToolButton:hover {{background:{c["controlHover"]}; border-color:{c["border"]}}}
        QToolBar#profileActions QToolButton:focus {{border-color:{c["focus"]}}}
        QFrame#profileDetails {{border:none;border-bottom:1px solid {c["border"]}}}
        QTableWidget#profileTable QHeaderView::section {{padding:4px 5px; border-right:1px solid {c["divider"]}}}
        QLabel#profilesTitle {{font-size:{t["section"]}px;font-weight:{w["semibold"]}}}
        QLabel#profilesCaption, QLabel#profilesHint, QLabel#profilesNotice {{font-size:{t["caption"]}px;color:{c["secondary"]}}}
        QLabel#profilesHint {{color:{c["quiet"]}}}
        QLabel#profilesRowTitle {{font-weight:{w["semibold"]}}}
        QLabel#profilesNotice[tone="warning"] {{color:{c["warning"]}}}
        QLabel#profilesNotice[tone="loss"] {{color:{c["loss"]}}}
        QLabel#profilesNotice[tone="accent"] {{color:{c["gain"]}}}
        /* Primary colours, hover, pressed and disabled come from
           design.shell_stylesheet; this page only widens the padding. */
        QPushButton#profilesPrimary {{padding:6px 16px}}
        QPushButton#profilesPrimary:focus {{border:2px solid {c["focus"]};padding:5px 15px}}
        QPushButton#profilesPrimary[role="secondary"] {{background:{c["control"]};border-color:{c["border"]};color:{c["ink"]};font-weight:{w["semibold"]}}}
        QPushButton#profilesPrimary[role="secondary"]:hover {{background:{c["controlHover"]};border-color:{c["quiet"]}}}
        QTableWidget#profileTable {{background:{c["panel"]};border:none;border-top:1px solid {c["divider"]};outline:none;font-size:{t["table"]}px}}
        QTableWidget#profileTable:focus {{border:1px solid {c["focus"]}}}
        QTableWidget#profileTable::item {{padding:0 5px;border-bottom:1px solid {c["divider"]}}}
    """


def apply_style(widget: W.QWidget) -> None:
    widget.setStyleSheet(focus_visible(profiles_stylesheet()))


def repolish(widget: W.QWidget) -> None:
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def _pill_font() -> G.QFont:
    font = G.QFont(TYPE["family"])
    font.setPixelSize(TYPE["caption"])
    font.setWeight(G.QFont.Weight(WEIGHT["semibold"]))
    return font


def pill_width(text: str) -> int:
    metrics = G.QFontMetrics(_pill_font())
    return metrics.horizontalAdvance(text) + 26


def paint_pill(
    painter: G.QPainter,
    rect: C.QRectF,
    text: str,
    tone: str,
    *,
    dot_color: str = "",
) -> None:
    """A rounded outline pill: tone dot + label (radius = half its height).

    ``dot_color`` (a token or hex) overrides the dot, e.g. a tier colour."""
    ink, outline = TONES.get(tone, TONES["quiet"])
    painter.save()
    painter.setRenderHint(G.QPainter.RenderHint.Antialiasing)
    painter.setPen(G.QPen(qcolor(outline, 0.9), 1))
    painter.setBrush(qcolor(ink, 0.08))
    radius = rect.height() / 2
    painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
    painter.setPen(C.Qt.PenStyle.NoPen)
    painter.setBrush(qcolor(dot_color or ink))
    painter.drawEllipse(C.QPointF(rect.left() + 9, rect.center().y()), 3, 3)
    painter.setPen(qcolor(ink))
    painter.setFont(_pill_font())
    painter.drawText(
        rect.adjusted(16, 0, -6, 0),
        int(C.Qt.AlignmentFlag.AlignVCenter | C.Qt.AlignmentFlag.AlignLeft),
        text,
    )
    painter.restore()


class Pill(W.QWidget):
    """Tier marker used in the Game Library performance profile."""

    def __init__(self, text: str = "", tone: str = "accent", parent=None):
        super().__init__(parent)
        self._text, self._tone, self._dot_color = text, tone, ""
        self.setSizePolicy(W.QSizePolicy.Policy.Fixed, W.QSizePolicy.Policy.Fixed)
        self._resize()

    def set_status(self, text: str, tone: str, *, dot_color: str = "") -> None:
        self._text, self._tone, self._dot_color = text, tone, dot_color
        self.setAccessibleName(text)
        self._resize()
        self.update()

    def text(self) -> str:
        return self._text

    def tone(self) -> str:
        return self._tone

    def _resize(self) -> None:
        self.setFixedSize(pill_width(self._text), PILL_HEIGHT + 2)

    def paintEvent(self, _event):
        painter = G.QPainter(self)
        paint_pill(
            painter,
            C.QRectF(0, 1, self.width(), PILL_HEIGHT),
            self._text,
            self._tone,
            dot_color=self._dot_color,
        )
        painter.end()


def profile_icon(name: str, fallback: G.QIcon, color: str = "ink") -> G.QIcon:
    """Keep desktop glyphs legible when the app and OS use opposite themes."""
    pixmap = G.QIcon.fromTheme(name).pixmap(C.QSize(16, 16), 3.0)
    if pixmap.isNull():
        return fallback
    painter = G.QPainter(pixmap)
    painter.setCompositionMode(G.QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(pixmap.rect(), qcolor(color))
    painter.end()
    return G.QIcon(pixmap)


def text_label(text: str, role: str, *, wrap: bool = False) -> W.QLabel:
    label = W.QLabel(text)
    label.setObjectName(role)
    label.setWordWrap(wrap)
    return label
