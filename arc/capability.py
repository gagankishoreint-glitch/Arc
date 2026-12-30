"""Capability model: what this platform can do, stated explicitly.

A capability is one named operation family (``nice``, ``affinity``, ...).
Its state is one of:

* ``available``   — the platform exposes it (privilege may still be needed
  per-call; see ``requires_privilege``),
* ``limited``     — usable only in a reduced form (e.g. deprioritising
  without the privilege to ever raise priority back),
* ``unsupported`` — the platform has no such operation. Executors must
  report this as a structured unsupported result, never as success.

The registry is built from probes (``platform_compat``) for the host
platform, or for an explicitly named OS family — adapters for other
platforms use the explicit form so their contract is testable anywhere.
"""

from __future__ import annotations

import dataclasses
import enum
import sys

from . import platform_compat as cap


class Capability(str, enum.Enum):
    NICE = "nice"
    RAISE_PRIORITY = "raise_priority"
    AFFINITY = "affinity"
    SUSPEND = "suspend"
    RESUME = "resume"
    CGROUP_LIMIT = "cgroup_limit"
    BATTERY = "battery"
    PROCESS_SNAPSHOT = "process_snapshot"


class CapabilityState(str, enum.Enum):
    AVAILABLE = "available"
    LIMITED = "limited"
    UNSUPPORTED = "unsupported"


@dataclasses.dataclass(frozen=True)
class CapabilityInfo:
    capability: Capability
    state: CapabilityState
    reason: str = ""
    requires_privilege: bool = False

    def to_dict(self) -> dict:
        return {
            "state": self.state.value,
            "reason": self.reason,
            "requires_privilege": self.requires_privilege,
        }


def _host_os_name() -> str:
    if cap.is_windows():
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if cap.is_linux():
        return "linux"
    return "unknown"


class CapabilityRegistry:
    """Structured capability snapshot for one OS family."""

    def __init__(self, os_name: str | None = None):
        self.os_name = os_name or _host_os_name()
        self._infos = self._build(self.os_name)

    def get(self, capability: Capability) -> CapabilityInfo:
        return self._infos[capability]

    def supports(self, capability: Capability) -> bool:
        return self._infos[capability].state is CapabilityState.AVAILABLE

    def snapshot(self) -> dict:
        """JSON-serializable {capability_name: {state, reason, requires_privilege}}."""
        return {c.value: self._infos[c].to_dict() for c in Capability}

    @staticmethod
    def _build(os_name: str) -> dict:
        A, L, U = CapabilityState.AVAILABLE, CapabilityState.LIMITED, CapabilityState.UNSUPPORTED
        infos = {}

        def put(c, state, reason="", priv=False):
            infos[c] = CapabilityInfo(c, state, reason, priv)

        # nice exists on all three platforms (Windows maps to priority classes).
        put(Capability.NICE, A,
            "priority class via psutil" if os_name == "windows" else "setpriority via psutil")
        # Raising priority (lowering nice) needs privilege on POSIX; on
        # Windows the per-process permission check happens at call time.
        if os_name == "windows":
            put(Capability.RAISE_PRIORITY, A,
                "priority-class changes are permission-checked per process", True)
        elif cap.can_raise_priority():
            put(Capability.RAISE_PRIORITY, A, "CAP_SYS_NICE/root present", True)
        else:
            put(Capability.RAISE_PRIORITY, L,
                "deprioritising works; raising priority needs elevated privileges", True)
        put(Capability.PROCESS_SNAPSHOT, A, "psutil process iteration")

        if os_name == "windows":
            put(Capability.AFFINITY, A, "psutil cpu_affinity on Windows")
            put(Capability.SUSPEND, U, "suspend is not supported on Windows (no SIGSTOP/SIGCONT)")
            put(Capability.RESUME, U, "resume is not supported on Windows (no SIGSTOP/SIGCONT)")
            put(Capability.CGROUP_LIMIT, U, "cgroups are Linux-only")
        elif os_name == "macos":
            put(Capability.AFFINITY, U, "CPU affinity is not supported on macOS")
            put(Capability.SUSPEND, A, "SIGSTOP/SIGCONT via POSIX signals")
            put(Capability.RESUME, A, "SIGSTOP/SIGCONT via POSIX signals")
            put(Capability.CGROUP_LIMIT, U, "cgroups are Linux-only")
        else:  # linux / unknown: probe the host
            if cap.supports_affinity():
                put(Capability.AFFINITY, A, "psutil cpu_affinity")
            else:
                put(Capability.AFFINITY, U, "no cpu_affinity API on this platform")
            if cap.supports_suspend():
                put(Capability.SUSPEND, A, "SIGSTOP/SIGCONT via POSIX signals")
                put(Capability.RESUME, A, "SIGSTOP/SIGCONT via POSIX signals")
            else:
                put(Capability.SUSPEND, U, "POSIX signals unavailable on this platform")
                put(Capability.RESUME, U, "POSIX signals unavailable on this platform")
            if cap.supports_cgroups():
                put(Capability.CGROUP_LIMIT, A,
                    "cgroup v2 mount present (membership needs delegation/root)", True)
            else:
                put(Capability.CGROUP_LIMIT, U, "no cgroup mount on this platform")

        # Battery: a sensor, or the WSL interop bridge on Windows hosts.
        if cap.has_battery_sensor():
            put(Capability.BATTERY, A, "psutil sensors_battery")
        elif cap.is_wsl():
            put(Capability.BATTERY, A, "Windows battery via WSL PowerShell interop (cached)")
        else:
            put(Capability.BATTERY, U, "no battery sensor exposed on this machine")
        return infos
