"""The Auto UV V/F plot with round tick steps and tier-coloured selections."""

from __future__ import annotations

import math

from PySide6 import QtCore as C

from ui.components.curve_plot import CurvePlot
from ui.design.style import COL, DIM_ALPHA, apply_chart_theme, qcolor, style_value_badge


def nice_step(span, count):
    """A 1/2/5 x 10^n step so ticks are round numbers."""
    raw = abs(span) / max(1, count)
    power = 10 ** math.floor(math.log10(raw or 1))
    unit = raw / power
    return (1 if unit <= 1 else 2 if unit <= 2 else 5 if unit <= 5 else 10) * power


class ScanPlot(CurvePlot):
    """Keep live and confirmed tiers above the selected run and its halo."""

    selection_color: str | None = None
    _selection_halo = None

    def __init__(self, **kwargs):
        kwargs["source_color"] = COL["baseCurve"]
        kwargs["candidate_color"] = COL["candidateCurve"]
        super().__init__(**kwargs)
        if (
            self.candidate_curve is None
            or self.probe_marker is None
            or self.probe_vline is None
            or self.probe_hline is None
        ):
            return
        # y major = nice_step(span, 8) with halves; x major follows the width
        # (one label per ~110 px) with fifths.
        self.plot.getAxis("left").tickSpacing = lambda lo, hi, size: [
            (major := nice_step(hi - lo, 8), 0),
            (major / 2, 0),
        ]
        self.plot.getAxis("bottom").tickSpacing = lambda lo, hi, size: [
            (major := nice_step(hi - lo, max(3, round(size / 110))), 0),
            (major / 5, 0),
        ]
        self._manual_selection_color = COL["candidateCurve"]
        apply_chart_theme(self.plot, self.pg)
        if self.source_curve is not None:
            self.source_curve.setPen(
                self.pg.mkPen(COL["baseCurve"], width=1.5, style=C.Qt.PenStyle.DashLine)
            )
            self.source_curve.setSymbol(None)
        self.candidate_curve.setZValue(5)
        self.candidate_curve.setSymbolPen(self.pg.mkPen(COL["candidateCurve"]))
        self.candidate_curve.setSymbolSize(4)
        # Neutral probe: ink crosshair at 45%, candidate-coloured marker.
        self.probe_marker.setZValue(9)
        self.probe_marker.setSymbolBrush(qcolor("candidateCurve"))
        self.probe_marker.setSymbolPen(self.pg.mkPen(COL["plotSurface"], width=2))
        crosshair = self.pg.mkPen(qcolor("ink", 0.45), width=1)
        self.probe_vline.setPen(crosshair)
        self.probe_hline.setPen(crosshair)
        for badge in (self.probe_x_axis_badge, self.probe_y_axis_badge):
            if badge is not None:
                style_value_badge(badge, self.pg)

    # The tier a scan is measuring colours its live candidate; None = neutral.
    candidate_tier_color: str | None = None

    def _live_color(self) -> str:
        return self.candidate_tier_color or COL["candidateCurve"]

    def _candidate_curve_pen(self):
        return self.pg.mkPen(self._live_color(), width=2.2)

    def set_candidate_tier_color(self, color: str | None) -> None:
        """Draw the live candidate, its points and the probe in ``color``."""
        color = COL.get(color, color) if color else None
        if color == self.candidate_tier_color or self.candidate_curve is None:
            return
        self.candidate_tier_color = color
        live = self._live_color()
        self.candidate_curve.setSymbolPen(self.pg.mkPen(live))
        self.candidate_curve.setSymbolBrush(live)
        if self.probe_marker is not None:
            self.probe_marker.setSymbolBrush(qcolor(live))
        self._apply_curve_highlights()

    def _emphasis(self) -> bool:
        return bool(self._highlighted_curve_id)

    def _previous_curve_pen(self, *, highlighted):
        if highlighted:
            return self._manual_selection_curve_pen()
        alpha = DIM_ALPHA if self._emphasis() else 0.6
        return self.pg.mkPen(qcolor("curveHistory", alpha), width=1)

    def _manual_selection_curve_pen(self):
        return self.pg.mkPen(self.selection_color or COL["candidateCurve"], width=3)

    def select_run(self, curve_id: str | None, color: str | None) -> None:
        self.selection_color = COL.get(color, color) if color else None
        self.set_highlighted_curve(curve_id)

    def _apply_curve_highlights(self):
        super()._apply_curve_highlights()
        selected_item = self._highlight_overlay_curve
        for trace in self.previous_curves:
            selected = self._curve_is_highlighted(trace["curve_id"])
            trace["item"].setZValue(1 if selected else -9)
            if selected:
                selected_item = trace["item"]
        if self._highlight_overlay_curve is not None:
            self._highlight_overlay_curve.setZValue(1)
        self._sync_selection_halo(selected_item)

    def _sync_selection_halo(self, item) -> None:
        if not hasattr(self, "plot"):
            return
        if self._selection_halo is not None:
            self.plot.removeItem(self._selection_halo)
            self._selection_halo = None
        if item is None:
            return
        xs, ys = item.getData()
        if xs is None or not len(xs):
            return
        self._selection_halo = self.plot.plot(
            xs, ys, pen=self.pg.mkPen(COL["plotSurface"], width=8), symbol=None
        )
        self._selection_halo.setZValue(0)
