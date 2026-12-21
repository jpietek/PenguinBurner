"""Profile actions, optional saved curves and the Apply controls."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6 import QtCore as C
from PySide6 import QtWidgets as W

from ui.components.profile_style import profile_icon, repolish, text_label
from ui.design.style import GAP, tab_icon
from ui.features.profiles.profile_curves import ProfileCurves, SavedCurves


@dataclass(frozen=True)
class DetailState:
    mode: str = "none"
    title: str = "No profile selected"
    subtitle: str = "Select a profile to apply, edit or verify it."
    status: tuple[str, str] = ("", "")
    curves: SavedCurves = SavedCurves()
    edit_vf_reason: str = ""
    show_fan_button: bool = True
    verify_reason: str = ""
    silent_fan_checked: bool = False
    silent_fan_enabled: bool = True
    silent_fan_subtitle: str = ""
    startup_checked: bool = False
    startup_enabled: bool = True
    startup_subtitle: str = ""
    startup_profile: str = ""
    primary_text: str = "Apply"
    primary_action: str = "apply"
    primary_enabled: bool = True
    primary_tooltip: str = ""
    primary_secondary: bool = False
    notice: tuple[str, str] = ("", "")


class ProfileDetails(W.QFrame):
    """The toolbar sits above the table, and the footer follows the selection."""

    primary = C.Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("profileDetails")
        self.state = DetailState()
        self.toolbar = W.QToolBar("Profile actions", self)
        self.toolbar.setObjectName("profileActions")
        self.toolbar.setMovable(False)
        self.toolbar.setIconSize(C.QSize(16, 16))
        self.toolbar.setToolButtonStyle(C.Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toolbar.setSizePolicy(
            W.QSizePolicy.Policy.Expanding, W.QSizePolicy.Policy.Fixed
        )
        standard = self.style().standardIcon
        icons = W.QStyle.StandardPixmap
        chart = profile_icon("office-chart-line", tab_icon("auto-uv"))
        self.edit_vf = self.toolbar.addAction(chart, "Edit V/F curve…")
        self.edit_fan = self.toolbar.addAction(
            profile_icon("document-edit", standard(icons.SP_FileDialogDetailedView)),
            "Edit fan curve…",
        )
        self.verify = self.toolbar.addAction(
            profile_icon("system-run", standard(icons.SP_DialogApplyButton)),
            "Verify…",
        )
        self.more_button = W.QToolButton()
        self.more_button.setText("More actions")
        self.more_button.setPopupMode(W.QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more_button.setAutoRaise(True)
        self.toolbar.addWidget(self.more_button)
        spacer = W.QWidget()
        spacer.setSizePolicy(
            W.QSizePolicy.Policy.Expanding, W.QSizePolicy.Policy.Preferred
        )
        self.toolbar.addWidget(spacer)
        self.delete_action = self.toolbar.addAction(
            profile_icon("edit-delete", standard(icons.SP_TrashIcon), "loss"), "Delete"
        )
        self.toolbar.addSeparator()
        self.restore_action = self.toolbar.addAction(
            profile_icon("edit-undo", standard(icons.SP_DialogResetButton)),
            "Restore defaults",
        )

        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 1)
        layout.setSpacing(GAP["sm"])
        self.curves = ProfileCurves()
        layout.addWidget(self.curves, 1)
        self.notice = text_label("", "profilesNotice", wrap=True)
        self.notice.setTextFormat(C.Qt.TextFormat.PlainText)
        self.notice.setAccessibleName("Profile status")
        layout.addWidget(self.notice)
        controls = W.QHBoxLayout()
        controls.setSpacing(GAP["md"])
        self.status = text_label("", "profilesNotice")
        self.status.setTextFormat(C.Qt.TextFormat.PlainText)
        controls.addWidget(self.status)
        self.show_curves = W.QToolButton()
        self.show_curves.setIcon(chart)
        self.show_curves.setToolButtonStyle(
            C.Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.show_curves.setAutoRaise(True)
        self.show_curves.setCheckable(True)
        self.show_curves.setChecked(True)
        self.show_curves.toggled.connect(self._update_preview)
        controls.addWidget(self.show_curves)
        controls.addStretch()
        self.silent_switch = W.QCheckBox("Silent fan curve")
        self.silent_switch.setObjectName("silentFanSwitch")
        self.startup_switch = W.QCheckBox("Apply on startup")
        self.startup_switch.setObjectName("applyOnStartupSwitch")
        self.primary_button = W.QPushButton()
        self.primary_button.setObjectName("profilesPrimary")
        self.primary_button.setMinimumWidth(108)
        self.primary_button.clicked.connect(
            lambda: self.primary.emit(self.state.primary_action)
        )
        for control in (self.silent_switch, self.startup_switch, self.primary_button):
            controls.addWidget(control)
        layout.addLayout(controls)

    def _update_preview(self) -> None:
        expanded = self.show_curves.isChecked()
        self.show_curves.setText("Hide curves" if expanded else "Show curves")
        available = self.state.mode == "single" and self.state.curves.available()
        self.show_curves.setVisible(available)
        self.curves.setVisible(expanded and available)
        if expanded and available:
            self.curves.set_curves(self.state.curves)
        vertical = (
            W.QSizePolicy.Policy.Expanding
            if expanded and available
            else W.QSizePolicy.Policy.Fixed
        )
        self.setSizePolicy(W.QSizePolicy.Policy.Expanding, vertical)

    def set_state(self, state: DetailState) -> None:
        self.state = state
        single = state.mode == "single"
        self._update_preview()
        self.edit_vf.setEnabled(single and not state.edit_vf_reason)
        self.edit_vf.setToolTip(state.edit_vf_reason or self.edit_vf.text())
        self.edit_fan.setVisible(state.show_fan_button)
        self.edit_fan.setEnabled(single)
        self.verify.setVisible(state.primary_action != "verify")
        self.verify.setEnabled(single and not state.verify_reason)
        self.verify.setToolTip(
            state.verify_reason or "Run a stability check on this profile."
        )
        self.more_button.setEnabled(single)
        for widget in (self.silent_switch, self.startup_switch, self.primary_button):
            widget.setVisible(single)
        self.status.setText(
            "  ·  ".join(filter(None, (state.status[0], state.subtitle)))
            if single
            else state.title
        )
        self.status.setToolTip(state.title if single else state.subtitle)
        self.status.setProperty(
            "tone", "warning" if state.status[1] == "warning" else ""
        )
        repolish(self.status)
        text, tone = state.notice
        self.notice.setText(text)
        self.notice.setVisible(bool(text))
        self.notice.setProperty("tone", tone)
        repolish(self.notice)
        if not single:
            return
        for checkbox, checked, enabled in (
            (self.silent_switch, state.silent_fan_checked, state.silent_fan_enabled),
            (self.startup_switch, state.startup_checked, state.startup_enabled),
        ):
            with C.QSignalBlocker(checkbox):
                checkbox.setChecked(checked)
            checkbox.setEnabled(enabled)
        self.silent_switch.setToolTip(state.silent_fan_subtitle)
        self.startup_switch.setToolTip(
            f"{state.startup_subtitle}\nStartup profile: {state.startup_profile}\n"
            "Unchecking clears this GPU’s saved boot profile immediately."
        )
        self.primary_button.setText(state.primary_text)
        self.primary_button.setEnabled(state.primary_enabled)
        self.primary_button.setToolTip(state.primary_tooltip)
        self.primary_button.setProperty(
            "role", "secondary" if state.primary_secondary else ""
        )
        repolish(self.primary_button)
