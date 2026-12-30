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
from .adapters import detect_adapter
from .capability import Capability
from .errors import ErrorCode, code_for_exception
from .events import ProcessInfo, SystemSample
from .transactions import TransactionManager
from .verification import restore_is_safe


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
    owner: str = ""  # accountable source, e.g. the contract that applied this change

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
    code: str = ""  # structured ErrorCode for non-applied outcomes ("" on success)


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
            # Never target ARC itself, even when a contract names the pid.
            found = [p for p in sample.procs
                     if p.pid == int(target["pid"]) and p.pid not in self._exclude()]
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

    def apply(self, action: dict, sample: SystemSample, owner: str = "") -> ActionResult:
        """Dry run: record what would happen without touching the OS."""
        if action["type"] == "log":
            self.journal.append({"op": "apply", "action": "log", "pids": [], "ts": time.time()})
            return ActionResult("applied", [], action.get("message", "log action"))
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}",
                                ErrorCode.NO_TARGETS.value)
        changes = []
        for t in targets:
            change = AppliedChange(
                action_type=action["type"],
                pid=t.pid,
                create_time=t.create_time,
                prev={"nice": t.nice, "status": t.status},
                new={k: v for k, v in action.items() if k not in ("type", "target")},
                detail="dry-run",
                owner=owner,
            )
            changes.append(change)
        self.journal.append({"op": "apply", "action": action["type"], "pids": [c.pid for c in changes], "ts": time.time()})
        return ActionResult("applied", changes)

    def restore(self, change: AppliedChange) -> bool:
        self.journal.append({"op": "restore", "action": change.action_type, "pid": change.pid, "ts": time.time()})
        return True


class SystemExecutor(BaseExecutor):
    """Real executor: policy + journaling over a platform adapter.

    Layering: contract/engine (core) -> this executor (policy, ownership,
    journaling, verification orchestration) -> PlatformAdapter (OS calls).
    A RecoveryJournal may be injected; when present, supported mutations
    are journaled (prepared) before the OS call and marked applied only
    after verified read-back.
    """

    def __init__(self, own_pids: Optional[set[int]] = None, journal: Optional[list] = None,
                 recovery_journal=None, adapter=None):
        super().__init__(own_pids=own_pids, journal=journal)
        self.recovery_journal = recovery_journal
        # All OS process primitives go through the adapter; this executor
        # owns policy (clamping), journaling and verification orchestration.
        self.adapter = adapter if adapter is not None else detect_adapter()

    def _tx(self) -> Optional[TransactionManager]:
        if self.recovery_journal is None:
            return None
        return TransactionManager(self.recovery_journal)

    def _prepare_recovery(self, action_type: str, target: ProcessInfo,
                          previous_state: dict, requested_state: dict,
                          owner: str = "") -> Optional[str]:
        tx = self._tx()
        if tx is None:
            return None
        return tx.begin(
            owner=owner, action_type=action_type, pid=target.pid,
            process_create_time=target.create_time,
            previous_state=previous_state, requested_state=requested_state,
        )

    def _mark_applied(self, recovery_id: Optional[str]) -> None:
        tx = self._tx()
        if recovery_id is not None and tx is not None:
            tx.mark_applied(recovery_id)

    def _abandon_recovery(self, recovery_id: Optional[str], reason: str) -> None:
        """Close a prepared record whose mutation verifiably did not happen."""
        tx = self._tx()
        if recovery_id is not None and tx is not None:
            try:
                tx.abandon(recovery_id, reason)
            except Exception:
                pass  # record stays prepared/recoverable; never lose it silently

    def apply(self, action: dict, sample: SystemSample, owner: str = "") -> ActionResult:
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
            return ActionResult("failed", [], f"unknown action type {atype!r}",
                                ErrorCode.INVALID_ARGUMENT.value)
        return handler(action, sample, owner=owner)

    def _target_valid(self, target: ProcessInfo) -> bool:
        """Reject stale samples and PID reuse before changing process state."""
        read = self.adapter.read_process_state(target.pid)
        if not read.ok:
            return False
        created = read.observed.get("create_time")
        if created is None:
            return False
        return abs(created - target.create_time) < 0.01

    # -- individual actions -------------------------------------------------

    def _set_nice(self, action: dict, sample: SystemSample, owner: str = "") -> ActionResult:
        try:
            wanted = int(action.get("nice", 0))
        except (TypeError, ValueError) as e:
            return ActionResult("failed", [], f"invalid nice value: {e}",
                                ErrorCode.INVALID_ARGUMENT.value)
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}",
                                ErrorCode.NO_TARGETS.value)
        changes, messages = [], []
        last_code = ErrorCode.FAILED.value
        for t in targets:
            local_messages = []
            if not self._target_valid(t):
                messages.append(f"pid {t.pid}: stale process identity; skipped")
                last_code = ErrorCode.STALE_TARGET.value
                continue
            read = self.adapter.read_process_state(t.pid)
            if not read.ok or "nice" not in read.observed:
                messages.append(f"pid {t.pid}: cannot read current nice state")
                last_code = read.code or ErrorCode.FAILED.value
                continue
            prev_nice = read.observed["nice"]
            effective = wanted
            if cap.is_posix() and not cap.can_raise_priority() and wanted < prev_nice:
                # Unprivileged processes may only increase nice (deprioritise).
                effective = prev_nice
                local_messages.append(f"clamped nice {wanted}->{effective} on pid {t.pid} (no privilege)")
            previous = {"nice": prev_nice}
            requested = {"nice": effective}
            try:
                recovery_id = self._prepare_recovery("set_nice", t, previous, requested,
                                                     owner=owner)
            except Exception as e:
                messages.append(f"pid {t.pid}: recovery journal prepare failed: {e}")
                last_code = code_for_exception(e).value
                continue
            result = self.adapter.set_nice(t.pid, effective)
            if not result.ok:
                if result.observed.get("nice") == prev_nice:
                    self._abandon_recovery(
                        recovery_id, f"mutation not applied ({result.code}): {result.message}")
                messages.append(f"pid {t.pid}: {result.message}")
                last_code = result.code
                continue
            try:
                self._mark_applied(recovery_id)
            except Exception as e:
                # Mutation is verified applied; the prepared journal record
                # remains recoverable. Surface it but keep the change tracked.
                local_messages.append(f"journal mark_applied failed: {e}")
            messages.extend(local_messages)
            changes.append(
                AppliedChange(
                    "set_nice", t.pid, t.create_time,
                    prev=previous, new=requested,
                    detail="; ".join(local_messages), recovery_id=recovery_id,
                    owner=owner,
                )
            )
        if changes:
            self.journal.append({"op": "apply", "action": "set_nice", "pids": [c.pid for c in changes], "ts": time.time()})
            return ActionResult("applied", changes, "; ".join(messages))
        return ActionResult("failed", [], "; ".join(messages) or "set_nice failed", last_code)

    def _set_affinity(self, action: dict, sample: SystemSample, owner: str = "") -> ActionResult:
        info = self.adapter.capabilities().get(Capability.AFFINITY)
        if info.state.value == "unsupported":
            return ActionResult("skipped", [], info.reason or "CPU affinity not supported on this platform",
                                ErrorCode.UNSUPPORTED.value)
        try:
            cpus = [int(c) for c in action.get("cpus", [])]
        except (TypeError, ValueError) as e:
            return ActionResult("failed", [], f"invalid cpu list: {e}",
                                ErrorCode.INVALID_ARGUMENT.value)
        n = cap.cpu_count()
        cpus = [c for c in cpus if 0 <= c < n]
        if not cpus:
            return ActionResult("skipped", [], f"invalid cpu list {action.get('cpus')} for {n} cpus",
                                ErrorCode.INVALID_ARGUMENT.value)
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}",
                                ErrorCode.NO_TARGETS.value)
        changes = []
        for t in targets:
            if not self._target_valid(t):
                return ActionResult("failed", changes, f"pid {t.pid}: stale process identity",
                                    ErrorCode.STALE_TARGET.value)
            read = self.adapter.read_process_state(t.pid)
            if not read.ok or "cpus" not in read.observed:
                return ActionResult("failed", changes,
                                    f"pid {t.pid}: cannot read current affinity",
                                    read.code or ErrorCode.FAILED.value)
            previous, requested = {"cpus": read.observed["cpus"]}, {"cpus": cpus}
            try:
                recovery_id = self._prepare_recovery("set_affinity", t, previous, requested,
                                                     owner=owner)
            except Exception as e:
                return ActionResult("failed", changes,
                                    f"pid {t.pid}: recovery journal prepare failed: {e}",
                                    code_for_exception(e).value)
            result = self.adapter.set_affinity(t.pid, cpus)
            if not result.ok:
                if sorted(result.observed.get("cpus") or []) == sorted(previous["cpus"]):
                    self._abandon_recovery(
                        recovery_id, f"mutation not applied ({result.code}): {result.message}")
                return ActionResult("failed", changes, result.message or f"pid {t.pid}: affinity failed",
                                    result.code)
            try:
                self._mark_applied(recovery_id)
            except Exception:
                pass  # verified applied; prepared record remains recoverable
            changes.append(AppliedChange("set_affinity", t.pid, t.create_time,
                                         prev=previous, new=requested,
                                         recovery_id=recovery_id, owner=owner))
        self.journal.append({"op": "apply", "action": "set_affinity", "pids": [c.pid for c in changes], "ts": time.time()})
        return ActionResult("applied", changes)

    def _suspend(self, action: dict, sample: SystemSample, owner: str = "") -> ActionResult:
        return self._signal_action(action, sample, "SIGSTOP", "suspend", owner=owner)

    def _resume(self, action: dict, sample: SystemSample, owner: str = "") -> ActionResult:
        return self._signal_action(action, sample, "SIGCONT", "resume", owner=owner)

    def _signal_action(self, action: dict, sample: SystemSample, sig_name: str, name: str,
                       owner: str = "") -> ActionResult:
        capability = Capability.SUSPEND if name == "suspend" else Capability.RESUME
        info = self.adapter.capabilities().get(capability)
        if info.state.value == "unsupported":
            return ActionResult("skipped", [],
                                info.reason or f"{name} not supported on this platform",
                                ErrorCode.UNSUPPORTED.value)
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}",
                                ErrorCode.NO_TARGETS.value)
        sig = getattr(signal, sig_name, None)  # lazy: missing on Windows
        changes = []
        for t in targets:
            if not self._target_valid(t):
                return ActionResult("failed", changes, f"pid {t.pid}: stale process identity",
                                    ErrorCode.STALE_TARGET.value)
            if name == "suspend" and t.status == psutil.STATUS_STOPPED:
                continue
            previous = {"status": t.status}
            requested = {"signal": int(sig) if sig is not None else sig_name}
            recovery_id = None
            if name == "suspend":
                try:
                    recovery_id = self._prepare_recovery("suspend", t, previous, requested,
                                                         owner=owner)
                except Exception as e:
                    return ActionResult("failed", changes,
                                        f"pid {t.pid}: recovery journal prepare failed: {e}",
                                        code_for_exception(e).value)
            result = (self.adapter.suspend(t.pid) if name == "suspend"
                      else self.adapter.resume(t.pid))
            if not result.ok:
                if result.code == ErrorCode.UNSUPPORTED.value:
                    # Capability gate fired before any mutation: close the
                    # prepared record and report a structured skip (unless
                    # earlier targets already changed, which stays "failed"
                    # with those changes preserved).
                    if name == "suspend":
                        self._abandon_recovery(
                            recovery_id, f"mutation not applied ({result.code}): {result.message}")
                    status = "skipped" if not changes else "failed"
                    return ActionResult(status, changes, result.message or str(result.code),
                                        result.code)
                if name == "suspend" and result.observed.get("status") == t.status:
                    self._abandon_recovery(
                        recovery_id, f"mutation not applied ({result.code}): {result.message}")
                return ActionResult("failed", changes, result.message or str(result.code),
                                    result.code)
            if name == "suspend":
                try:
                    self._mark_applied(recovery_id)
                except Exception:
                    pass  # signal delivered; prepared record remains recoverable
            changes.append(AppliedChange(name, t.pid, t.create_time,
                                         prev=previous, new=requested,
                                         recovery_id=recovery_id, owner=owner))
        self.journal.append({"op": "apply", "action": name, "pids": [c.pid for c in changes], "ts": time.time()})
        return ActionResult("applied", changes)

    def _cgroup_limit(self, action: dict, sample: SystemSample, owner: str = "") -> ActionResult:
        # Cgroup membership is not behind the platform adapter yet (Linux
        # filesystem path); it is capability-gated here and migrates with
        # the adapter contract in a later step (docs/ARCHITECTURE.md).
        info = self.adapter.capabilities().get(Capability.CGROUP_LIMIT)
        if info.state.value == "unsupported":
            return ActionResult("skipped", [], info.reason or "cgroups not available on this platform",
                                ErrorCode.UNSUPPORTED.value)
        root = "/sys/fs/cgroup"
        group_name = str(action.get("group", "arc_managed"))
        # Restrict group names to a single safe child beneath the cgroup mount.
        if not group_name or group_name in (".", "..") or "/" in group_name or "\\" in group_name:
            return ActionResult("failed", [], "invalid cgroup group name",
                                ErrorCode.INVALID_ARGUMENT.value)
        group_path = os.path.join(root, group_name)
        targets = self.resolve(action, sample)
        if not targets:
            return ActionResult("skipped", [], f"no process matched {action.get('target')}",
                                ErrorCode.NO_TARGETS.value)
        try:
            os.makedirs(group_path, exist_ok=True)
            if "cpu_quota" in action:
                with open(os.path.join(group_path, "cpu.max"), "w") as f:
                    f.write(f"{int(action['cpu_quota'])} 100000")
            if "mem_max" in action:
                with open(os.path.join(group_path, "memory.max"), "w") as f:
                    f.write(str(int(action["mem_max"])))
        except PermissionError as e:
            return ActionResult("skipped", [],
                                f"cgroup setup failed (delegation/permissions required): {e}",
                                ErrorCode.PERMISSION_DENIED.value)
        except (TypeError, ValueError) as e:
            return ActionResult("failed", [], f"invalid cgroup limit value: {e}",
                                ErrorCode.INVALID_ARGUMENT.value)
        except OSError as e:
            return ActionResult("skipped", [], f"cgroup setup failed (delegation/permissions required): {e}",
                                ErrorCode.FAILED.value)

        changes = []
        for target in targets:
            recovery_id = None
            previous = None
            try:
                if not self._target_valid(target):
                    return ActionResult("failed", changes, f"pid {target.pid}: stale process identity",
                                        ErrorCode.STALE_TARGET.value)
                with open(f"/proc/{target.pid}/cgroup", encoding="utf-8") as f:
                    entries = [line.strip() for line in f if line.strip().startswith("0::")]
                if not entries:
                    return ActionResult("failed", changes, f"pid {target.pid}: unified cgroup path unavailable",
                                        ErrorCode.VERIFICATION_FAILED.value)
                original_rel = entries[0][3:].lstrip("/")
                original_path = os.path.realpath(os.path.join(root, original_rel))
                if os.path.commonpath((os.path.realpath(root), original_path)) != os.path.realpath(root):
                    return ActionResult("failed", changes, f"pid {target.pid}: invalid original cgroup path",
                                        ErrorCode.VERIFICATION_FAILED.value)
                previous = {"cgroup_path": original_path}
                requested = {"cgroup_path": group_path}
                recovery_id = self._prepare_recovery("cgroup_limit", target, previous, requested,
                                                     owner=owner)
                with open(os.path.join(group_path, "cgroup.procs"), "w", encoding="utf-8") as f:
                    f.write(str(target.pid))
                try:
                    self._mark_applied(recovery_id)
                except Exception:
                    pass  # membership moved; prepared record remains recoverable
                changes.append(AppliedChange(
                    "cgroup_limit", target.pid, target.create_time,
                    prev=previous, new=requested, recovery_id=recovery_id, owner=owner,
                ))
            except (OSError, ValueError) as e:
                if recovery_id is not None and previous is not None:
                    self._abandon_recovery(
                        recovery_id, f"mutation not applied ({code_for_exception(e).value}): {e}")
                return ActionResult("failed", changes, f"pid {target.pid}: {e}",
                                    code_for_exception(e).value)
        self.journal.append({"op": "apply", "action": "cgroup_limit", "pids": [c.pid for c in changes], "ts": time.time()})
        return ActionResult("applied", changes)

    def _log_only(self, action: dict, sample: SystemSample, owner: str = "") -> ActionResult:
        return ActionResult("applied", [], action.get("message", "log action"))

    # -- restoration -------------------------------------------------------

    def _current_cgroup_path(self, pid: int):
        try:
            with open(f"/proc/{pid}/cgroup", encoding="utf-8") as f:
                entries = [line.strip() for line in f if line.strip().startswith("0::")]
            if not entries:
                return None
            return os.path.realpath(os.path.join("/sys/fs/cgroup", entries[0][3:].lstrip("/")))
        except OSError:
            return None

    def restore(self, change: AppliedChange) -> bool:
        if not change.target_still_valid():
            self.journal.append({"op": "restore", "action": change.action_type, "pid": change.pid, "ts": time.time(), "dead": True})
            return False
        # Verification before restoration: if the process is in a state ARC
        # cannot account for, an external actor owns it now — do not
        # overwrite. The change stays tracked/pending for an operator.
        observed = {}
        read = self.adapter.read_process_state(change.pid)
        if read.ok:
            observed = dict(read.observed)
        if change.action_type == "cgroup_limit":
            current_cgroup = self._current_cgroup_path(change.pid)
            if current_cgroup is not None:
                observed["cgroup_path"] = current_cgroup
        if change.action_type in ("set_nice", "set_affinity", "suspend", "cgroup_limit"):
            if not restore_is_safe(change.action_type, change.prev, change.new, observed):
                self.journal.append({"op": "restore_conflict", "action": change.action_type,
                                     "pid": change.pid, "ts": time.time(),
                                     "code": ErrorCode.EXTERNAL_CONFLICT.value,
                                     "observed": {k: observed.get(k) for k in
                                                  (("nice",) if change.action_type == "set_nice"
                                                   else ("cpus",) if change.action_type == "set_affinity"
                                                   else ("status",) if change.action_type == "suspend"
                                                   else ("cgroup_path",))}})
                return False
        try:
            if change.action_type == "set_nice":
                result = self.adapter.set_nice(change.pid, int(change.prev["nice"]))
                if not result.ok:
                    return False
            elif change.action_type == "set_affinity":
                result = self.adapter.set_affinity(change.pid, change.prev["cpus"])
                if not result.ok:
                    return False
            elif change.action_type == "suspend":
                # Only undo the stop if ARC stopped a process that was running.
                if change.prev.get("status") != psutil.STATUS_STOPPED:
                    result = self.adapter.resume(change.pid)
                    if not result.ok:
                        return False
            elif change.action_type == "resume":
                pass  # resume has no inverse; lifecycle handles ordering
            elif change.action_type == "cgroup_limit":
                original_path = change.prev.get("cgroup_path")
                if not original_path or not os.path.isfile(os.path.join(original_path, "cgroup.procs")):
                    return False
                with open(os.path.join(original_path, "cgroup.procs"), "w", encoding="utf-8") as f:
                    f.write(str(change.pid))
                if self._current_cgroup_path(change.pid) != os.path.realpath(original_path):
                    return False
            else:
                self.journal.append({"op": "restore", "action": change.action_type, "pid": change.pid,
                                     "ts": time.time(), "error": "unknown action type"})
                return False
            tx = self._tx()
            if change.recovery_id is not None and tx is not None:
                tx.mark_restored(change.recovery_id)
            self.journal.append({"op": "restore", "action": change.action_type, "pid": change.pid, "ts": time.time()})
            return True
        except Exception as e:
            self.journal.append({"op": "restore", "action": change.action_type, "pid": change.pid,
                                 "ts": time.time(), "error": str(e),
                                 "code": code_for_exception(e).value})
            return False


def summarize_changes(changes: list) -> list[dict]:
    return [
        {"action": c.action_type, "pid": c.pid, "prev": c.prev, "new": c.new,
         "detail": c.detail, "owner": getattr(c, "owner", "")}
        for c in changes
    ]
