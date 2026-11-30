"""The In-Game Overlay page: the overlay settings panel in the card layout
every page shares, with the selected game's wide artwork behind the HUD
preview.

Everything the overlay tab does runs through ``OverlayConfigPanel``:
overlay.toml loaded and saved on each explicit edit, the
1 s re-sync that picks up shortcut and CLI edits, the telemetry a wrapped game
publishes, the vkcube live preview and the Keyboard shortcuts dialog. This
module lays it out, and takes the selected game and the running tier from the
other pages (``set_game``, ``set_running_tier``).
"""

from __future__ import annotations

from pathlib import Path

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from integrations.launchers.library import LibraryGame
from integrations.steam.library import game_hero_path
from integrations.steam.users import default_steam_root
from ui.components.library_style import library_stylesheet
from ui.components.overlay_config import OverlayConfigPanel
from ui.components.overlay_preview import (
    CANVAS_H,
    CANVAS_W,
    overlay_preview_class,
)
from ui.design.style import COL, RAD, TYPE, WEIGHT, focus_visible, qcolor

CAPTION_SAMPLE = "Illustrative preview · sample readings"
CAPTION_LIVE = "Live readings from a wrapped game"
# The daemon publishes GPU and host readings with no game running; frame
# rates and latency then stay samples.
CAPTION_GPU = "Live GPU readings · sample frame rates"
KDE_OPENED = (
    "Opened KDE shortcut settings. PenguinBurner's overlay actions are listed there."
)
# Below this page width the metric groups stack under the settings column.
TWO_COLUMN_MIN_W = 880

c = COL


def page_stylesheet() -> str:
    return f"""
QLabel#overlayPreviewTitle {{
    font-size: {TYPE["section"]}px; font-weight: {WEIGHT["semibold"]}; color: {c["ink"]};
}}
QLabel#overlayEmptyMetrics {{
    font-size: {TYPE["caption"]}px; color: {c["secondary"]}; padding: 2px 16px 16px;
}}
QLabel#overlayNote {{
    font-size: {TYPE["caption"]}px; color: {c["secondary"]}; padding: 10px 16px 14px;
    border-top: 1px solid {c["divider"]};
}}
QLabel#overlayConfigStatus {{
    background: {c["raised"]}; border: 1px solid {c["border"]};
    border-left: 2px solid {c["accent"]}; border-radius: {RAD["control"]}px;
    padding: 8px 12px; color: {c["ink"]};
}}
QLabel#overlayConfigStatus[error="true"] {{ color: {c["loss"]}; border-left-color: {c["loss"]}; }}
QToolButton#infoButton {{
    padding: 0; min-width: 20px; min-height: 20px; max-width: 20px; max-height: 20px;
    border: 1px solid {c["border"]}; border-radius: 10px; background: transparent;
    color: {c["secondary"]}; font-size: {TYPE["caption"]}px; font-weight: {WEIGHT["semibold"]};
}}
QToolButton#infoButton:hover {{ color: {c["ink"]}; border-color: {c["quiet"]}; background: {c["controlHover"]}; }}
QToolButton#infoButton:pressed, QToolButton#infoButton:checked {{
    color: {c["ink"]}; background: {c["selection"]}; border-color: {c["accent"]};
}}
"""


def dialog_stylesheet() -> str:
    return f"""
QDialog#overlayShortcutsDialog, QDialog#overlayShortcutsDialog QScrollArea,
QDialog#overlayShortcutsDialog QScrollArea > QWidget > QWidget {{ background: {c["window"]}; border: none; }}
QDialog#overlayShortcutsDialog QLabel {{ color: {c["ink"]}; font-size: {TYPE["body"]}px; }}
QLabel#overlayShortcutError {{
    background: {c["raised"]}; border: 1px solid {c["border"]}; border-left: 2px solid {c["loss"]};
    border-radius: {RAD["control"]}px; padding: 8px 12px; color: {c["loss"]};
}}
QDialog#overlayShortcutsDialog QLineEdit {{
    font-family: "DejaVu Sans Mono", monospace; font-size: {TYPE["caption"]}px;
    color: {c["secondary"]}; background: {c["raised"]};
}}
"""


class GameArtworkPreview(overlay_preview_class(C, G, W)):
    """Keep the app's native HUD painter, replacing its 16:9 scenery only."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.artwork = G.QPixmap()

    def set_artwork(self, artwork):
        self.artwork = artwork
        self.update()

    def _paint_scene(self, painter):
        frame = C.QRectF(0, 0, CANVAS_W, CANVAS_H)
        if self.artwork.isNull():
            # A token backdrop (the app's stand-in scene is purple-blue).
            backdrop = G.QLinearGradient(0, 0, 0, CANVAS_H)
            backdrop.setColorAt(0, qcolor("raised"))
            backdrop.setColorAt(1, qcolor("plotSurface"))
            painter.fillRect(frame, backdrop)
            return
        source = C.QRectF(self.artwork.rect())
        scale = max(frame.width() / source.width(), frame.height() / source.height())
        source.setSize(C.QSizeF(frame.width() / scale, frame.height() / scale))
        source.moveCenter(C.QRectF(self.artwork.rect()).center())
        painter.save()
        painter.setRenderHint(G.QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(frame, self.artwork, source)
        shade = G.QLinearGradient(0, 0, 0, CANVAS_H)
        shade.setColorAt(0, qcolor("window", 0.4))
        shade.setColorAt(1, qcolor("panel", 0.73))
        painter.fillRect(frame, shade)
        painter.restore()


def steam_hero_artwork(game: LibraryGame | None) -> Path | None:
    """The wide art Steam cached for a Steam game; other launchers have none."""
    if game is None or game.launcher != "steam":
        return None
    return game_hero_path(game.game_id, steam_root=default_steam_root())


def preview_caption(telemetry: dict[str, str]) -> str:
    if str(telemetry.get("present_fps") or "").strip():
        return CAPTION_LIVE
    return CAPTION_GPU if telemetry else CAPTION_SAMPLE


class OverlayPanel(OverlayConfigPanel):
    """The overlay settings panel in the page's card layout.

    ``running_tier`` is the tier the other pages report as running (Adaptive's
    live tier, the running profile's tier, or "Default" at stock). Empty means
    unknown: the HUD preview then keeps its sample tier. A tier published by a wrapped game always wins.
    """

    def __init__(self, *, config_path: str | Path | None = None):
        self.art_path: Path | None = None
        self.game_name = ""
        super().__init__(QtCore=C, QtWidgets=W, config_path=config_path)

    def _preview_widget_class(self):
        return GameArtworkPreview

    def _column_count(self, width):
        return 2 if width >= TWO_COLUMN_MIN_W else 1

    # -- what the other pages feed in -----------------------------------------

    def artwork_path(self, game: LibraryGame | None) -> Path | None:
        return steam_hero_artwork(game)

    def set_game(self, game: LibraryGame | None) -> None:
        """Game Library's selection: its wide artwork behind the preview."""
        path = self.artwork_path(game)
        self.game_name = game.name if game is not None and path is not None else ""
        self.preview.setAccessibleName(
            f"{self.game_name or 'Illustrative'} overlay preview"
        )
        if path == self.art_path:
            return
        self.art_path = path
        self.preview.set_artwork(G.QPixmap(str(path)) if path else G.QPixmap())

    def set_running_tier(self, tier: str | None) -> None:
        tier = str(tier or "")
        if tier != self.running_tier:
            self.running_tier = tier
            self.refresh_preview()

    # -- readings ---------------------------------------------------------------

    def _show_readings(self, telemetry: dict[str, str]) -> None:
        super()._show_readings(telemetry)
        self.preview_caption_label.setText(preview_caption(telemetry))

    def _show_status(self, message: str, *, error: bool = False):
        super()._show_status(message, error=error)
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

    # -- keyboard shortcuts -----------------------------------------------------

    def _show_shortcuts(self):
        """KDE opens its own shortcut settings; otherwise, or when that
        fails, the shortcuts dialog opens."""
        before = getattr(self, "_shortcuts_dialog", None)
        super()._show_shortcuts()
        dialog = getattr(self, "_shortcuts_dialog", None)
        if dialog is None or dialog is before:
            self._show_status(KDE_OPENED)
            return
        dialog.setStyleSheet(focus_visible(dialog_stylesheet()))


class OverlayPage(W.QWidget):
    """The In-Game Overlay tab. ``panel`` exposes ``set_game`` and
    ``set_running_tier`` for the Game Library and Profiles pages."""

    def __init__(self, panel: OverlayPanel | None = None, parent=None):
        super().__init__(parent)
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.panel = panel if panel is not None else OverlayPanel()
        self.setStyleSheet(focus_visible(library_stylesheet() + page_stylesheet()))
        layout.addWidget(self.panel.widget)
        # The panel's 1 s re-sync runs only while this page is shown.
        self.panel.timer.stop()

    def showEvent(self, event):
        super().showEvent(event)
        self.panel.refresh_preview()
        self.panel.timer.start(1000)

    def hideEvent(self, event):
        super().hideEvent(event)
        self.panel.timer.stop()
