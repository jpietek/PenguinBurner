"""The new PenguinBurner window (ui/shell_window.py): shell, Appearance
persistence and the classic-window placeholders."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tomllib

import pytest
from PySide6 import QtWidgets as W
from PySide6.QtCore import QPoint
from PySide6.QtTest import QTest

import ui.design.style as design
import ui.shell_window as shell
from cli import runtime_config_file
from ui.design.tokens import AppearanceSettings, resolve_colors
from ui.features.overlay.overlay_page import OverlayPage
from ui.features.profiles.profile_model import GpuTarget, LactExport, Target
from ui.features.profiles.profiles_page import ProfilesPage
from ui.features.tuning.auto_uv_page import AutoUvPage


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[ui]\npersist_on_startup = true\n\n[fan]\nmode = "auto"\n')
    monkeypatch.setattr(runtime_config_file, "default_config_path", lambda: path)
    return path


@pytest.fixture
def window(
    isolated_theme, config, offline_profiles, offline_auto_uv, monkeypatch, tmp_path,
    dispose_window, request,
):
    qapp = isolated_theme
    # Game Library reads no host launcher, daemon or GPU here.
    from functools import partial

    from ui.features.library import library_tab

    monkeypatch.setenv("PENGUIN_BURNER_DAEMON_SOCKET", str(tmp_path / "no-daemon.sock"))
    monkeypatch.setattr(
        library_tab,
        "GameLibraryTab",
        partial(library_tab.GameLibraryTab, sources=(), gpu_choices=tuple),
    )
    design.install_theme(qapp, getattr(request, "param", AppearanceSettings()))
    win = shell.ShellWindow()
    shell.CURRENT["window"] = win
    yield win
    current = shell.CURRENT["window"]
    if current is not None:
        dispose_window(current)
    shell.CURRENT["window"] = None


def test_appearance_round_trips_through_ui_config_and_keeps_other_settings(config):
    assert shell.load_appearance() == AppearanceSettings()
    shell.save_appearance(AppearanceSettings(theme="light", accent="#12AB34"))
    stored = tomllib.loads(config.read_text())
    assert stored["ui"]["appearance_theme"] == "light"
    assert stored["ui"]["appearance_accent"] == "#12AB34"
    assert stored["ui"]["persist_on_startup"] is True
    assert stored["fan"] == {"mode": "auto"}
    assert shell.load_appearance() == AppearanceSettings(
        theme="light", accent="#12AB34"
    )


def test_unknown_or_corrupt_appearance_falls_back_to_defaults(config):
    config.write_text('[ui]\nappearance_theme = "sepia"\nappearance_font = 3\n')
    assert shell.load_appearance() == AppearanceSettings()
    config.write_text("not toml [")
    assert shell.load_appearance() == AppearanceSettings()
    # A corrupt config is never rewritten with only [ui].
    with pytest.raises(Exception):  # noqa: B017
        shell.save_appearance(AppearanceSettings(theme="light"))
    assert config.read_text() == "not toml ["


def test_every_tab_has_its_page(window):
    assert [window.tabs.tabText(i) for i in range(window.tabs.count())] == [
        "Auto UV",
        "Profiles",
        "Game Library",
        "In-Game Overlay",
    ]
    for index, page in enumerate(window.pages):
        window.tabs.setCurrentIndex(index)
        assert window.stack.currentWidget() is page
        if index == shell.LIBRARY_TAB:
            # The fixture builds it through a partial, so check by name.
            assert type(page).__name__ == "GameLibraryTab"
            assert page is window.library_tab
        elif index == shell.OVERLAY_PAGE:
            assert isinstance(page, OverlayPage)
        elif index == 1:
            assert isinstance(page, ProfilesPage) and page is window.profiles_tab.page
        else:
            assert isinstance(page, AutoUvPage)


@pytest.fixture
def window_with_saved_profiles(window, offline_profiles, monkeypatch):
    monkeypatch.setattr(
        offline_profiles, "read_auto_uv_profile_summaries",
        lambda: [{"profile_id": f"p{i}"} for i in range(6)],
    )
    page = window.profiles_tab.page
    page.source.refresh()
    page.reload()
    return window


def painted_border(window, card, y):
    # Sample away from the rounded corner at the same screen position on each tab.
    assert card.isVisible()
    point = card.mapTo(window, QPoint(80, y))
    capture = window.grab()
    scale = capture.devicePixelRatio()
    color = capture.toImage().pixelColor(round(point.x() * scale), round(point.y() * scale))
    assert color.name() == design.COL["border"].lower()
    return point


@pytest.mark.parametrize(
    "window",
    [
        AppearanceSettings(),
        AppearanceSettings(font="custom", font_family="Noto Sans"),
        AppearanceSettings(font="custom", font_family="Noto Sans Devanagari"),
    ],
    indirect=True,
)
def test_page_descriptions_and_top_borders_align(window_with_saved_profiles):
    from ui.components.page_header import PageHeader

    window = window_with_saved_profiles
    window.resize(1280, 840)
    window.show()
    descriptions, borders = [], []
    for index, frame_name in (
        (1, "profilesCard"),
        (shell.LIBRARY_TAB, "libraryPane"),
        (shell.OVERLAY_PAGE, "overlayPreviewCard"),
    ):
        window.tabs.setCurrentIndex(index)
        W.QApplication.processEvents()
        page = window.stack.currentWidget()
        label = page.findChild(PageHeader).subtitle
        assert label.isVisible() and label.font().pixelSize() == 14
        descriptions.append(label.mapTo(window, QPoint(0, label.height() // 2)))
        card = page.findChild(W.QFrame, frame_name)
        borders.append(painted_border(window, card, 0))
    assert descriptions[0] == descriptions[1] == descriptions[2]
    assert borders[0] == borders[1] == borders[2]


def test_profiles_and_auto_uv_bottom_borders_align_after_resize(window_with_saved_profiles):
    window = window_with_saved_profiles
    profiles = window.profiles_tab.page
    window.show()
    for height in (840, 960, 720):
        window.resize(1280, height)
        borders = []
        for index, card in enumerate((window.auto_uv_page.runs_card, profiles.detail)):
            window.tabs.setCurrentIndex(index)
            W.QApplication.processEvents()
            if index == 1:
                scroll = profiles.findChild(W.QScrollArea, "profilesScroll")
                scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
            borders.append(painted_border(window, card, card.height() - 1))
        assert borders[0] == borders[1]


def test_status_band_shows_only_what_a_page_reports(window):
    window.show()
    # Profiles always reports what runs now and at startup.
    assert window.status_running.full_text() == (
        "No running/autostart profile available yet."
    )
    assert not window.status_detail.isVisible()
    single_line_height = window.status_band.height()
    window.set_global_status(None, "profiles")
    assert not window.status_band.isVisible()
    window.set_global_status({"running": "Running Balanced", "detail": "GPU 0"}, "profiles")
    assert window.status_band.isVisible()
    W.QApplication.processEvents()
    assert window.status_running.full_text() == "Running Balanced"
    assert window.status_detail.isVisible()
    assert window.status_detail.font().pixelSize() < window.status_running.font().pixelSize()
    assert window.status_detail.font().weight() < window.status_running.font().weight()
    assert window.status_band.height() > single_line_height
    window.set_global_status({"detail": "GPU 0"}, "profiles")
    assert not window.status_running.isVisible()
    assert window.status_detail.isVisible()
    window.set_global_status(None, "profiles")
    assert not window.status_band.isVisible()


def test_appearance_preview_is_local_and_keeps_actions_in_view(isolated_theme, config):
    before = config.read_bytes()
    dialog = shell.AppearanceDialog(AppearanceSettings(theme="dark"))
    applied = []
    dialog.applied.connect(applied.append)
    dialog.resize(640, 380)
    dialog.show()
    isolated_theme.processEvents()
    initial = dialog.sample.grab().toImage()
    dialog.theme.buttons["light"].click()
    isolated_theme.processEvents()
    assert dialog.sample.grab().toImage() != initial
    assert dialog.settings.theme == "light"
    assert not any(w.focusPolicy() for w in dialog.sample.findChildren(W.QCheckBox))
    form = dialog.findChild(W.QScrollArea)
    buttons = dialog.findChild(W.QDialogButtonBox)
    assert form is not None and buttons is not None
    assert form.verticalScrollBar().maximum() > 0
    assert form.geometry().bottom() < buttons.geometry().top()
    assert dialog.rect().contains(buttons.geometry())
    buttons.button(W.QDialogButtonBox.StandardButton.Cancel).click()
    assert not dialog.isVisible() and applied == []
    assert config.read_bytes() == before


def test_apply_appearance_saves_and_rebuilds_on_the_same_tab(window, config):
    window.show()
    window.tabs.setCurrentIndex(2)
    window.show_appearance()
    dialog = window.appearance_dialog
    dialog.theme.buttons["light"].click()
    dialog.accent.swatches["violet"].click()
    dialog.apply_button.click()
    QTest.qWait(20)
    rebuilt = shell.CURRENT["window"]
    assert rebuilt is not None and rebuilt is not window
    assert rebuilt.tabs.currentIndex() == 2
    assert design.COL["accent"] == resolve_colors("light", "violet")["accent"]
    assert tomllib.loads(config.read_text())["ui"]["appearance_accent"] == "violet"


def test_a_failed_save_keeps_the_window_and_theme(window, config, monkeypatch):
    warnings = []
    monkeypatch.setattr(
        W.QMessageBox, "warning", lambda *args: warnings.append(args[2])
    )
    config.write_text("not toml [")
    window.apply_appearance(AppearanceSettings(theme="light"))
    assert shell.CURRENT["window"] is window
    assert design.MODE["current"] == "dark"
    assert "Could not save" in warnings[0]


def test_startup_checks_run_against_the_live_window(window, monkeypatch):
    calls = []
    monkeypatch.setattr(shell, "run_startup_checks", lambda **kwargs: calls.append(kwargs))
    shell.startup_checks(window)
    assert calls[0]["parent"] is window
    shell.startup_checks(None)
    assert len(calls) == 1


def test_library_reports_to_the_window_status(window):
    window.show()
    window.library_tab.library.status_changed.emit(
        {"running": "Playing Portal 2", "detail": "Balanced · via Steam"}
    )
    assert window.status_sources["library"]["running"] == "Playing Portal 2"
    assert "Playing Portal 2" in window.status_running.full_text()
    window.library_tab.library.status_changed.emit(None)
    assert window.status_sources["library"] is None


def test_refresh_pages_reloads_profiles_and_library(window, config, offline_profiles, monkeypatch):
    before = config.read_bytes()
    reads, refreshed = [], []
    monkeypatch.setattr(offline_profiles, "read_auto_uv_profile_summaries", lambda: reads.append(1) or [])
    monkeypatch.setattr(window.library_tab, "refresh", lambda: refreshed.append(True))
    window.refresh_pages()
    assert reads == [1] and refreshed == [True]
    assert config.read_bytes() == before


def test_appearance_waits_for_a_running_action(window, config):
    """A rebuild deletes the pages, so it never runs under an Apply,
    verification or scan; it happens once they finish."""
    window.show()
    running = [True]
    window.busy_checks.append(lambda: running[0])
    window.apply_appearance(AppearanceSettings(theme="light"))
    assert shell.CURRENT["window"] is window
    assert window.status_running.full_text() == "Appearance saved"
    assert tomllib.loads(config.read_text())["ui"]["appearance_theme"] == "light"
    running[0] = False
    QTest.qWait(1200)
    assert shell.CURRENT["window"] is not window
    assert design.MODE["current"] == "light"


def test_pages_are_wired_together(window, monkeypatch):
    games, summaries = [], []
    monkeypatch.setattr(
        window.library_tab.library, "set_profile_summaries", summaries.append
    )
    monkeypatch.setattr(window.overlay_page.panel, "set_game", games.append)
    window.library_tab.library.selected_game_changed.emit("game")
    window.profiles_tab.page.adaptive_tiers_changed.emit(["Balanced"])
    assert games == ["game"]
    assert summaries == [None]


def test_profile_verification_runs_on_the_auto_uv_page(window, monkeypatch):
    page, scan = window.profiles_tab.page, window.auto_uv_page
    profile = {"profile_id": "bal", "candidate_id": "c1"}
    monkeypatch.setattr(page, "profile", lambda pid: profile if pid == "bal" else None)
    started = []
    monkeypatch.setattr(
        scan, "start_profile_verification", lambda p, **kw: started.append((p, kw)) or True
    )
    page.verify_requested.emit("bal", "Balanced", {"gpu_index": 1}, 5)
    page.verify_requested.emit("gone", "Gone", {"gpu_index": 1}, 5)
    assert started == [
        (profile, {"label": "Balanced", "duration_s": 300, "gpu_index": 1})
    ]
    finished = []
    monkeypatch.setattr(
        page.source, "finish_verification", lambda *a: finished.append(a)
    )
    scan.profile_verified.emit("bal", False, True)
    assert finished and finished[-1][0] == "bal" and finished[-1][2] is False
    assert "stopped" in page.notice[0]


def test_scan_and_profiles_lock_each_other(window):
    tab, scan = window.profiles_tab, window.auto_uv_page
    scan.busy_changed.emit(True)
    assert tab.page.busy()
    scan.busy_changed.emit(False)
    assert not tab.page.busy()
    tab.page.status_changed.emit({"running": "Applying", "busy": True})
    assert scan.other_busy and not scan.export_button.isEnabled()
    tab.page.status_changed.emit({"running": "Idle"})
    assert not scan.other_busy and scan.export_button.isEnabled()


@pytest.mark.parametrize("silent_fan", [False, True])
def test_a_completed_scan_applies_its_profile(window, monkeypatch, silent_fan):
    page, scan = window.profiles_tab.page, window.auto_uv_page
    calls = []
    monkeypatch.setattr(window, "profiles_changed", lambda: calls.append("reload"))
    page.profiles = [
        {"profile_id": "old", "candidate_id": "c0"},
        {"profile_id": "new", "candidate_id": "c1"},
    ]
    page.target = Target((GpuTarget(index=0, uuid="GPU-test", name="RTX"),), "GPU-test")
    def set_target(index, **_):
        calls.append(("gpu", index))
        return True
    monkeypatch.setattr(page, "set_target_gpu", set_target)
    monkeypatch.setattr(page, "show_new_profile", lambda pid: calls.append(("show", pid)))
    monkeypatch.setattr(page, "silent_fan_enabled", lambda: False)
    monkeypatch.setattr(page, "set_silent_fan", lambda on: calls.append(("fan", on)))
    monkeypatch.setattr(page, "apply_profile", lambda pid: calls.append(("apply", pid)))
    scan.scan_completed.emit(
        {"outcome": "complete", "candidate_id": "c1", "gpu_index": 0, "silent_fan": silent_fan}
    )
    assert ("apply", "new") not in calls  # after the scan process releases
    QTest.qWait(0)
    expected = ["reload", ("gpu", 0), ("show", "new")]
    expected += [("fan", True)] if silent_fan else []
    assert calls == [*expected, ("apply", "new")]


def test_a_saved_scan_profile_is_shown_and_reloads_the_library_gate(window, monkeypatch):
    page, scan = window.profiles_tab.page, window.auto_uv_page
    summaries, shown = [], []
    monkeypatch.setattr(window.library_tab.library, "set_profile_summaries", summaries.append)
    monkeypatch.setattr(window.profiles_tab.source, "refresh", lambda: None)
    monkeypatch.setattr(page, "reload", lambda: None)
    page.profiles = [{"profile_id": "p1", "candidate_id": "c9"}]
    page.target = Target((GpuTarget(index=0, uuid="GPU-test", name="RTX"),), "GPU-test")
    monkeypatch.setattr(page, "set_target_gpu", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(page, "show_new_profile", shown.append)
    scan.profile_saved.emit({"candidate_id": "c9", "gpu_index": 0})
    assert shown == ["p1"] and summaries == [None]
    scan.scan_finished.emit({"outcome": "aborted"})
    assert summaries == [None, None]


def test_scan_completion_matches_archive_on_the_scanned_gpu(window, monkeypatch, offline_profiles):
    from ui.features.tuning.gpu_selection import GpuChoice

    nv, amd = "GPU-rtx", "AMD-radeon"
    cards = [GpuChoice(0, "RTX", uuid=nv), GpuChoice(0, "Radeon", uuid=amd)]
    rows = [
        {"profile_id": pid, "candidate_id": "same", "gpu_identity": {"uuid": owner}}
        for pid, owner in [("rtx-1", nv), ("radeon-1", amd), ("radeon-2", amd)]
    ]
    monkeypatch.setattr(offline_profiles, "detected_gpu_choices", lambda: cards)
    monkeypatch.setattr(offline_profiles, "read_auto_uv_profile_summaries", lambda: rows)
    page = window.profiles_tab.page
    applied = []
    monkeypatch.setattr(page, "apply_profile", lambda pid: applied.append((page.target.uuid, pid)))

    def complete(**fields):
        window.apply_scan_profile({"gpu_index": 0, "candidate_id": "same", **fields})
        W.QApplication.processEvents()

    complete(gpu_uuid=amd, profile_id="radeon-2")
    assert applied == [(amd, "radeon-2")]
    assert {p["profile_id"] for p in page.visible()} == {"radeon-1", "radeon-2"}
    complete(gpu_uuid=amd, profile_id="rtx-1")
    complete(gpu_uuid=amd, profile_id="deleted")
    complete()
    cards.pop()  # USB/eGPU removal before the queued completion.
    complete(gpu_uuid=amd, profile_id="radeon-2")
    assert applied == [(amd, "radeon-2")]
    complete()  # An older NVIDIA worker on a single GPU.
    assert applied[-1] == (nv, "rtx-1")


def test_one_import_afterburner_action_lands_on_profiles(window, monkeypatch):
    layout = window.header_layout
    texts = [
        layout.itemAt(i).widget().text()
        for i in range(layout.count())
        if isinstance(layout.itemAt(i).widget(), W.QPushButton)
    ]
    assert texts.count("Import Afterburner") == 1
    assert texts[texts.index("Import Afterburner") + 1] == "Export LACT"
    page = window.profiles_tab.page
    chosen = []
    monkeypatch.setattr(page.dialogs, "afterburner_entry", chosen.append)
    window.tabs.setCurrentIndex(shell.LIBRARY_TAB)
    window.auto_uv_page.import_button.click()
    assert chosen == [page] and window.tabs.currentIndex() == 1
    assert window.status_sources["profiles"] == page.status()


def test_header_lact_exports_one_verified_profile_without_changing_selection(
    window, offline_profiles, monkeypatch, tmp_path,
):
    page = window.profiles_tab.page
    profiles = [
        {"profile_id": pid, "final_verified": pid != "draft"}
        for pid in ("perf", "eff", "draft")
    ]
    monkeypatch.setattr(offline_profiles, "read_auto_uv_profile_summaries", lambda: profiles)
    page.source.refresh()
    page.reload()
    page.select_profiles(["eff"])
    window.tabs.setCurrentIndex(shell.LIBRARY_TAB)
    monkeypatch.setattr(page.source, "lact_directories", lambda: [str(tmp_path)])
    writes = []

    def export(pid, directory, *, include_fan_curve):
        writes.append((pid, directory, include_fan_curve))
        return LactExport(path=str(tmp_path / "config.yaml"))

    def choose(dialog):
        picker, folder = dialog.findChildren(W.QComboBox)
        assert not picker.isEditable() and picker.currentData() == "eff"
        assert {picker.itemData(i) for i in range(picker.count())} == {"perf", "eff"}
        picker.setCurrentIndex(picker.findData("perf"))
        button = next(b for b in dialog.findChildren(W.QPushButton) if b.text() == "Export")
        folder.setEditText("  ")
        assert not button.isEnabled()
        folder.setEditText(str(tmp_path))
        assert button.isEnabled()
        return result

    monkeypatch.setattr(page.source, "export_lact", export)
    monkeypatch.setattr(page.dialogs, "lact_result", lambda *args: None)
    monkeypatch.setattr(W.QDialog, "exec", choose)
    action = window.auto_uv_page.export_button
    result = W.QDialog.DialogCode.Rejected
    action.click()
    assert not writes
    result = W.QDialog.DialogCode.Accepted
    action.click()
    assert writes == [("perf", str(tmp_path), page.silent_fan)]
    assert page.selected_ids() == ["eff"] and window.tabs.currentIndex() == shell.LIBRARY_TAB


def test_lact_requires_a_verified_profile(window, monkeypatch):
    page = window.profiles_tab.page
    messages = []
    monkeypatch.setattr(page.dialogs, "info", lambda _, title, text: messages.append(text))
    window.auto_uv_page.export_button.click()
    assert messages == ["Verify a saved profile in Profiles before exporting."]


def test_running_tier_label_follows_what_runs():
    from ui.features.profiles.profile_model import (
        STOCK,
        RuntimeState,
        running_tier_label,
    )

    profiles = [{"profile_id": "p1", "profile_tier": "performance"}]
    winners = {"performance": "p1"}
    assert running_tier_label(RuntimeState(), profiles, winners) == "Default"
    assert running_tier_label(RuntimeState(running_selector=STOCK), profiles, winners) == "Default"
    adaptive = RuntimeState(running_selector="x", running_adaptive=True, live_tier="Balanced")
    assert running_tier_label(adaptive, profiles, winners) == "Balanced"
    assert running_tier_label(RuntimeState(running_selector="gone"), profiles, winners) == "Custom"


def test_overlay_preview_shows_the_running_tier(window, monkeypatch):
    panel, page = window.overlay_page.panel, window.profiles_tab.page
    monkeypatch.setattr(page, "running_tier", lambda: "Balanced")
    page.status_changed.emit({"running": "Running Balanced"})
    assert panel.running_tier == "Balanced"
    monkeypatch.setattr(page, "running_tier", lambda: "Default")
    window.tabs.setCurrentIndex(shell.OVERLAY_PAGE)
    assert panel.running_tier == "Default"


def test_scan_keeps_the_silent_fan_choice_profiles_shows(window):
    page, scan = window.profiles_tab.page, window.auto_uv_page
    page.silent_fan = True
    assert scan.silent_fan_checked() is True
    page.silent_fan = False
    assert scan.silent_fan_checked() is False


def test_a_refused_verification_is_reported_back_to_profiles(window, monkeypatch):
    page, scan = window.profiles_tab.page, window.auto_uv_page
    monkeypatch.setattr(page, "profile", lambda pid: {"profile_id": pid})
    monkeypatch.setattr(scan, "start_profile_verification", lambda *a, **k: False)
    finished = []
    monkeypatch.setattr(page.source, "finish_verification", lambda *a: finished.append(a))
    page._verify_gpus["bal"] = "GPU-1"
    page.verify_requested.emit("bal", "Balanced", {"gpu_index": 0}, 5)
    assert "bal" not in page._verify_gpus and finished[-1][0] == "bal"
    assert "stopped" in page.notice[0]
