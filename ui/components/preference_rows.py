"""Settings rows shared by Appearance, Game Library and In-Game Overlay."""

from __future__ import annotations

GROUP_SPACING = 16
ROW_PADDING_H = 16
ROW_PADDING_V = 12
TITLE_SUBTITLE_GAP = 4
ROW_CONTROL_GAP = 16


def preference_group(*, QtWidgets, heading: str = "", detail=None, action=None):
    """Build a card with an optional heading and a layout for its setting rows."""
    card = QtWidgets.QFrame()
    card.setObjectName("prefGroupCard")
    column = QtWidgets.QVBoxLayout(card)
    column.setContentsMargins(0, 0, 0, 0)
    column.setSpacing(0)
    if heading:
        head = QtWidgets.QWidget()
        head.setObjectName("cardHead")
        header = QtWidgets.QHBoxLayout(head)
        header.setContentsMargins(16, 14, 16, 10)
        header.setSpacing(8)
        label = QtWidgets.QLabel(heading)
        label.setObjectName("cardHeading")
        header.addWidget(label)
        if detail is not None:
            header.addWidget(detail)
        header.addStretch(1)
        if action is not None:
            header.addWidget(action)
        column.addWidget(head)
    rows = QtWidgets.QVBoxLayout()
    rows.setSpacing(0)
    column.addLayout(rows)
    return card, rows


def _row(QtWidgets, rows_layout, title, subtitle, *, stacked=False):
    row = QtWidgets.QFrame()
    row.setObjectName("prefRow")
    if rows_layout.count():
        row.setProperty("hasSeparator", True)
    if stacked:
        layout = text = QtWidgets.QVBoxLayout(row)
        layout.setSpacing(8)
    else:
        layout = QtWidgets.QHBoxLayout(row)
        layout.setSpacing(ROW_CONTROL_GAP)
        text = QtWidgets.QVBoxLayout()
        text.setSpacing(TITLE_SUBTITLE_GAP)
        layout.addLayout(text, 1)
    layout.setContentsMargins(
        ROW_PADDING_H, ROW_PADDING_V, ROW_PADDING_H, ROW_PADDING_V
    )
    title_label = QtWidgets.QLabel(title)
    title_label.setObjectName("prefRowTitle")
    text.addWidget(title_label)
    row.setProperty("titleLabel", title_label)
    if subtitle:
        label = QtWidgets.QLabel(subtitle)
        label.setObjectName("prefRowSubtitle")
        label.setWordWrap(True)
        text.addWidget(label)
        row.setProperty("subtitleLabel", label)
    rows_layout.addWidget(row)
    return row, layout


def preference_row(
    *, QtWidgets, QtCore, rows_layout, title: str, subtitle: str = "", control=None
):
    """Place a control beside its title and optional description."""
    row, layout = _row(QtWidgets, rows_layout, title, subtitle)
    if control is not None:
        layout.addWidget(control, 0, QtCore.Qt.AlignVCenter)
    return row


def full_width_row(*, QtWidgets, rows_layout, title: str, subtitle: str = ""):
    """Return a row and layout for a full-width control below its description."""
    return _row(QtWidgets, rows_layout, title, subtitle, stacked=True)
