"""Read-only resource intelligence primitives for ARC.

This module deliberately does not change OS settings. It profiles available
hardware, keeps bounded telemetry, chooses a conservative sampling cadence,
and estimates local-model memory requirements from explicit assumptions.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
import platform
import shutil
import subprocess
import time
from typing import Deque, Optional

import psutil


@dataclass(frozen=True)
class GPUInfo:
    name: str
    memory_total_mb: Optional[int] = None
    source: str = "unknown"


@dataclass(frozen=True)
class HardwareProfile:
    os_name: str
    os_release: str
    architecture: str
    cpu_model: str
    logical_cpus: int
    physical_cpus: Optional[int]
    ram_total_bytes: int
    swap_total_bytes: int
    gpu: tuple[GPUInfo, ...] = ()

    def to_dict(self) -> dict:
        return asdict(self)


def _detect_nvidia_gpus(timeout: float = 1.0) -> list[GPUInfo]:
    """Best-effort NVIDIA discovery; absence/failure is a normal condition."""
    executable = shutil.which("nvidia-smi")
    if not executable:
        return []
    try:
        result = subprocess.run(
            [executable, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    gpus = []
    for line in result.stdout.splitlines():
        fields = [part.strip() for part in line.split(",", 1)]
        if not fields or not fields[0]:
            continue
        memory = None
        if len(fields) == 2:
            try:
                memory = int(float(fields[1]))
            except ValueError:
                pass
        gpus.append(GPUInfo(fields[0], memory, "nvidia-smi"))
    return gpus


def _sysctl_value(key: str, timeout: float = 1.0) -> str | None:
    """Read one macOS sysctl value without invoking a shell."""
    try:
        result = subprocess.run(
            ["/usr/sbin/sysctl", "-n", key], capture_output=True,
            text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def profile_hardware(detect_gpu: bool = True) -> HardwareProfile:
    """Return a read-only snapshot of hardware visible to this process."""
    cpu_model = platform.processor() or platform.machine() or "unknown"
    if platform.system() == "Darwin":
        # Apple Silicon and Intel Macs expose useful model identifiers through
        # sysctl; avoid a full system_profiler scan on the monitoring hot path.
        cpu_model = (
            _sysctl_value("machdep.cpu.brand_string")
            or _sysctl_value("hw.model")
            or cpu_model
        )
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.lower().startswith(("model name", "hardware")) and ":" in line:
                    cpu_model = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    gpus = _detect_nvidia_gpus() if detect_gpu else []
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()
    return HardwareProfile(
        os_name=platform.system(), os_release=platform.release(),
        architecture=platform.machine(), cpu_model=cpu_model,
        logical_cpus=psutil.cpu_count(logical=True) or 1,
        physical_cpus=psutil.cpu_count(logical=False),
        ram_total_bytes=int(vm.total), swap_total_bytes=int(swap.total),
        gpu=tuple(gpus),
    )


@dataclass(frozen=True)
class ResourcePoint:
    timestamp: float
    cpu_percent: float
    memory_percent: float
    process_count: int


class BoundedTelemetry:
    """Fixed-capacity in-memory telemetry history."""
    def __init__(self, capacity: int = 300):
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._points: Deque[ResourcePoint] = deque(maxlen=capacity)

    def add(self, cpu_percent: float, memory_percent: float, process_count: int,
            timestamp: Optional[float] = None) -> None:
        self._points.append(ResourcePoint(
            time.time() if timestamp is None else float(timestamp),
            float(cpu_percent), float(memory_percent), int(process_count),
        ))

    def snapshot(self) -> tuple[ResourcePoint, ...]:
        return tuple(self._points)

    def __len__(self) -> int:
        return len(self._points)


class AdaptiveSampler:
    """Hysteretic sampling controller to avoid cadence flapping.

    Defaults are provisional. Pressure enters at either threshold and exits
    only when both metrics fall below lower thresholds.
    """
    def __init__(self, idle_interval: float = 2.0, normal_interval: float = 1.0,
                 pressure_interval: float = 0.25, cpu_enter: float = 85.0,
                 memory_enter: float = 90.0, cpu_exit: float = 70.0,
                 memory_exit: float = 80.0):
        values = (idle_interval, normal_interval, pressure_interval)
        if any(v <= 0 for v in values):
            raise ValueError("sampling intervals must be positive")
        if not (pressure_interval <= normal_interval <= idle_interval):
            raise ValueError("intervals must satisfy pressure <= normal <= idle")
        self.idle_interval = idle_interval
        self.normal_interval = normal_interval
        self.pressure_interval = pressure_interval
        self.cpu_enter, self.memory_enter = cpu_enter, memory_enter
        self.cpu_exit, self.memory_exit = cpu_exit, memory_exit
        self._under_pressure = False

    def interval_for(self, cpu_percent: float, memory_percent: float,
                     active_workload: bool = False) -> float:
        if self._under_pressure:
            if cpu_percent < self.cpu_exit and memory_percent < self.memory_exit:
                self._under_pressure = False
        elif cpu_percent >= self.cpu_enter or memory_percent >= self.memory_enter:
            self._under_pressure = True
        if self._under_pressure:
            return self.pressure_interval
        if active_workload or cpu_percent >= 25.0 or memory_percent >= 65.0:
            return self.normal_interval
        return self.idle_interval


@dataclass(frozen=True)
class ModelMemoryEstimate:
    parameter_count_billions: float
    weight_bits: int
    weight_memory_gib: float
    kv_cache_memory_gib: float
    runtime_overhead_gib: float
    estimated_total_gib: float
    available_memory_gib: float
    fits_estimated_budget: bool
    assumptions: tuple[str, ...]


def estimate_model_memory(parameter_count_billions: float, weight_bits: int,
                          available_memory_bytes: int, context_tokens: int = 4096,
                          kv_cache_gib: Optional[float] = None,
                          runtime_overhead_fraction: float = 0.20,
                          safety_reserve_gib: float = 1.0) -> ModelMemoryEstimate:
    """Conservative first-order model memory estimate, not a runtime guarantee.

    Weight memory uses parameter_count * bits. KV cache is user supplied because
    it depends on architecture, layers, KV heads, dtype and batch size. When not
    supplied, a deliberately explicit placeholder estimate is used.
    """
    if parameter_count_billions <= 0 or weight_bits not in (2, 3, 4, 5, 6, 8, 16, 32):
        raise ValueError("parameter count must be positive and weight_bits supported")
    if available_memory_bytes < 0 or context_tokens < 1:
        raise ValueError("available memory must be non-negative and context_tokens positive")
    if not 0 <= runtime_overhead_fraction <= 2 or safety_reserve_gib < 0:
        raise ValueError("invalid overhead fraction or safety reserve")
    weight_gib = parameter_count_billions * 1e9 * weight_bits / 8 / (1024 ** 3)
    # No architecture metadata is available: use an explicitly labelled rough
    # heuristic, scaling with parameter count and context. Never present as exact.
    estimated_kv = kv_cache_gib if kv_cache_gib is not None else (
        parameter_count_billions * (context_tokens / 4096) * 0.08
    )
    if estimated_kv < 0:
        raise ValueError("kv_cache_gib must be non-negative")
    overhead = weight_gib * runtime_overhead_fraction
    total = weight_gib + estimated_kv + overhead + safety_reserve_gib
    available = available_memory_bytes / (1024 ** 3)
    return ModelMemoryEstimate(
        parameter_count_billions, weight_bits, weight_gib, estimated_kv,
        overhead, total, available, total <= available,
        ("KV-cache estimate is heuristic unless supplied explicitly.",
         "GPU offload, quantisation metadata, allocator fragmentation and concurrent workloads can change actual use.",
         f"Includes {safety_reserve_gib:.2f} GiB safety reserve."),
    )
