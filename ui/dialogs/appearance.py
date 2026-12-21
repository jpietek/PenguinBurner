"""Appearance: colour theme, accent colour and font in one place.

Opened from the header's palette button. Every choice updates the sample
at the bottom straight away; **Apply** hands the new ``AppearanceSettings``
to the window, which saves it in ``[ui]`` and restyles the app.
Nothing here touches the GPU, the root service or a game.
"""

from __future__ import annotations

from dataclasses import replace

from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W

from ui.components.preference_rows import preference_group, preference_row
from ui.design.style import (
    BUNDLED_FAMILY,
    GAP,
    RAD,
    effective_accent,
    qcolor,
    system_accent,
    system_font_family,
    system_prefers_light,
)
from ui.design.tokens import (
    SYSTEM_ACCENT,
    AppearanceSettings,
    accent_presets,
    accent_roles,
    resolve_colors,
    resolve_mode,
)
from ui.dialogs.form_rows import layout_settings_dialog

THEME_CHOICES = (("auto", "Auto"), ("dark", "Dark"), ("light", "Light"))
FONT_CHOICES = (("custom", "Custom"), ("system", "System"))
SWATCH = 28
CONTROL_WIDTH = 260


def swatch_icon(color: str, size: int = 18) -> G.QIcon:
    """A filled accent disc with a hairline edge, so a light swatch still
    reads on a light card."""
    icon = G.QIcon()
    for ratio in (1, 2, 3):
        pixmap = G.QPixmap(size * ratio, size * ratio)
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(C.Qt.GlobalColor.transparent)
        painter = G.QPainter(pixmap)
        painter.setRenderHint(G.QPainter.RenderHint.Antialiasing)
        painter.setPen(G.QPen(qcolor("border"), 1))
        painter.setBrush(G.QColor(color))
        painter.drawEllipse(C.QRectF(0.5, 0.5, size - 1, size - 1))
        painter.end()
        icon.addPixmap(pixmap)
    return icon


class Segmented(W.QWidget):
    """A row of exclusive buttons; ``value()`` is the checked choice."""

    changed = C.Signal(str)

    def __init__(self, choices, value: str, name: str, parent=None):
        super().__init__(parent)
        row = W.QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(GAP["xs"])
        self.group = W.QButtonGroup(self)
        self.buttons: dict[str, W.QPushButton] = {}
        for key, text in choices:
            button = W.QPushButton(text)
            button.setProperty("segment", True)
            button.setCheckable(True)
            button.setChecked(key == value)
            button.setAccessibleName(f"{name}: {text}")
            button.clicked.connect(lambda _c=False, k=key: self.changed.emit(k))
            self.group.addButton(button)
            self.buttons[key] = button
            row.addWidget(button)

    def value(self) -> str:
        return next(k for k, b in self.buttons.items() if b.isChecked())

    def set_value(self, value: str) -> None:
        self.buttons[value].setChecked(True)


class AccentPicker(W.QWidget):
    """System (the desktop's accent, the default), preset swatches and
    Custom…; the selected swatch carries a ring."""

    changed = C.Signal(str)

    def __init__(self, value: str, parent=None):
        super().__init__(parent)
        row = W.QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(GAP["xs"])
        self.group = W.QButtonGroup(self)
        self.system_button = W.QPushButton("System")
        self.system_button.setProperty("segment", True)
        self.system_button.setCheckable(True)
        self.system_button.setIconSize(C.QSize(12, 12))
        self.system_button.setToolTip("Follow the desktop accent colour")
        self.system_button.setAccessibleName("Accent: System")
        self.system_button.clicked.connect(lambda: self.changed.emit(SYSTEM_ACCENT))
        self.group.addButton(self.system_button)
        row.addWidget(self.system_button)
        row.addSpacing(GAP["xs"])
        self.swatches: dict[str, W.QToolButton] = {}
        for name, label, _swatch in accent_presets():
            self.swatches[name] = self._swatch(label, name)
            row.addWidget(self.swatches[name])
        # The custom swatch appears once a colour is picked.
        self.custom_swatch = self._swatch("Custom colour", "")
        self.custom_swatch.hide()
        row.addWidget(self.custom_swatch)
        row.addSpacing(GAP["xs"])
        self.custom_button = W.QPushButton("Custom…")
        self.custom_button.setObjectName("accentCustom")
        self.custom_button.clicked.connect(self.pick_custom)
        row.addWidget(self.custom_button)
        self.mode = "dark"
        self._value = ""
        self.set_value(value)

    def _swatch(self, label: str, value: str) -> W.QToolButton:
        swatch = W.QToolButton()
        swatch.setObjectName("accentSwatch")
        swatch.setCheckable(True)
        swatch.setFixedSize(SWATCH, SWATCH)
        swatch.setIconSize(C.QSize(18, 18))
        swatch.setToolTip(label)
        swatch.setAccessibleName(f"Accent: {label}")
        swatch.clicked.connect(
            lambda _c=False, s=swatch: self.changed.emit(s.property("accent"))
        )
        swatch.setProperty("accent", value)
        self.group.addButton(swatch)
        return swatch

    def value(self) -> str:
        return self._value

    def set_value(self, value: str) -> None:
        self._value = value
        if value == SYSTEM_ACCENT:
            self.system_button.setChecked(True)
        elif value in self.swatches:
            self.swatches[value].setChecked(True)
        else:
            self.custom_swatch.setProperty("accent", value)
            self.custom_swatch.setToolTip(f"Custom colour {value}")
            self.custom_swatch.show()
            self.custom_swatch.setChecked(True)
        self.repaint_swatches()

    def set_mode(self, mode: str) -> None:
        """Swatches show the accent as the chosen theme will draw it."""
        self.mode = mode
        self.repaint_swatches()

    def repaint_swatches(self) -> None:
        system = accent_roles(effective_accent(SYSTEM_ACCENT), self.mode)["accent"]
        self.system_button.setIcon(swatch_icon(system, 12))
        for swatch in [*self.swatches.values(), self.custom_swatch]:
            accent = swatch.property("accent")
            if accent:
                swatch.setIcon(swatch_icon(accent_roles(accent, self.mode)["accent"]))

    def pick_custom(self) -> None:
        start = accent_roles(effective_accent(self._value), self.mode)["accent"]
        color = W.QColorDialog.getColor(G.QColor(start), self, "Accent colour")
        if color.isValid():
            value = color.name().upper()
            self.set_value(value)
            self.changed.emit(value)


class AppearanceSample(W.QFrame):
    """Show pending settings on ordinary Qt widgets without applying them."""

    def __init__(self):
        super().__init__()
        self.setObjectName("appearanceSample")
        self.setAccessibleName("Appearance sample")
        self.setAttribute(C.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(GAP["md"], GAP["xs"], GAP["md"], GAP["sm"])
        layout.setSpacing(GAP["sm"])
        tabs = W.QTabBar()
        tabs.setDrawBase(False)
        tabs.setExpanding(False)
        for text in ("Auto UV", "Profiles", "Game Library"):
            tabs.addTab(text)
        tabs.setCurrentIndex(1)
        layout.addWidget(tabs)
        profile = W.QLabel("Balanced   ·   −45 W   ·   98% of stock FPS")
        profile.setObjectName("sampleSelection")
        layout.addWidget(profile)
        actions = W.QHBoxLayout()
        actions.addWidget(W.QLabel("Verified"))
        actions.addStretch()
        tabs.setFocusPolicy(C.Qt.FocusPolicy.NoFocus)
        for text, checked in (("Silent fan curve", True), ("Apply on startup", False)):
            box = W.QCheckBox(text)
            box.setChecked(checked)
            box.setFocusPolicy(C.Qt.FocusPolicy.NoFocus)
            actions.addWidget(box)
        layout.addLayout(actions)

    def show_settings(self, colors: dict[str, str], family: str) -> None:
        c = colors
        self.setStyleSheet(f"""
            QFrame#appearanceSample {{background:{c["window"]};border:1px solid {c["border"]};border-radius:{RAD["panel"]}px}}
            QWidget {{font-family:"{family}";color:{c["ink"]}}}
            QTabBar::tab {{background:{c["panel"]};color:{c["secondary"]};padding:6px 12px}}
            QTabBar::tab:selected {{color:{c["ink"]};border-bottom:3px solid {c["accent"]}}}
            QLabel#sampleSelection {{background:{c["selection"]};padding:6px 10px}}
            QCheckBox::indicator {{background:{c["control"]};border-color:{c["quiet"]}}}
            QCheckBox::indicator:checked {{background:{c["primary"]};border-color:{c["primaryBorder"]}}}
        """)


class AppearanceDialog(W.QDialog):
    """Theme, accent and font; ``applied`` carries the new settings."""

    applied = C.Signal(object)

    def __init__(self, current: AppearanceSettings, parent=None):
        super().__init__(parent)
        self.setObjectName("appearanceDialog")
        self.setWindowTitle("Appearance")
        self.setModal(True)
        self.settings = current.normalized()
        body = W.QWidget()
        layout = W.QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP["sm"])

        colors, colors_rows = preference_group(QtWidgets=W)
        self.theme = Segmented(THEME_CHOICES, self.settings.theme, "Theme")
        self.theme.changed.connect(lambda v: self._update(theme=v))
        self.theme_row = preference_row(
            QtWidgets=W,
            QtCore=C,
            rows_layout=colors_rows,
            title="Theme",
            subtitle=self._theme_subtitle(),
            control=self.theme,
        )
        self.accent = AccentPicker(self.settings.accent)
        self.accent.changed.connect(lambda v: self._update(accent=v))
        self.accent_row = preference_row(
            QtWidgets=W,
            QtCore=C,
            rows_layout=colors_rows,
            title="Accent colour",
            subtitle=self._accent_subtitle(),
            control=self.accent,
        )
        layout.addWidget(colors)

        fonts, font_rows = preference_group(QtWidgets=W)
        self.font_mode = Segmented(FONT_CHOICES, self.settings.font, "Font")
        self.font_mode.changed.connect(lambda v: self._update(font=v))
        self.font_row = preference_row(
            QtWidgets=W,
            QtCore=C,
            rows_layout=font_rows,
            title="Font",
            subtitle=self._font_subtitle(),
            control=self.font_mode,
        )
        self.family = W.QFontComboBox()
        self.family.setObjectName("appearanceFontFamily")
        self.family.setAccessibleName("Custom font")
        self.family.setFixedWidth(CONTROL_WIDTH)
        self.family.setFontFilters(W.QFontComboBox.FontFilter.ScalableFonts)
        self.family.setCurrentFont(G.QFont(self.settings.font_family))
        self.family.currentFontChanged.connect(
            lambda font: self._update(font_family=font.family())
        )
        self.family_row = preference_row(
            QtWidgets=W,
            QtCore=C,
            rows_layout=font_rows,
            title="Custom font",
            subtitle=f"{BUNDLED_FAMILY} ships with PenguinBurner.",
            control=self.family,
        )
        layout.addWidget(fonts)

        preview = W.QLabel("Preview  ·  Nothing changes until you click Apply.")
        preview.setObjectName("caption")
        layout.addWidget(preview)
        self.sample = AppearanceSample()
        layout.addWidget(self.sample)
        layout.addStretch()

        standard = W.QDialogButtonBox.StandardButton
        buttons = W.QDialogButtonBox(
            standard.RestoreDefaults | standard.Cancel | standard.Apply
        )
        self.defaults_button = buttons.button(standard.RestoreDefaults)
        self.defaults_button.clicked.connect(self.restore_defaults)
        buttons.rejected.connect(self.reject)
        self.apply_button = buttons.button(standard.Apply)
        self.apply_button.setObjectName("nextAction")
        self.apply_button.setDefault(True)
        self.apply_button.clicked.connect(self._apply)
        self._refresh()
        layout_settings_dialog(self, body, buttons, QtWidgets=W, width=640)

    def _mode(self) -> str:
        return resolve_mode(self.settings.theme, system_prefers_light())

    def _theme_subtitle(self) -> str:
        if self.settings.theme != "auto":
            return "Auto follows your desktop's light or dark setting."
        return f"Follows your desktop, now {self._mode()}."

    def _accent_subtitle(self) -> str:
        if self.settings.accent != SYSTEM_ACCENT:
            return "Buttons, links, selection and the current tab."
        if system_accent() is None:
            return "No desktop accent; PenguinBurner green is used."
        return "Follows your desktop's accent colour."

    def _font_subtitle(self) -> str:
        if self.settings.font == "system":
            return f"Uses your desktop font, {system_font_family()}."
        return "Looks the same on every desktop."

    def _update(self, **changes) -> None:
        self.settings = replace(self.settings, **changes).normalized()
        self._refresh()

    def _refresh(self) -> None:
        mode = self._mode()
        self.accent.set_mode(mode)
        self.theme_row.property("subtitleLabel").setText(self._theme_subtitle())
        self.font_row.property("subtitleLabel").setText(self._font_subtitle())
        self.accent_row.property("subtitleLabel").setText(self._accent_subtitle())
        custom = self.settings.font == "custom"
        self.family.setEnabled(custom)
        self.family_row.property("titleLabel").setEnabled(custom)
        self.family_row.property("subtitleLabel").setEnabled(custom)
        family = self.settings.font_family if custom else system_font_family()
        self.sample.show_settings(
            resolve_colors(mode, effective_accent(self.settings.accent)), family
        )

    def restore_defaults(self) -> None:
        self.settings = AppearanceSettings()
        self.theme.set_value(self.settings.theme)
        self.accent.set_value(self.settings.accent)
        self.font_mode.set_value(self.settings.font)
        with C.QSignalBlocker(self.family):
            self.family.setCurrentFont(G.QFont(self.settings.font_family))
        self._refresh()

    def _apply(self) -> None:
        self.applied.emit(self.settings)
        self.accept()
