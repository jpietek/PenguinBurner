from stability import amd_preflight


def test_every_workload_problem_is_reported_in_one_pass(monkeypatch):
    def no_device(*_args, **_kwargs):
        raise RuntimeError("No AMD OpenCL GPU matches PCI 0000:03:00.0")

    monkeypatch.setattr(amd_preflight, "check_amd_opencl", no_device)
    monkeypatch.setattr(
        amd_preflight, "radeon_vulkan_check", lambda _pci: (False, "Vulkan: vulkaninfo failed")
    )
    monkeypatch.setattr(amd_preflight, "q2rtx_assets_ready", lambda: False)
    checks = amd_preflight.radeon_workload_checks("0000:03:00.0")
    assert [passed for passed, _ in checks] == [False, False, True]
    assert checks[0][1].startswith("OpenCL: No AMD OpenCL GPU")
    assert "downloads on first use" in checks[2][1]
