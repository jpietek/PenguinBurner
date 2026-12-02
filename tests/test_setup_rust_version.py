"""The wheel build explains an old Rust toolchain before cargo's own error."""

import ast
import re
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def cargo_too_old(tmp_path):
    tree = ast.parse(Path("setup.py").read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_cargo_too_old"
    )
    manifest = tmp_path / "Cargo.toml"
    manifest.write_text('[package]\nname = "burnerd"\nrust-version = "1.82"\n')
    namespace = {"re": re, "subprocess": subprocess, "DAEMON_MANIFEST": manifest}
    exec(compile(ast.Module([function], []), "setup.py", "exec"), namespace)  # noqa: S102
    return namespace["_cargo_too_old"]


@pytest.mark.parametrize(
    ("version", "too_old"),
    [("cargo 1.75.0 (1d8b05cdd 2023-11-20)", True), ("cargo 1.86.0 (adf9b6ad1 2025-02-28)", False)],
)
def test_old_cargo_is_explained_before_the_daemon_build(cargo_too_old, monkeypatch, version, too_old):
    monkeypatch.setattr(
        subprocess, "run", lambda command, **_kw: subprocess.CompletedProcess(command, 0, version, "")
    )
    message = cargo_too_old("cargo")
    if too_old:
        assert "Rust 1.82 or newer" in message and "rustup" in message
    else:
        assert message is None
