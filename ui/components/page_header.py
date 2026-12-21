"""One page header for every tab: a description line and an actions slot.

Every page lays out its content inside ``PAGE_MARGINS`` (24 px sides, 16 px
top and bottom), so titles start at the same x and y on each tab. Headers
scroll with their page's content.
"""

from __future__ import annotations

from PySide6 import QtCore as C
from PySide6 import QtWidgets as W

from ui.design.style import COL, GAP, TYPE

# left, top, right, bottom: GAP xl horizontally, GAP lg vertically.
PAGE_MARGINS = (GAP["xl"], GAP["lg"], GAP["xl"], GAP["lg"])


class PageHeader(W.QWidget):
    """A description aligned with optional page actions on a common baseline."""

    def __init__(self, title: str, subtitle: str, parent=None):
        super().__init__(parent)
        self.setObjectName("pageHeader")
        self.setAccessibleName(title)
        # Give header buttons the same insets even before the page theme is
        # applied. Qt uses that first measurement to lay out scroll contents.
        padding = 6
        self.setStyleSheet(f"QPushButton {{ padding: {padding}px {GAP['md']}px; }}")
        line_height = self.fontMetrics().size(C.Qt.TextFlag.TextSingleLine, subtitle).height()
        self.setMinimumHeight(max(34, line_height + 2 * (padding + 1)))
        self.setSizePolicy(W.QSizePolicy.Policy.Expanding, W.QSizePolicy.Policy.Fixed)
        row = W.QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(GAP["md"])
        self.subtitle = W.QLabel(subtitle)
        self.subtitle.setTextFormat(C.Qt.TextFormat.PlainText)
        self.subtitle.setWordWrap(True)
        self.subtitle.setAlignment(C.Qt.AlignmentFlag.AlignLeft | C.Qt.AlignmentFlag.AlignVCenter)
        self.subtitle.setStyleSheet(f"font-size: {TYPE['body']}px; color: {COL['secondary']};")
        row.addWidget(self.subtitle, 1)
        self.action_row = W.QHBoxLayout()
        self.action_row.setSpacing(GAP["sm"])
        row.addLayout(self.action_row)

    def add_action(self, widget: W.QWidget) -> None:
        self.action_row.addWidget(widget, 0, C.Qt.AlignmentFlag.AlignVCenter)
