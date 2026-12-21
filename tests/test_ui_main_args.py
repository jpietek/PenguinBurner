"""ui/main.py launch-option parsing (pure)."""

from __future__ import annotations

import pytest

from ui.main import parse_gui_args, parse_gui_launch_options


@pytest.mark.parametrize(
    ("args", "gpu_index", "qt_args"),
    [
        (["--gpu-index", "2", "--style", "Fusion"], 2, ["--style", "Fusion"]),
        (["--index=3"], 3, []),
        (["--auto-uv-tail-rise-bins=5", "--style", "Fusion"], None, ["--auto-uv-tail-rise-bins=5", "--style", "Fusion"]),
    ],
)
def test_gui_consumes_gpu_selection_and_passes_other_options_to_qt(args, gpu_index, qt_args):
    options = parse_gui_launch_options(["pburn-ui", *args])
    assert options.gpu_index == gpu_index
    assert options.qt_argv == ["pburn-ui", *qt_args]


def test_parse_gui_launch_options_empty_argv_defaults() -> None:
    opts = parse_gui_launch_options([])
    assert opts.qt_argv == ["penguin-burner-ui"]
    assert opts.gpu_index is None


def test_parse_gui_launch_options_rejects_bad_values() -> None:
    with pytest.raises(ValueError):
        parse_gui_launch_options(["pburn", "--gpu-index", "x"])
    with pytest.raises(ValueError):
        parse_gui_launch_options(["pburn", "--gpu-index"])


def test_parse_gui_args_returns_qt_argv() -> None:
    assert parse_gui_args(["pburn", "--new-ui", "--gpu-index", "1", "--style", "Fusion"]) == [
        "pburn",
        "--style", "Fusion",
    ]
