import pytest

from arc.resource_intelligence import (
    AdaptiveSampler, BoundedTelemetry, estimate_model_memory, profile_hardware,
)


def test_profile_reports_host_resources_without_gpu_probe():
    profile = profile_hardware(detect_gpu=False)
    assert profile.os_name
    assert profile.logical_cpus >= 1
    assert profile.ram_total_bytes > 0
    assert profile.gpu == ()


def test_bounded_telemetry_discards_oldest_points():
    history = BoundedTelemetry(capacity=2)
    history.add(1, 2, 3, timestamp=1)
    history.add(4, 5, 6, timestamp=2)
    history.add(7, 8, 9, timestamp=3)
    assert len(history) == 2
    assert [point.timestamp for point in history.snapshot()] == [2, 3]


def test_adaptive_sampler_uses_hysteresis():
    sampler = AdaptiveSampler()
    assert sampler.interval_for(5, 30) == 2.0
    assert sampler.interval_for(90, 30) == 0.25
    assert sampler.interval_for(75, 75) == 0.25
    assert sampler.interval_for(60, 70) == 1.0


def test_model_estimate_accounts_for_weights_kv_and_reserve():
    estimate = estimate_model_memory(7, 4, 16 * 1024**3, context_tokens=4096,
                                     kv_cache_gib=1.0, runtime_overhead_fraction=0.2,
                                     safety_reserve_gib=1.0)
    assert estimate.weight_memory_gib == pytest.approx(7e9 * 4 / 8 / 1024**3)
    assert estimate.estimated_total_gib == pytest.approx(
        estimate.weight_memory_gib * 1.2 + 2.0
    )
    assert estimate.fits_estimated_budget


def test_model_estimator_rejects_invalid_inputs():
    with pytest.raises(ValueError):
        estimate_model_memory(0, 4, 8 * 1024**3)
    with pytest.raises(ValueError):
        estimate_model_memory(7, 7, 8 * 1024**3)


def test_adaptive_sampler_rejects_invalid_interval_order():
    with pytest.raises(ValueError):
        AdaptiveSampler(idle_interval=0.5, normal_interval=1.0, pressure_interval=0.2)


def test_macos_cpu_model_uses_sysctl_without_shell(monkeypatch):
    import arc.resource_intelligence as intelligence

    monkeypatch.setattr(intelligence.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(intelligence, "_sysctl_value", lambda key: {
        "machdep.cpu.brand_string": None,
        "hw.model": "Mac15,7",
    }.get(key))
    import builtins
    real_open = builtins.open
    def no_proc_cpuinfo(path, *args, **kwargs):
        if str(path) == "/proc/cpuinfo":
            raise OSError("not present on macOS")
        return real_open(path, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", no_proc_cpuinfo)
    profile = intelligence.profile_hardware(detect_gpu=False)
    assert profile.cpu_model == "Mac15,7"
