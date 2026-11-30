"""Tie an experimental stability workload to the process holding its GPU lease."""

import ctypes
import os
import signal
import sys
from pathlib import Path


def follow_parent(expected_pid: int) -> None:
    # PR_SET_PDEATHSIG; check after arming to cover a caller that died during startup.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "Unable to tie workload lifetime to the scan")
    if os.getppid() != expected_pid:
        raise RuntimeError("The parent scan has already exited")


def guarded_command(command: list[str]) -> list[str]:
    return [sys.executable, str(Path(__file__).resolve()), str(os.getpid()), *command]


if __name__ == "__main__":
    follow_parent(int(sys.argv[1]))
    os.execvp(sys.argv[2], sys.argv[2:])
