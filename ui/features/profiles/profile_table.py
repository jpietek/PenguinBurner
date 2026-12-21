"""Saved profiles with native sortable headers and extended row selection."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from ui.components.profile_style import ROW_HEIGHT, tier_color
from ui.design.style import qcolor
from ui.features.profiles.profile_model import (
    COLUMNS,
    DATE,
    EFFECTIVE,
    FPS,
    FPSW,
    GPU,
    MEM,
    MV,
    POWER,
    PROFILE,
    RIGHT_ALIGNED,
    SOURCE,
    TARGET,
    TIER,
    Cell,
)

DISPLAY_ORDER = (
    PROFILE,
    TIER,
    DATE,
    GPU,
    MV,
    TARGET,
    EFFECTIVE,
    MEM,
    FPS,
    FPSW,
    POWER,
    SOURCE,
)
HEADINGS = {
    DATE: "Saved",
    MV: "Voltage\nmV",
    TARGET: "Target\nMHz",
    EFFECTIVE: "Effective\nMHz",
    MEM: "Memory\noffset",
    POWER: "Power\nW · vs. limit",
}


@dataclass(frozen=True)
class TableRow:
    profile_id: str
    cells: list[Cell]
    labels: tuple[str, ...] = ()


class ProfileTable(W.QTableWidget):
    """Rows of saved profiles with Ctrl/Shift multi-select."""

    sort_requested = C.Signal(int)
    selection_changed = C.Signal(list)
    delete_requested = C.Signal()
    menu_requested = C.Signal(list, C.QPoint)

    def __init__(self, parent=None):
        super().__init__(0, len(COLUMNS), parent)
        self.setObjectName("profileTable")
        self.setAccessibleName("Saved profiles")
        self._rows: list[TableRow] = []
        header = self.header = self.horizontalHeader()
        header.setSectionsClickable(True)
        header.setHighlightSections(False)
        header.setSortIndicatorShown(True)
        header.sectionClicked.connect(self.sort_requested)
        # Qt places the sort arrow on the right, including on numeric columns.
        header.setDefaultAlignment(
            C.Qt.AlignmentFlag.AlignLeft | C.Qt.AlignmentFlag.AlignVCenter
        )
        self.setHorizontalHeaderLabels(
            [HEADINGS.get(i, title) for i, title in enumerate(COLUMNS)]
        )
        for visual, logical in enumerate(DISPLAY_ORDER):
            header.moveSection(header.visualIndex(logical), visual)
        self.setColumnHidden(SOURCE, True)
        header.setContextMenuPolicy(C.Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._columns_menu)
        self.setMinimumHeight(136)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(ROW_HEIGHT)
        self.verticalHeader().setMinimumSectionSize(ROW_HEIGHT)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setSelectionBehavior(W.QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(W.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(W.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setHorizontalScrollMode(W.QAbstractItemView.ScrollMode.ScrollPerPixel)
        header.setMinimumSectionSize(48)
        header.setSectionResizeMode(PROFILE, W.QHeaderView.ResizeMode.Stretch)
        self.itemSelectionChanged.connect(
            lambda: self.selection_changed.emit(self.selected_ids())
        )

    def set_sort(self, column: int, descending: bool) -> None:
        self.header.setSortIndicator(
            column,
            C.Qt.SortOrder.DescendingOrder
            if descending
            else C.Qt.SortOrder.AscendingOrder,
        )

    def _columns_menu(self, pos: C.QPoint) -> None:
        menu = W.QMenu(self)
        for column in DISPLAY_ORDER:
            if column in (PROFILE, GPU):
                continue
            action = menu.addAction(COLUMNS[column])
            action.setCheckable(True)
            action.setChecked(not self.isColumnHidden(column))
            action.toggled.connect(
                lambda checked, i=column: self.setColumnHidden(i, not checked)
            )
        menu.exec(self.header.mapToGlobal(pos))
        menu.deleteLater()

    # ---------------- rows ----------------

    def set_rows(self, rows: Sequence[TableRow], selected_ids: Sequence[str]) -> None:
        with C.QSignalBlocker(self):
            if rows != self._rows:
                first = not self._rows
                self._rows = list(rows)
                self.setRowCount(len(rows))
                for r, row in enumerate(rows):
                    for column, cell in enumerate(row.cells):
                        self.setItem(r, column, self._item(row, column, cell))
                if first and rows:
                    self._size_columns()
            self.select_ids(selected_ids)

    def _size_columns(self) -> None:
        # Keep numeric columns compact and user-resizable. Qt gives the name
        # the remaining space, even when the source or GPU column is hidden.
        metrics = self.header.fontMetrics()
        for i in range(len(COLUMNS)):
            if i == PROFILE:
                continue
            lines = HEADINGS.get(i, COLUMNS[i]).splitlines()
            width = max(metrics.horizontalAdvance(line) for line in lines)
            self.setColumnWidth(i, max(width + 24, self.sizeHintForColumn(i)))

    def _item(self, row: TableRow, column: int, cell: Cell) -> W.QTableWidgetItem:
        text = cell.text or "–"
        item = W.QTableWidgetItem(text)
        if cell.tooltip:
            item.setToolTip(cell.tooltip)
        if column == PROFILE:
            labels = row.labels
            description = " · ".join([text, *labels])
            item.setToolTip(description)
            item.setData(C.Qt.ItemDataRole.AccessibleTextRole, description)
            if "Running" in labels:
                # The marker follows the cell's selected and unselected text colour.
                text = f"▶  {text}"
                labels = tuple(s for s in labels if s not in ("Running", "At startup"))
            item.setText(" · ".join([text, *labels]))
        elif column == POWER and cell.delta:
            item.setText(f"{text}   {cell.delta}")
            if cell.delta_good:
                item.setForeground(qcolor("gain"))
        elif column == TIER and cell.text:
            item.setForeground(qcolor(tier_color(text)))
        if column in RIGHT_ALIGNED:
            item.setTextAlignment(
                C.Qt.AlignmentFlag.AlignRight | C.Qt.AlignmentFlag.AlignVCenter
            )
        return item

    def row_ids(self) -> list[str]:
        return [row.profile_id for row in self._rows]

    def row_id(self, row: int) -> str:
        return self._rows[row].profile_id if 0 <= row < len(self._rows) else ""

    def row_of(self, profile_id: str) -> int:
        return next(
            (i for i, row in enumerate(self._rows) if row.profile_id == profile_id), -1
        )

    def selected_ids(self) -> list[str]:
        model = self.selectionModel()
        rows = sorted({index.row() for index in model.selectedRows()}) if model else []
        return [self.row_id(r) for r in rows]

    def select_ids(self, ids: Sequence[str]) -> None:
        model = self.selectionModel()
        if model is None:
            return
        wanted = set(ids)
        selection = C.QItemSelection()
        for r, row in enumerate(self._rows):
            if row.profile_id in wanted:
                selection.select(
                    self.model().index(r, 0), self.model().index(r, len(COLUMNS) - 1)
                )
        flags = C.QItemSelectionModel.SelectionFlag
        model.select(selection, flags.ClearAndSelect)
        row = self.row_of(ids[-1]) if ids else -1
        if row >= 0:
            model.setCurrentIndex(self.model().index(row, PROFILE), flags.NoUpdate)

    def mousePressEvent(self, event):
        index = self.indexAt(event.position().toPoint())
        if (
            event.button() == C.Qt.MouseButton.RightButton
            and index.isValid()
            and self.selectionModel().isRowSelected(index.row(), C.QModelIndex())
        ):
            # Right-clicking inside a selection keeps the whole selection.
            return
        super().mousePressEvent(event)

    def contextMenuEvent(self, event):
        keyboard = event.reason() == G.QContextMenuEvent.Reason.Keyboard
        row = self.currentRow() if keyboard else self.rowAt(event.pos().y())
        if row < 0:
            return
        if not self.selectionModel().isRowSelected(row, C.QModelIndex()):
            self.selectRow(row)
        pos = event.globalPos()
        if keyboard:
            rect = self.visualRect(self.model().index(row, PROFILE))
            pos = self.viewport().mapToGlobal(rect.center())
        self.menu_requested.emit(self.selected_ids(), pos)

    def keyPressEvent(self, event):
        if event.key() == C.Qt.Key.Key_Delete:
            event.accept()
            self.delete_requested.emit()
            return
        super().keyPressEvent(event)
