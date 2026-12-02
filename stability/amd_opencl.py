"""One-shot OpenCL worker with CPU-checked output for the selected Radeon.

The integer kernel is adapted from Eugene Flanagin's Tux Burner v0.99
OpenCL port of PenguinBurner's CUDA workload (GPL-3.0-or-later).
"""

from __future__ import annotations

import argparse
import ctypes as c
import ctypes.util
import os
import re
import subprocess
import sys
import time
from array import array
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from stability.cuda_bruteforce import _cpu_reference
from stability.process_lifetime import follow_parent

_ROUNDS = 1024
_LANES = 64
_ITEMS = 256 * 1024
_MISMATCH = 3
_LOAD_FAILURE = 4
_KERNEL = b"""
__kernel void verify(__global uint *output, uint seed, uint rounds) {
    size_t id = get_global_id(0);
    uint i = (uint)(id % 64);
    uint x = seed ^ i;
    uint y = i * 17u + ~seed;
    for (uint r = 0; r < rounds; r++) {
        x = x * 1664525u + 1013904223u + y;
        y = (y ^ (x >> 13)) * 22695477u + 1u;
        x ^= y << 7;
        y ^= x >> 17;
    }
    output[id] = x ^ y;
}
"""


def normalize_pci_bdf(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[01][0-9a-fA-F]\.[0-7]", value):
        raise ValueError(f"Expected a full PCI address (dddd:bb:dd.f), got {value!r}")
    return value.lower()


def _check(code: int, operation: str) -> None:
    if code:
        raise RuntimeError(f"OpenCL {operation} failed (status {code})")


class AmdWorkloadInterrupted(RuntimeError):
    """The stress process hung, crashed or lost the device during a dispatch."""


OPENCL_HINT = (
    "Install an OpenCL loader with Mesa Rusticl (Fedora: mesa-libOpenCL, Arch: opencl-mesa, "
    "Ubuntu: mesa-opencl-icd) or AMD's ROCm OpenCL. PenguinBurner enables Rusticl for radeonsi itself."
)


def _loader():
    try:
        lib = c.CDLL(ctypes.util.find_library("OpenCL") or "libOpenCL.so.1")
    except OSError as exc:
        raise RuntimeError(f"No OpenCL loader ({exc}). {OPENCL_HINT}") from exc
    ptr, uint, size, flags = c.c_void_p, c.c_uint, c.c_size_t, c.c_uint64
    signatures = {
        "clGetPlatformIDs": (c.c_int, [uint, ptr, ptr]),
        "clGetDeviceIDs": (c.c_int, [ptr, flags, uint, ptr, ptr]),
        "clGetDeviceInfo": (c.c_int, [ptr, uint, size, ptr, ptr]),
        "clCreateContext": (ptr, [ptr, uint, ptr, ptr, ptr, ptr]),
        "clCreateCommandQueue": (ptr, [ptr, ptr, flags, ptr]),
        "clCreateProgramWithSource": (ptr, [ptr, uint, ptr, ptr, ptr]),
        "clBuildProgram": (c.c_int, [ptr, uint, ptr, c.c_char_p, ptr, ptr]),
        "clCreateKernel": (ptr, [ptr, c.c_char_p, ptr]),
        "clCreateBuffer": (ptr, [ptr, flags, size, ptr, ptr]),
        "clSetKernelArg": (c.c_int, [ptr, uint, size, ptr]),
        "clEnqueueNDRangeKernel": (c.c_int, [ptr, ptr, uint, ptr, ptr, ptr, uint, ptr, ptr]),
        "clEnqueueReadBuffer": (c.c_int, [ptr, ptr, uint, size, size, ptr, uint, ptr, ptr]),
    }
    for kind in ("Context", "CommandQueue", "Program", "Kernel", "MemObject"):
        signatures["clRelease" + kind] = (c.c_int, [ptr])
    for name, (result, args) in signatures.items():
        call = getattr(lib, name)
        call.restype = result
        call.argtypes = args
    return lib


def _ids(call, *args):
    count = c.c_uint()
    rc = call(*args, 0, None, c.byref(count))
    if rc in (-1, -1001):  # CL_DEVICE_NOT_FOUND, CL_PLATFORM_NOT_FOUND_KHR
        return ()
    _check(rc, call.__name__)
    if not count.value:
        return ()
    ids = (c.c_void_p * count.value)()
    _check(call(*args, count.value, ids, None), call.__name__)
    return tuple(ids)


def _pci_bdf(lib, device, sysfs: Path) -> str | None:
    loc = (c.c_uint * 4)()
    if lib.clGetDeviceInfo(device, 0x410F, c.sizeof(loc), loc, None) == 0:  # cl_khr_pci_bus_info
        return f"{loc[0]:04x}:{loc[1]:02x}:{loc[2]:02x}.{loc[3]:x}"
    # CL_DEVICE_TOPOLOGY_AMD omits the PCI domain. Resolve only a unique B:D.F.
    topology = (c.c_ubyte * 24)()
    if lib.clGetDeviceInfo(device, 0x4037, c.sizeof(topology), topology, None) != 0:
        return None
    if int.from_bytes(bytes(topology[:4]), sys.byteorder) != 1:
        return None
    bus, slot, function = topology[21:24]
    matches = list(sysfs.glob(f"????:{bus:02x}:{slot:02x}.{function:x}"))
    return matches[0].name if len(matches) == 1 else None


def _select_device(lib, pci_bdf: str):
    for platform in _ids(lib.clGetPlatformIDs):
        for device in _ids(lib.clGetDeviceIDs, platform, 1 << 2):  # CL_DEVICE_TYPE_GPU
            vendor = c.c_uint()
            _check(lib.clGetDeviceInfo(device, 0x1001, c.sizeof(vendor), c.byref(vendor), None), "vendor ID")
            if vendor.value == 0x1002 and _pci_bdf(lib, device, Path("/sys/bus/pci/devices")) == pci_bdf:
                return device
    raise RuntimeError(f"No AMD OpenCL GPU matches PCI {pci_bdf}. {OPENCL_HINT}")


def _expected(seed: int) -> bytes:
    values = array("I")
    for i in range(_LANES):
        x, y = _cpu_reference(i, _ROUNDS, seed, 0xFFFFFFFF ^ seed)
        values.append(x ^ y)
    return values.tobytes() * (_ITEMS // _LANES)


def _device_text(lib, device, key: int) -> str:
    buf = c.create_string_buffer(512)
    if lib.clGetDeviceInfo(device, key, len(buf), buf, None):
        return "unavailable"
    return " ".join(buf.value.decode("utf-8", "replace").split())[:160]


def _exercise(pci_bdf: str, seconds: int, diagnostics: bool = False) -> bool:
    lib = _loader()
    device = _select_device(lib, normalize_pci_bdf(pci_bdf))
    if diagnostics:
        name = _device_text(lib, device, 0x102B)  # CL_DEVICE_NAME
        driver = _device_text(lib, device, 0x102D)  # CL_DRIVER_VERSION
        print(f"OpenCL PCI {pci_bdf}: device {name}, driver {driver}", flush=True)
    devices = (c.c_void_p * 1)(device)
    with ExitStack() as resources:
        def create(operation, release, *args):
            error = c.c_int()
            handle = operation(*args, c.byref(error))
            _check(error.value, operation.__name__)
            resources.callback(release, handle)
            return handle

        ctx = create(lib.clCreateContext, lib.clReleaseContext, None, 1, devices, None, None)
        queue = create(lib.clCreateCommandQueue, lib.clReleaseCommandQueue, ctx, device, 0)
        sources = (c.c_char_p * 1)(_KERNEL)
        prog = create(lib.clCreateProgramWithSource, lib.clReleaseProgram, ctx, 1, sources, None)
        _check(lib.clBuildProgram(prog, 1, devices, None, None, None), "kernel build")
        kernel = create(lib.clCreateKernel, lib.clReleaseKernel, prog, b"verify")
        out_size = _ITEMS * c.sizeof(c.c_uint32)
        output = create(lib.clCreateBuffer, lib.clReleaseMemObject, ctx, 1 << 1, out_size, None)
        buf = c.create_string_buffer(out_size)
        for index, arg in ((0, c.c_void_p(output)), (2, c.c_uint(_ROUNDS))):
            _check(lib.clSetKernelArg(kernel, index, c.sizeof(arg), c.byref(arg)), "kernel argument")
        vectors = [(seed, _expected(seed)) for seed in (0x13579BDF, 0x2468ACE1)]
        started = time.monotonic()
        launches = 0
        while True:
            seed, expected = vectors[launches % len(vectors)]
            seed_arg = c.c_uint(seed)
            _check(lib.clSetKernelArg(kernel, 1, c.sizeof(seed_arg), c.byref(seed_arg)), "seed")
            # Start at reduced occupancy, then verify the full allocation on each dispatch.
            items = _ITEMS >> max(0, 3 - launches)
            work = c.c_size_t(items)
            size = items * c.sizeof(c.c_uint32)
            try:
                _check(lib.clEnqueueNDRangeKernel(queue, kernel, 1, None, c.byref(work), None, 0, None, None), "launch")
                _check(lib.clEnqueueReadBuffer(queue, output, 1, 0, size, buf, 0, None, None), "read output")
            except RuntimeError as exc:
                raise AmdWorkloadInterrupted(str(exc)) from exc
            if buf[:size] != expected[:size]:
                if diagnostics:
                    print(f"OpenCL PCI {pci_bdf}: CPU reference mismatch on dispatch {launches + 1}", flush=True)
                return False
            launches += 1
            elapsed = time.monotonic() - started
            if elapsed >= seconds and (seconds == 0 or launches >= 4):
                if diagnostics:
                    print(f"OpenCL PCI {pci_bdf}: {launches} CPU-verified dispatches in {elapsed:.2f}s", flush=True)
                return True


def _report_worker(log: Callable[[str], None] | None, output: str | bytes | None, bdf: str) -> None:
    if log is None or not output:
        return
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    for line in output.splitlines():
        if line.startswith(f"OpenCL PCI {bdf}:"):
            log(line)


def check_amd_opencl(pci_bdf: str, seconds: int, *, log: Callable[[str], None] | None = None) -> bool:
    """Run in a disposable process so a stalled ICD cannot block restoration."""
    normalize_pci_bdf(pci_bdf)
    if seconds < 0:
        raise ValueError("OpenCL duration cannot be negative")
    command = [sys.executable, "-m", __name__, pci_bdf, str(seconds), "--parent-pid", str(os.getpid())]
    if log is not None:
        command.append("--diagnostics")
    env = os.environ.copy()
    # Mesa ships Rusticl disabled for radeonsi unless asked; a user's own choice wins.
    env.setdefault("RUSTICL_ENABLE", "radeonsi")
    try:
        result = subprocess.run(
            command,
            text=True, capture_output=True, timeout=seconds + 30, check=False, env=env,
        )
    except subprocess.TimeoutExpired as exc:
        _report_worker(log, exc.stdout, pci_bdf)
        raise AmdWorkloadInterrupted(f"OpenCL did not respond on {pci_bdf} within {seconds + 30}s") from exc
    _report_worker(log, result.stdout, pci_bdf)
    if result.returncode == _MISMATCH:
        return False
    if result.returncode == _LOAD_FAILURE or result.returncode < 0:
        raise AmdWorkloadInterrupted(result.stderr.strip() or f"OpenCL worker exited with {result.returncode}")
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"OpenCL worker exited with {result.returncode}")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pci_bdf", type=normalize_pci_bdf)
    parser.add_argument("seconds", type=int)
    parser.add_argument("--parent-pid", type=int)
    parser.add_argument("--diagnostics", action="store_true")
    args = parser.parse_args()
    if args.seconds < 0:
        parser.error("OpenCL duration cannot be negative")
    try:
        if args.parent_pid is not None:
            follow_parent(args.parent_pid)
        passed = _exercise(args.pci_bdf, args.seconds, diagnostics=args.diagnostics)
    except AmdWorkloadInterrupted as exc:
        print(exc, file=sys.stderr)
        sys.exit(_LOAD_FAILURE)
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(str(exc))
    sys.exit(0 if passed else _MISMATCH)
