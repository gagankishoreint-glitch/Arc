"""Cross-platform capability detection.

ARC degrades gracefully: every resource action checks the capability first and
is logged as SKIPPED when the platform (or privileges) do not support it.
This keeps one code base working on Linux, WSL, macOS and Windows.
"""

from __future__ import annotations

import os
import signal
import sys

import psutil


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_windows() -> bool:
    return sys.platform in ("win32", "cygwin")


def is_wsl() -> bool:
    """True when running inside Windows Subsystem for Linux."""
    if not is_linux():
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        with open("/proc/version", encoding="utf-8", errors="ignore") as f:
            v = f.read().lower()
        return "microsoft" in v or "wsl" in v
    except OSError:
        return False


def is_posix() -> bool:
    return os.name == "posix"


def has_battery_sensor() -> bool:
    try:
        return psutil.sensors_battery() is not None  # type: ignore[attr-defined]
    except (AttributeError, NotImplementedError, OSError):
        # psutil may raise OSError when the platform has no power-supply path.
        return False


def supports_affinity() -> bool:
    """psutil exposes cpu_affinity on Linux and Windows, not on macOS."""
    return hasattr(psutil.Process, "cpu_affinity") and not is_macos()


def supports_suspend() -> bool:
    """SIGSTOP/SIGCONT based suspend is POSIX-only *and* needs both signals
    to actually exist (they are absent on Windows)."""
    return (is_posix() and getattr(signal, "SIGSTOP", None) is not None
            and getattr(signal, "SIGCONT", None) is not None)


def supports_cgroups() -> bool:
    """cgroup v1/v2 control is Linux-only and typically needs root."""
    return is_linux() and os.path.isdir("/sys/fs/cgroup")


def can_raise_priority() -> bool:
    """Return whether this process can actually raise another process priority.

    UID 0 alone is insufficient inside containers: Linux capabilities may have
    CAP_SYS_NICE removed. Prefer the effective capability bit when available.
    """
    if is_posix():
        if sys.platform.startswith("linux"):
            try:
                with open("/proc/self/status", encoding="ascii") as status:
                    for line in status:
                        if line.startswith("CapEff:"):
                            effective = int(line.split()[1], 16)
                            return bool(effective & (1 << 23))  # CAP_SYS_NICE
            except (OSError, ValueError, IndexError):
                pass
        try:
            return os.geteuid() == 0
        except AttributeError:
            return False
    return True  # Windows priority-class changes are separately permission checked.


def cpu_count() -> int:
    return psutil.cpu_count(logical=True) or 1


def capabilities() -> dict:
    return {
        "platform": sys.platform,
        "cpu_count": cpu_count(),
        "battery_sensor": has_battery_sensor(),
        "affinity": supports_affinity(),
        "suspend_resume": supports_suspend(),
        "cgroups": supports_cgroups(),
        "raise_priority": can_raise_priority(),
    }
