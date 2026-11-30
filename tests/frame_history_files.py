"""Write small recordings in the daemon’s on-disk format for UI tests."""

from runtime.frame_history import (
    MetricsSample,
    frame_history_file_stem,
    write_frame_history,
)


def _sample(t, *, tier="balanced", fps=96.0, latency_ms=22.4):
    return MetricsSample(
        t_rel_s=t, frame_count=round(fps), clock_mhz=2550, mem_clock_mhz=10251,
        voltage_mv=965, power_w=214, gpu_util_pct=92, cpu_util_pct=34,
        cpu_peak_thread_pct=60, fan_pct=52, temperature_c=66, uv_offset_mv=-135,
        present_fps=fps, framegen_fps=0.0, latency_ms=latency_ms, display_latency_ms=12.1,
        framegen_active=False, adaptive=False, fps_source=2, tier=tier,
        ft_p50_ms=10.4, ft_p99_ms=14.1, ft_p999_ms=20.0,
    )


def write_ring(directory, key, *, minutes=6, name=None, live_pid=None, latency_ms=22.4):
    stem = frame_history_file_stem(key)
    file_name = name or (f"{live_pid}.{stem}.ring" if live_pid else f"{stem}.ring")
    samples = [_sample(t, latency_ms=latency_ms) for t in range(minutes * 60)]
    frames = [10.4] * (minutes * 60 * 96)
    frames[::200] = [90.0] * len(frames[::200])
    assert write_frame_history(
        directory / file_name, samples=samples, frametimes_ms=frames,
        power_limit_w=360, started_unix=1000,
    )
    return directory / file_name
