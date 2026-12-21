"""Preserve plot line weights in high-resolution Qt documentation captures."""

from unittest.mock import patch

import pyqtgraph as pg


def scale_plot_pens(app):
    # pyqtgraph's cosmetic pens use physical pixels, even on a HiDPI surface.
    make_pen = pg.mkPen
    scale = app.devicePixelRatio()

    def scaled_pen(*args, **kwargs):
        if "width" in kwargs:
            kwargs["width"] *= scale
        return make_pen(*args, **kwargs)

    return patch.object(pg, "mkPen", scaled_pen)
