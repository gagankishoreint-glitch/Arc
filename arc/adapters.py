"""Platform adapter contracts and psutil-backed implementations.

An adapter is the *only* layer allowed to touch OS process APIs. It exposes
single-process primitives (read state, set nice, set affinity, suspend,
resume) and reports every outcome as an :class:`AdapterResult` carrying a
structured :class:`~arc.errors.ErrorCode`. Unsupported operations return
``code=unsupported`` — they never raise for capability reasons and never
pretend to have succeeded. Permission failures are ``permission_denied``,
missing processes are ``stale_target``.

Policy (which processes, journaling, clamping, restoration rules) stays in
the executor/core; adapters know nothing about contracts or journals.
Cgroup membership is not behind this contract yet (see
``docs/ARCHITECTURE.md`` migration plan) — it remains a capability-gated
executor path on Linux only.
"""

from __future__ import annotations

import dataclasses
import os
import signal
import sys
from typing import Protocol, runtime_checkable

import psutil

from . import platform_compat as cap
from .capability import CapabilityRegistry
from .errors import ErrorCode, code_for_exception


@dataclasses.dataclass
class AdapterResult:
    ok: bool
    code: str = ErrorCode.FAILED.value
    message: str = ""
    observed: dict = dataclasses.field(default_factory=dict)

    @classmethod
    def success(cls, observed: dict | None = None, message: str = "") -> "AdapterResult":
        return cls(ok=True, code="", message=message, observed=observed or {})

    @classmethod
    def failure(cls, code: ErrorCode | str, message: str = "",
                observed: dict | None = None) -> "AdapterResult":
        return cls(ok=False, code=code.value if isinstance(code, ErrorCode) else code,
                   message=message, observed=observed or {})


@runtime_checkable
class PlatformAdapter(Protocol):
    """Stable contract every OS adapter implements."""

    def capabilities(self) -> CapabilityRegistry: ...
    def read_process_state(self, pid: int) -> AdapterResult: ...
    def set_nice(self, pid: int, value: int) -> AdapterResult: ...
    def set_affinity(self, pid: int, cpus: list) -> AdapterResult: ...
    def suspend(self, pid: int) -> AdapterResult: ...
    def resume(self, pid: int) -> AdapterResult: ...


class _PsutilPlatformAdapter:
    """Shared psutil primitives; subclasses gate unsupported operations."""

    os_name = "unknown"

    def capabilities(self) -> CapabilityRegistry:
        return CapabilityRegistry(self.os_name)

    # -- reads ---------------------------------------------------------------
    def read_process_state(self, pid: int) -> AdapterResult:
        try:
            proc = psutil.Process(pid)
            observed: dict = {"create_time": proc.create_time()}
        except (psutil.NoSuchProcess, ProcessLookupError) as e:
            return AdapterResult.failure(code_for_exception(e), f"pid {pid}: process not found")
        except Exception as e:  # AccessDenied etc. on identity itself
            return AdapterResult.failure(code_for_exception(e), f"pid {pid}: {e}")
        # Best-effort fields: a denied field is omitted, not fatal — the
        # caller decides which keys it actually needs.
        try:
            observed["nice"] = proc.nice()
        except Exception:
            pass
        try:
            observed["status"] = proc.status()
        except Exception:
            pass
        if self._affinity_supported():
            try:
                observed["cpus"] = list(proc.cpu_affinity())
            except Exception:
                pass
        return AdapterResult.success(observed)

    # -- mutations (verify by read-back) --------------------------------------
    def set_nice(self, pid: int, value: int) -> AdapterResult:
        try:
            value = int(value)
            psutil.Process(pid).nice(value)
        except Exception as e:
            return self._failure_with_state(pid, e)
        read = self.read_process_state(pid)
        if not read.ok or read.observed.get("nice") != value:
            return AdapterResult.failure(
                ErrorCode.VERIFICATION_FAILED,
                f"pid {pid}: nice read-back {read.observed.get('nice')!r} != {value}",
                read.observed)
        return AdapterResult.success(read.observed)

    def set_affinity(self, pid: int, cpus: list) -> AdapterResult:
        if not self._affinity_supported():
            return AdapterResult.failure(ErrorCode.UNSUPPORTED,
                                         "CPU affinity is not supported on this platform")
        try:
            cpus = [int(c) for c in cpus]
            psutil.Process(pid).cpu_affinity(cpus)
        except Exception as e:
            return self._failure_with_state(pid, e)
        read = self.read_process_state(pid)
        if not read.ok or sorted(read.observed.get("cpus") or []) != sorted(cpus):
            return AdapterResult.failure(
                ErrorCode.VERIFICATION_FAILED,
                f"pid {pid}: affinity read-back {read.observed.get('cpus')!r} != {cpus}",
                read.observed)
        return AdapterResult.success(read.observed)

    def suspend(self, pid: int) -> AdapterResult:
        return self._signal(pid, "SIGSTOP")

    def resume(self, pid: int) -> AdapterResult:
        return self._signal(pid, "SIGCONT")

    # -- helpers ---------------------------------------------------------------
    def _affinity_supported(self) -> bool:
        return hasattr(psutil.Process, "cpu_affinity")

    def _signal(self, pid: int, sig_name: str) -> AdapterResult:
        sig = getattr(signal, sig_name, None)
        if sig is None or os.name == "nt":
            return AdapterResult.failure(
                ErrorCode.UNSUPPORTED,
                f"{sig_name} is not supported on this platform")
        try:
            os.kill(pid, sig)
        except Exception as e:
            return self._failure_with_state(pid, e)
        read = self.read_process_state(pid)
        return AdapterResult.success(read.observed if read.ok else {})

    def _failure_with_state(self, pid: int, exc: Exception) -> AdapterResult:
        read = self.read_process_state(pid)
        observed = read.observed if read.ok else {}
        return AdapterResult.failure(code_for_exception(exc),
                                     f"pid {pid}: {exc}", observed)


class PosixPlatformAdapter(_PsutilPlatformAdapter):
    """Linux (and other POSIX) adapter: signals + affinity where psutil has them."""
    os_name = "linux"


class WindowsPlatformAdapter(_PsutilPlatformAdapter):
    """Windows: nice maps to priority classes, affinity via psutil,
    suspend/resume unsupported (no SIGSTOP/SIGCONT)."""
    os_name = "windows"

    def suspend(self, pid: int) -> AdapterResult:
        return AdapterResult.failure(
            ErrorCode.UNSUPPORTED, "suspend is not supported on Windows (no SIGSTOP/SIGCONT)")

    def resume(self, pid: int) -> AdapterResult:
        return AdapterResult.failure(
            ErrorCode.UNSUPPORTED, "resume is not supported on Windows (no SIGSTOP/SIGCONT)")


class MacOSPlatformAdapter(_PsutilPlatformAdapter):
    """macOS: signals work, affinity/cgroups do not exist for user space."""
    os_name = "macos"

    def _affinity_supported(self) -> bool:
        return False


def detect_adapter() -> _PsutilPlatformAdapter:
    """Return the adapter for the host platform."""
    if cap.is_windows():
        return WindowsPlatformAdapter()
    if sys.platform == "darwin":
        return MacOSPlatformAdapter()
    return PosixPlatformAdapter()
