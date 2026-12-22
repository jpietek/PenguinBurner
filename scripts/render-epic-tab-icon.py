#!/usr/bin/env python3
"""Draw ui/assets/tab-epic.png, the Epic Games library badge.

Used only where the launcher's own icon is not installed, so it is
deliberately not Epic's logo: a plain storefront awning over a door.

    python3 scripts/render-epic-tab-icon.py [--output PATH]
"""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from tab_icon import BODY, GLYPH, brush, main


def draw_glyph(painter, QtCore, QtGui) -> None:
    painter.setBrush(brush(QtGui, BODY))
    painter.drawRoundedRect(QtCore.QRectF(28, 30, 72, 14), 6, 6)
    painter.setBrush(brush(QtGui, GLYPH))
    for left in (28, 52, 76):
        painter.drawRoundedRect(QtCore.QRectF(left, 48, 24, 18), 9, 9)
    painter.setBrush(brush(QtGui, BODY))
    painter.drawRoundedRect(QtCore.QRectF(36, 72, 22, 28), 4, 4)
    painter.drawRoundedRect(QtCore.QRectF(66, 72, 26, 18), 4, 4)


if __name__ == "__main__":
    raise SystemExit(main(draw_glyph, asset_name="tab-epic.png", doc=__doc__))
