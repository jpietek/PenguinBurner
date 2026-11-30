"""Perf Profile navigation, chart and keyboard interaction over recorded ring files."""

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from frame_history_files import write_ring
from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W
from PySide6.QtTest import QTest

from ui.components.perf_entry import (
    PERF_CAPTURE_OFF,
    PERF_UNAVAILABLE,
    PerfEntryButton,
)
from ui.components.perf_fingerprint import perf_profile_axes
from ui.components.perf_profile_plot import (
    LIVE_CAPTION,
    LIVE_REFRESH_MS,
    OVERVIEW_CAPTION,
    REFRESH_MS,
    densify_frametimes,
    frametime_ceiling,
    hitch_points,
    live_tail,
    y_tick_step,
)
from ui.design.style import install_theme
from ui.features.library.perf_profile_page import (
    EMPTY_HINT,
    PerfProfilePage,
    capture_off_text,
    column_mode,
    no_recording_text,
)
from ui.features.library.perf_source import RuntimePerfSource
from ui.qt import apply_dark_palette

CYBERPUNK, TLOU2, TLOU1 = (
    "steam:1091500",
    "steam:2531310",
    "steam:1888930",
)
# The offscreen platform reports what it cannot do; that is not our widget.
PLATFORM_NOISE = ("This plugin does not support",)


@pytest.fixture(scope="module")
def app():
    instance = W.QApplication.instance() or W.QApplication([])
    apply_dark_palette(instance, G)
    install_theme(instance)
    return instance


@pytest.fixture
def qt_messages():
    messages = []

    def handler(_mode, _context, message):
        if not message.startswith(PLATFORM_NOISE):
            messages.append(message)

    previous = C.qInstallMessageHandler(handler)
    yield messages
    C.qInstallMessageHandler(previous)


LIVE_KEY = "heroic:control"
GAME_NAMES = {CYBERPUNK: "Cyberpunk", TLOU2: "Part II", TLOU1: "Part I", LIVE_KEY: "Control", "lutris:27": "Shadows"}


@pytest.fixture
def source(tmp_path):
    games = {
        key: SimpleNamespace(name=name, detail=SimpleNamespace(setting=SimpleNamespace(telemetry=key != TLOU1)))
        for key, name in GAME_NAMES.items()
    }
    archive, live = tmp_path / "archive", tmp_path / "live"
    write_ring(archive, CYBERPUNK)
    write_ring(archive, TLOU2, minutes=3, latency_ms=0)
    write_ring(live, LIVE_KEY, minutes=1, live_pid=42)
    return RuntimePerfSource(games.get, env={
        "PENGUIN_BURNER_FRAME_HISTORY_DIR": str(live),
        "PENGUIN_BURNER_FRAME_HISTORY_SYSTEM_DIR": str(archive),
    })


def test_densify_column_sizes():
    # 30 min at 144 fps: 864 frames a column, 300 columns, newest at x = 0.
    xs, *_ = densify_frametimes((1000 / 144,) * (30 * 60 * 144))
    assert len(xs) == 300
    assert xs[-1] == pytest.approx(0.0)
    # 5 min at 60 fps hits the 200-frame floor: 90 columns.
    assert len(densify_frametimes((1000 / 60,) * (5 * 60 * 60))[0]) == 90
    assert len(densify_frametimes((10.0,) * 50)[0]) == 1
    assert densify_frametimes(()) == ((), (), (), ())


def test_hitch_rule_uses_the_column_median():
    xs = (-3.0, -2.0, -1.0, 0.0)
    medians = (16.7, 10.0, 33.4, 33.4)
    maxes = (18.0, 45.0, 40.0, 90.0)
    # A 60 fps cap or a steady 30 fps game is not a hitch.
    assert hitch_points(xs, medians, maxes) == ((-2.0, 0.0), (45.0, 90.0))


def test_live_tail_window_edge():
    xs, values = live_tail((10.0,) * 2000, 10_000.0)
    assert len(values) in (1000, 1001)
    assert xs[-1] == pytest.approx(-0.01)
    # One frame longer than the window is still shown.
    assert live_tail((250.0,), 100.0) == ((-0.25,), (250.0,))


def test_ceiling_and_ticks():
    assert frametime_ceiling(11.5, 16.8) == 35.0
    assert frametime_ceiling(6.4, 8.0) == 20.0
    assert [y_tick_step(c) for c in (20, 25, 35, 50, 60)] == [5, 5, 10, 10, 20]


def _page(app, source, width=1350, height=900):
    page = PerfProfilePage(source, on_back=lambda: None)
    page.resize(width, height)
    page.show()
    QTest.qWait(20)
    return page


def test_page_shows_recorded_empty_and_capture_off_states(app, source, qt_messages):
    page = _page(app, source)
    try:
        for key in [*GAME_NAMES, ""]:
            page.show_game(key)
            page.figure.set_live(True)
            page.figure.set_live(False)
            QTest.qWait(5)
            recording = source.record(key) if key else None
            if not key:
                assert page.state == "nogame" and page.message.text() == EMPTY_HINT
            elif recording is None and not source.capture_enabled(key):
                assert page.state == "captureoff"
                assert page.message.text() == capture_off_text(GAME_NAMES[key])
            elif recording is None:
                assert page.state == "norecord"
                assert page.message.text() == no_recording_text(GAME_NAMES[key])
            else:
                assert page.state == "detail"
                assert page.title.text() == GAME_NAMES[key]
        assert qt_messages == []
    finally:
        page.close()


def test_overview_figure_and_cards(app, source):
    page = _page(app, source)
    try:
        page.show_game(CYBERPUNK)
        figure = page.figure
        assert figure.mode == "overview"
        assert figure.legend.caption.startswith(OVERVIEW_CAPTION) and "clipped" in figure.legend.caption
        assert figure.hitch_count > 5
        assert page.tier_chip.text() == "Balanced"
        assert "22 ms" in page.latency_row.value.text() and page.latency_row.isVisible()
        assert page.fingerprint.axes is not None and page.dot_key.isVisible()
        assert "Power draw: 214 W" in page.fingerprint.toolTip()
        # An archived ring under 5 minutes keeps the dashed outline.
        page.show_game(TLOU2)
        assert page.fingerprint.axes is None
        assert page.fingerprint.toolTip() == "Warming up · 3 of 5 min captured"
        assert not page.latency_row.isVisible()
        # A live ring draws its fingerprint early.
        page.show_game(LIVE_KEY)
        assert page.fingerprint.axes is not None
        assert "● REC" in page.meta.text()
    finally:
        page.close()


def test_live_mode_window_and_cadence(app, source, tmp_path):
    page = _page(app, source)
    try:
        page.show_game(LIVE_KEY)
        assert page.timer.isActive() and page.timer.interval() == REFRESH_MS
        assert not page.figure.window_combo.isVisible()
        page.figure.live_switch.click()
        assert page.figure.mode == "live" and page.figure.legend.caption.startswith(
            LIVE_CAPTION
        )
        assert page.figure.window_combo.isVisible()
        assert page.timer.interval() == LIVE_REFRESH_MS
        frames = len(page.recording.frametimes_ms) if page.recording else 0
        write_ring(tmp_path / "live", LIVE_KEY, minutes=2, live_pid=42)
        page._tick()
        assert page.recording is not None and len(page.recording.frametimes_ms) > frames
        page.figure.set_window(60)
        assert page.figure.window_s == 60
        # An archived ring never gets the fast tick.
        page.show_game(CYBERPUNK)
        assert not page.figure.live
        page.figure.set_live(True)
        assert page.timer.interval() == REFRESH_MS
        page.hide()
        assert not page.timer.isActive()
    finally:
        page.close()


def test_probe_reads_values_by_keyboard(app, source):
    page = _page(app, source)
    try:
        page.show_game(CYBERPUNK)
        figure = page.figure
        figure._probe_key("end")
        assert figure.probe_text().startswith("0.0 min ago · median ")
        figure._probe_key("home")
        assert figure.probe_text() != ""
        figure._probe_key("escape")
        assert figure.probe_text() == ""
    finally:
        page.close()


def _position(grid, index) -> tuple[int, int, int, int]:
    """(row, column, row span, column span); PySide types it as object."""
    row, column, rows, columns = grid.getItemPosition(index)  # type: ignore[misc]
    return int(row), int(column), int(rows), int(columns)


def test_cards_reflow_three_two_one(app, source):
    assert [column_mode(w) for w in (1300, 960, 959, 720, 719)] == [3, 3, 2, 2, 1]
    page = _page(app, source)
    try:
        page.show_game(CYBERPUNK)
        grid = page.grid
        for width, expected in ((1300, (1, 1)), (800, (2, 1)), (600, (3, 1))):
            page.reflow(width)
            index = grid.indexOf(page.figure_card)
            row = _position(grid, index)[0]
            assert (row, grid.rowStretch(row)) == expected
        page.reflow(800)
        assert _position(grid, grid.indexOf(page.fingerprint_card))[2] == 2
    finally:
        page.close()


def test_back_runs_the_callback(app, source):
    calls = []
    page = PerfProfilePage(source, on_back=lambda: calls.append(1))
    page.show_game(CYBERPUNK)
    page.back_button.click()
    assert calls == [1]
    page.close()


def test_axes_bands(source):
    recording = source.record(CYBERPUNK)
    assert recording is not None and recording.summary is not None
    axes = perf_profile_axes(recording.summary, target_fps=60, power_limit_w=360)
    assert [a.caption for a in axes] == ["PWR ↓", "GPU", "FPS ↑", "LOW ↑", "CPU ↓"]
    assert [a.in_good_band for a in axes] == [True, None, True, True, True]
    assert axes[3].text == f"{recording.summary.low_1pct_fps:.0f} fps"
    from dataclasses import replace

    slow = replace(recording.summary, low_1pct_fps=30, median_present_fps=60)
    low = perf_profile_axes(slow, target_fps=60, power_limit_w=360)[3]
    assert (low.text, low.fraction, low.in_good_band) == ("30 fps", 0.5, False)


# ---------- Library entry ----------
def _focus(widget, reason):
    """Deliver focus with a reason; offscreen windows are never activated."""
    W.QApplication.sendEvent(widget, G.QFocusEvent(C.QEvent.Type.FocusOut, reason))
    W.QApplication.sendEvent(widget, G.QFocusEvent(C.QEvent.Type.FocusIn, reason))


def test_entry_button_states_peek_and_open(app, source):
    host = W.QWidget()
    layout = W.QVBoxLayout(host)
    button = PerfEntryButton(source)
    layout.addWidget(button)
    other = W.QPushButton("Play")
    layout.addWidget(other)
    host.show()
    opened = []
    button.open_requested.connect(opened.append)
    try:
        assert not button.isVisible()
        button.sync("lutris:dishonored")
        assert button.property("perfState") == "empty" and button.isEnabled()
        assert button.accessibleDescription() == PERF_UNAVAILABLE
        button.click()
        assert opened == []
        button.sync(TLOU1)
        assert button.accessibleDescription() == PERF_CAPTURE_OFF
        button.show_peek()
        assert (
            button.peek.isVisible() and button.peek.message.text() == PERF_CAPTURE_OFF
        )
        assert not button.peek.body.isVisible()
        button.hide_peek()

        button.sync(CYBERPUNK)
        assert button.property("perfState") == "ready"
        assert button.iconSize().width() == 16  # the chart glyph
        # Keyboard focus peeks; Esc closes it.
        _focus(button, C.Qt.FocusReason.TabFocusReason)
        assert button.peek.isVisible()
        assert button.peek.values["Median"].text().endswith("ms")
        assert button.peek.keys["Latency"].isVisibleTo(button.peek)
        QTest.keyClick(button, C.Qt.Key.Key_Escape)
        assert not button.peek.isVisible()
        # Focus restored after Back does not peek or ring.
        _focus(button, C.Qt.FocusReason.OtherFocusReason)
        assert not button.peek.isVisible() and button.property("keyboardFocus") is False
        button.click()
        assert opened == [CYBERPUNK]

        button.sync(TLOU2)
        button.show_peek()
        assert button.peek.message.text() == "Warming up · 3 of 5 min captured"
        assert not button.peek.keys["Latency"].isVisibleTo(button.peek)
        button.sync(LIVE_KEY)
        assert "Recording now." in button.accessibleDescription()
    finally:
        button.hide_peek()
        host.close()


def icon_image(button):
    return button.icon().pixmap(16, 16).toImage()


def test_the_icon_is_the_chart_glyph_in_accent_once_recorded(app, source):
    from ui.design.style import COL

    ready = PerfEntryButton(source)
    ready.sync(CYBERPUNK)
    empty = PerfEntryButton(source)
    empty.sync("lutris:27")
    assert ready.iconSize().width() == 16 and not ready.icon().isNull()
    ready_image, empty_image = icon_image(ready), icon_image(empty)
    assert ready_image != empty_image

    def tones(image):
        return {
            image.pixelColor(x, y).name()
            for x in range(image.width())
            for y in range(image.height())
            if image.pixelColor(x, y).alpha() == 255
        }

    assert COL["accent"].lower() in tones(ready_image)
    assert COL["accent"].lower() not in tones(empty_image)
