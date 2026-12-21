"""Startup checks for the temporary daemons used by socket integration tests."""

from __future__ import annotations

import socket
import subprocess
import time
from pathlib import Path


def wait_for_daemon_socket(
    proc: subprocess.Popen[bytes], socket_path: Path, log_path: Path
) -> None:
    # The socket path exists between bind() and listen(). Connect without
    # sending a request so the first real RPC is still made by the test.
    deadline = time.monotonic() + 5.0
    while proc.poll() is None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.connect(str(socket_path))
            return
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"daemon socket was not ready: {socket_path}"
                ) from exc
            time.sleep(0.02)

    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = "<no log>"
    raise AssertionError(f"daemon exited early (rc={proc.returncode}):\n{log_text}")
