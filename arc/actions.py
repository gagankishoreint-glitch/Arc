"""Resource-action execution layer.

Each action type is a small executor that:
  1. resolves its target processes from the latest sample,
  2. snapshots the current resource state,
  3. applies the change through existing OS interfaces (psutil / signals /
     cgroups),
  4. returns AppliedChange records so the engine can restore them later.

Every executor is capability-checked first (see platform_compat) so ARC runs
on Linux, WSL, macOS and Windows, skipping unsupported actions with a log
entry instead of crashing.
"""

from __future__ import annotations

import functools
import dataclasses
import os
import re
import signal
import subprocess
import time
from typing import Optional

import psutil

from . import platform_compat as cap
from .events import ProcessInfo, SystemSample


@functools.lru_cache(maxsize=256)
def _compile_rx(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


@dataclasses.dataclass
class AppliedChange:
    """One reversible resource change made by an action."""

    action_type: str
    pid: int
    create_time: float
    prev: dict
    new: dict
    detail: str = ""
    recovery_id: Optional[str] = None

    def target_still_valid(self) -> bool:
        try:
            p = psutil.Process(self.pid)
            return abs(p.create_time() - self.create_time) < 0.01
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False


@dataclasses.dataclass
class ActionResult:
    status: str  # "applied" | "skipped" | "failed"
    changes: list
    message: str = ""


class BaseExecutor:
    """Interface used by the engine; also the dry-run implementation."""

    def __init__(self, own_pids: Optional[set[int]] = None, journal: Optional[list] = None):
        self.own_pids = own_pids or {os.getpid()}
        self.journal = journal if journal is not None else []

    def _exclude(self) -> set[int]:
        return set(self.own_pids)

    def resolve(self, action: dict, sample: SystemSample) -> list[ProcessInfo]:
        target = action.get("target") or {}
        if "pid" in target:
            found = [p for p in sample.procs if p.pid == int(target["pid"])]
        elif "match" in target:
            rx = _compile_rx(target["match"])
            found = sample.find_procs(rx, exclude_pids=self._exclude())
        else:
            found = []
        limit = target.get("limit")
        if limit:
            # Deterministic policy: hottest consumers are managed first.
            found = sorted(found, key=lambda p: p.cpu_percent, reverse=True)[: int(limit)]
        return found

    def apply(self, action: dict, sample: SystemSample) -> ActionResult:
        """Dry run: record what would happen without touching the OS."""
        if action["type"] == "log":
            self.journal.append({"op": "apply", "action": "log", "pids": [], "ts": time.time()})
            return ActionResult("applied", [], action.get("message", "log action"))
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}")
        changes = []
        for t in targets:
            change = AppliedChange(
                action_type=action["type"],
                pid=t.pid,
                create_time=t.create_time,
                prev={"nice": t.nice, "status": t.status},
                new={k: v for k, v in action.items() if k not in ("type", "target")},
                detail="dry-run",
            )
            changes.append(change)
        self.journal.append({"op": "apply", "action": action["type"], "pids": [c.pid for c in changes], "ts": time.time()})
        return ActionResult("applied", changes)

    def restore(self, change: AppliedChange) -> bool:
        self.journal.append({"op": "restore", "action": change.action_type, "pid": change.pid, "ts": time.time()})
        return True


class SystemExecutor(BaseExecutor):
    """Real executor backed by OS interfaces (psutil, signals, cgroups).

    A RecoveryJournal may be injected to durably record supported reversible
    mutations. Journal integration is deliberately opt-in until startup
    recovery and process-wide lock acquisition are wired into the CLI lifecycle.
    """

    def __init__(self, own_pids: Optional[set[int]] = None, journal: Optional[list] = None,
                 recovery_journal=None):
        super().__init__(own_pids=own_pids, journal=journal)
        self.recovery_journal = recovery_journal

    def _prepare_recovery(self, action_type: str, target: ProcessInfo,
                          previous_state: dict, requested_state: dict) -> Optional[str]:
        if self.recovery_journal is None:
            return None
        return self.recovery_journal.prepare(
            action_type=action_type, pid=target.pid,
            process_create_time=target.create_time,
            previous_state=previous_state, requested_state=requested_state,
        )

    def _mark_applied(self, recovery_id: Optional[str]) -> None:
        if recovery_id is not None:
            self.recovery_journal.mark_applied(recovery_id)

    def apply(self, action: dict, sample: SystemSample) -> ActionResult:
        atype = action["type"]
        handler = {
            "set_nice": self._set_nice,
            "set_affinity": self._set_affinity,
            "suspend": self._suspend,
            "resume": self._resume,
            "cgroup_limit": self._cgroup_limit,
            "log": self._log_only,
        }.get(atype)
        if handler is None:
            return ActionResult("failed", [], f"unknown action type {atype!r}")
        return handler(action, sample)

    def _target_valid(self, target: ProcessInfo) -> bool:
        """Reject stale samples and PID reuse before changing process state."""
        try:
            process = psutil.Process(target.pid)
            return abs(process.create_time() - target.create_time) < 0.01
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            return False

    # -- individual actions -------------------------------------------------

    def _set_nice(self, action: dict, sample: SystemSample) -> ActionResult:
        wanted = int(action.get("nice", 0))
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}")
        changes, messages = [], []
        for t in targets:
            try:
                if not self._target_valid(t):
                    messages.append(f"pid {t.pid}: stale process identity; skipped")
                    continue
                p = psutil.Process(t.pid)
                prev_nice = p.nice()
                effective = wanted
                if cap.is_posix() and not cap.can_raise_priority() and wanted < prev_nice:
                    # Unprivileged processes may only increase nice (deprioritise).
                    effective = prev_nice
                    messages.append(f"clamped nice {wanted}->{effective} on pid {t.pid} (no privilege)")
                previous = {"nice": prev_nice}
                requested = {"nice": effective}
                recovery_id = self._prepare_recovery("set_nice", t, previous, requested)
                p.nice(effective)
                if p.nice() != effective:
                    raise OSError(f"pid {t.pid}: nice verification failed")
                self._mark_applied(recovery_id)
                changes.append(
                    AppliedChange(
                        "set_nice", t.pid, t.create_time,
                        prev=previous, new=requested,
                        detail="; ".join(messages), recovery_id=recovery_id,
                    )
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied, PermissionError, OSError) as e:
                messages.append(f"pid {t.pid}: {e}")
        if changes:
            self.journal.append({"op": "apply", "action": "set_nice", "pids": [c.pid for c in changes], "ts": time.time()})
            return ActionResult("applied", changes, "; ".join(messages))
        return ActionResult("failed", [], "; ".join(messages) or "set_nice failed")

    def _set_affinity(self, action: dict, sample: SystemSample) -> ActionResult:
        if not cap.supports_affinity():
            return ActionResult("skipped", [], "CPU affinity not supported on this platform")
        cpus = [int(c) for c in action.get("cpus", [])]
        n = cap.cpu_count()
        cpus = [c for c in cpus if 0 <= c < n]
        if not cpus:
            return ActionResult("skipped", [], f"invalid cpu list {action.get('cpus')} for {n} cpus")
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}")
        changes = []
        for t in targets:
            try:
                if not self._target_valid(t):
                    return ActionResult("failed", changes, f"pid {t.pid}: stale process identity")
                p = psutil.Process(t.pid)
                prev = p.cpu_affinity()
                previous, requested = {"cpus": prev}, {"cpus": cpus}
                recovery_id = self._prepare_recovery("set_affinity", t, previous, requested)
                p.cpu_affinity(cpus)
                if sorted(p.cpu_affinity()) != sorted(cpus):
                    raise OSError(f"pid {t.pid}: affinity verification failed")
                self._mark_applied(recovery_id)
                changes.append(AppliedChange("set_affinity", t.pid, t.create_time,
                                             prev=previous, new=requested,
                                             recovery_id=recovery_id))
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError, AttributeError) as e:
                return ActionResult("failed", changes, str(e))
        self.journal.append({"op": "apply", "action": "set_affinity", "pids": [c.pid for c in changes], "ts": time.time()})
        return ActionResult("applied", changes)

    def _suspend(self, action: dict, sample: SystemSample) -> ActionResult:
        return self._signal_action(action, sample, "SIGSTOP", "suspend")

    def _resume(self, action: dict, sample: SystemSample) -> ActionResult:
        return self._signal_action(action, sample, "SIGCONT", "resume")

    def _signal_action(self, action: dict, sample: SystemSample, sig_name: str, name: str) -> ActionResult:
        if not cap.supports_suspend():
            return ActionResult("skipped", [], f"{name} not supported on this platform")
        # Resolve the signal lazily: signal.SIGSTOP/SIGCONT do not exist on Windows.
        sig = getattr(signal, sig_name, None)
        if sig is None:
            return ActionResult("skipped", [], f"{sig_name} unavailable on this platform")
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}")
        changes = []
        for t in targets:
            try:
                if not self._target_valid(t):
                    return ActionResult("failed", changes, f"pid {t.pid}: stale process identity")
                if name == "suspend" and t.status == psutil.STATUS_STOPPED:
                    continue
                previous = {"status": t.status}
                requested = {"signal": int(sig)}
                recovery_id = (self._prepare_recovery("suspend", t, previous, requested)
                               if name == "suspend" else None)
                os.kill(t.pid, sig)
                if name == "suspend":
                    self._mark_applied(recovery_id)
                changes.append(AppliedChange(name, t.pid, t.create_time,
                                             prev=previous, new=requested,
                                             recovery_id=recovery_id))
            except (ProcessLookupError, PermissionError, OSError) as e:
                return ActionResult("failed", changes, str(e))
        self.journal.append({"op": "apply", "action": name, "pids": [c.pid for c in changes], "ts": time.time()})
        return ActionResult("applied", changes)

    def _cgroup_limit(self, action: dict, sample: SystemSample) -> ActionResult:
        if not cap.supports_cgroups():
            return ActionResult("skipped", [], "cgroups not available on this platform")
        root = "/sys/fs/cgroup"
        group_name = str(action.get("group", "arc_managed"))
        # Restrict group names to a single safe child beneath the cgroup mount.
        if not group_name or group_name in (".", "..") or "/" in group_name or "\\" in group_name:
            return ActionResult("failed", [], "invalid cgroup group name")
        group_path = os.path.join(root, group_name)
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}")
        try:
            os.makedirs(group_path, exist_ok=True)
            if "cpu_quota" in action:
                with open(os.path.join(group_path, "cpu.max"), "w") as f:
                    f.write(f"{int(action['cpu_quota'])} 100000")
            if "mem_max" in action:
                with open(os.path.join(group_path, "memory.max"), "w") as f:
                    f.write(str(int(action["mem_max"])))
        except OSError as e:
            return ActionResult("skipped", [], f"cgroup setup failed (delegation/permissions required): {e}")

        changes = []
        for target in targets:
            try:
                if not self._target_valid(target):
                    return ActionResult("failed", changes, f"pid {target.pid}: stale process identity")
                with open(f"/proc/{target.pid}/cgroup", encoding="utf-8") as f:
                    entries = [line.strip() for line in f if line.strip().startswith("0::")]
                if not entries:
                    return ActionResult("failed", changes, f"pid {target.pid}: unified cgroup path unavailable")
                original_rel = entries[0][3:].lstrip("/")
                original_path = os.path.realpath(os.path.join(root, original_rel))
                if os.path.commonpath((os.path.realpath(root), original_path)) != os.path.realpath(root):
                    return ActionResult("failed", changes, f"pid {target.pid}: invalid original cgroup path")
                previous = {"cgroup_path": original_path}
                requested = {"cgroup_path": group_path}
                recovery_id = self._prepare_recovery("cgroup_limit", target, previous, requested)
                with open(os.path.join(group_path, "cgroup.procs"), "w", encoding="utf-8") as f:
                    f.write(str(target.pid))
                self._mark_applied(recovery_id)
                changes.append(AppliedChange(
                    "cgroup_limit", target.pid, target.create_time,
                    prev=previous, new=requested, recovery_id=recovery_id,
                ))
            except (OSError, ValueError) as e:
                return ActionResult("failed", changes, f"pid {target.pid}: {e}")
        self.journal.append({"op": "apply", "action": "cgroup_limit", "pids": [c.pid for c in changes], "ts": time.time()})
        return ActionResult("applied", changes)

    def _log_only(self, action: dict, sample: SystemSample) -> ActionResult:
        return ActionResult("applied", [], action.get("message", "log action"))

    # -- restoration -------------------------------------------------------

    def restore(self, change: AppliedChange) -> bool:
        if not change.target_still_valid():
            self.journal.append({"op": "restore", "action": change.action_type, "pid": change.pid, "ts": time.time(), "dead": True})
            return False
        try:
            p = psutil.Process(change.pid)
            if change.action_type == "set_nice":
                p.nice(change.prev["nice"])
                if p.nice() != int(change.prev["nice"]):
                    return False
            elif change.action_type == "set_affinity":
                p.cpu_affinity(change.prev["cpus"])
                if sorted(p.cpu_affinity()) != sorted(change.prev["cpus"]):
                    return False
            elif change.action_type == "suspend":
                # Only undo the stop if ARC stopped a process that was running.
                if change.prev.get("status") != psutil.STATUS_STOPPED:
                    cont = getattr(signal, "SIGCONT", None)
                    if cont is None:
                        return False
                    os.kill(change.pid, cont)
            elif change.action_type == "resume":
                pass  # resume has no inverse other than suspend; lifecycle handles ordering
            elif change.action_type == "cgroup_limit":
                original_path = change.prev.get("cgroup_path")
                if not original_path or not os.path.isfile(os.path.join(original_path, "cgroup.procs")):
                    return False
                with open(os.path.join(original_path, "cgroup.procs"), "w", encoding="utf-8") as f:
                    f.write(str(change.pid))
            if change.recovery_id is not None and self.recovery_journal is not None:
                self.recovery_journal.mark_restored(change.recovery_id)
            self.journal.append({"op": "restore", "action": change.action_type, "pid": change.pid, "ts": time.time()})
            return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as e:
            self.journal.append({"op": "restore", "action": change.action_type, "pid": change.pid, "ts": time.time(), "error": str(e)})
            return False


def summarize_changes(changes: list) -> list[dict]:
    return [
        {"action": c.action_type, "pid": c.pid, "prev": c.prev, "new": c.new, "detail": c.detail}
        for c in changes
    ]
