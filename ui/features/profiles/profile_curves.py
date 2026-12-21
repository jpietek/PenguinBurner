"""Read-only views of the curves saved in the selected profile."""

from __future__ import annotations

from dataclasses import dataclass

import pyqtgraph as pg
from PySide6 import QtCore as C
from PySide6 import QtWidgets as W

from ui.design.style import COL, GAP, ChartLegend, apply_chart_theme

Points = tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class SavedCurves:
    stock: Points = ()
    saved: Points = ()
    fan: Points = ()
    target: tuple[float, float] | None = None

    def available(self) -> bool:
        return bool(self.saved or self.fan)


def _plot(x_label: str, y_label: str) -> pg.PlotWidget:
    plot = pg.PlotWidget()
    plot.setMinimumHeight(140)
    plot.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Ignored)
    plot.setAccessibleName(f"{y_label} by {x_label}")
    plot.setMouseEnabled(x=False, y=False)
    plot.setMenuEnabled(False)
    plot.hideButtons()
    plot.setLabel("bottom", x_label)
    plot.setLabel("left", y_label)
    for side in ("bottom", "left"):
        plot.getAxis(side).enableAutoSIPrefix(False)
    apply_chart_theme(plot, pg)
    return plot


class ProfileCurves(W.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.data = SavedCurves()
        layout = W.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP["md"])
        self.vf = W.QWidget()
        self.fan = W.QWidget()
        layout.addWidget(self.vf, 3)
        layout.addWidget(self.fan, 2)
        vf = W.QVBoxLayout(self.vf)
        fan = W.QVBoxLayout(self.fan)
        for column in (vf, fan):
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(GAP["xs"])
        header = W.QHBoxLayout()
        header.addWidget(W.QLabel("Voltage / frequency curve"))
        self.legend = ChartLegend()
        self.legend.set_items(
            [("Stock", COL["baseCurve"], "dashed"), ("Saved", COL["accent"], "solid")]
        )
        header.addStretch()
        header.addWidget(self.legend)
        vf.addLayout(header)
        fan_title = W.QLabel("Fan curve")
        fan_title.setMinimumHeight(self.legend.sizeHint().height())
        fan.addWidget(fan_title)
        self.vf_plot = _plot("Voltage (mV)", "Frequency (MHz)")
        self.fan_plot = _plot("Temperature (°C)", "Fan speed (%)")
        vf.addWidget(self.vf_plot, 1)
        fan.addWidget(self.fan_plot, 1)
        scale = self.devicePixelRatioF()
        pen = pg.mkPen(COL["accent"], width=1.6 * scale)
        self.stock = self.vf_plot.plot(
            pen=pg.mkPen(
                COL["baseCurve"], width=1.1 * scale, style=C.Qt.PenStyle.DashLine
            )
        )
        self.saved = self.vf_plot.plot(pen=pen)
        self.target = self.vf_plot.plot(
            pen=None,
            symbol="o",
            symbolPen=pen,
            symbolBrush=COL["plotSurface"],
            symbolSize=9,
        )
        self.fan_points = self.fan_plot.plot(
            pen=pen,
            symbol="o",
            symbolPen=pen,
            symbolBrush=COL["plotSurface"],
            symbolSize=6,
        )

    def set_curves(self, data: SavedCurves) -> None:
        if data == self.data:
            return
        self.data = data
        self.vf.setVisible(bool(data.saved))
        self.fan.setVisible(bool(data.fan))
        self.legend.setVisible(bool(data.stock))
        for trace, points in (
            (self.stock, data.stock),
            (self.saved, data.saved),
            (self.target, (data.target,) if data.target else ()),
            (self.fan_points, data.fan),
        ):
            trace.setData([p[0] for p in points], [p[1] for p in points])
        if data.saved:
            self.vf_plot.autoRange(padding=0.045)
        if data.fan:
            temps = [point[0] for point in data.fan]
            self.fan_plot.getViewBox().setRange(
                xRange=(min(temps), max(temps)), yRange=(0, 100), padding=0.04
            )
