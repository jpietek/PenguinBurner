from stability import amd_preflight


def test_every_workload_problem_is_reported_in_one_pass(monkeypatch):
    def no_device(*_args, **_kwargs):
        raise RuntimeError("No AMD OpenCL GPU matches PCI 0000:03:00.0")

    monkeypatch.setattr(amd_preflight, "check_amd_opencl", no_device)
    monkeypatch.setattr(
        amd_preflight, "radeon_vulkan_check", lambda _pci: (False, "Vulkan: vulkaninfo failed")
    )
    monkeypatch.setattr(amd_preflight, "q2rtx_assets_ready", lambda: False)
    monkeypatch.setattr(amd_preflight, "_running_tuning_tools", set)
    checks = amd_preflight.radeon_workload_checks("0000:03:00.0")
    assert [passed for passed, _ in checks] == [False, False, True]
    assert checks[0][1].startswith("OpenCL: No AMD OpenCL GPU")
    assert "downloads on first use" in checks[2][1]


def test_running_corectrl_is_reported_before_any_write(monkeypatch, tmp_path):
    for pid, name in (("101", "corectrl_helper"), ("102", "bash"), ("self", "x")):
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "comm").write_text(name + "\n")
    monkeypatch.setattr(amd_preflight, "_PROC", tmp_path)
    monkeypatch.setattr(amd_preflight, "check_amd_opencl", lambda *_a, **_k: True)
    monkeypatch.setattr(amd_preflight, "radeon_vulkan_check", lambda _pci: (True, "Vulkan: ok"))
    monkeypatch.setattr(amd_preflight, "q2rtx_assets_ready", lambda: True)
    checks = amd_preflight.radeon_workload_checks("0000:03:00.0")
    assert checks[0] == (False, "CoreCtrl is running and can rewrite GPU settings during the scan; quit it first.")
    assert all(passed for passed, _ in checks[1:])
