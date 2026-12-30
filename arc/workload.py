"""Supervised workload execution: ``arc run -- <command>``.

Lifecycle (each step is recorded in the receipt):

1. spawn the workload in its own process group/session,
2. establish identity (pid + create_time, via the platform adapter),
3. capture original resource state,
4. apply supported, authorized policies — each as an owned, journaled
   transaction (workload priority by default; foreground protection is
   opt-in because it modifies *other* processes),
5. monitor until exit / interruption / timeout,
6. restore every applied change in reverse order, verifying each,
7. write a JSON execution receipt to the log directory.

Outcome vocabulary (never inflated): policies are
``applied|skipped|unsupported|failed``; restorations are
``restored|restoration_unverified|recovery_required``. A restoration is
``restored`` only when the previous state was verified by read-back — or
when the target process provably exited (the modification died with it,
and a reused pid is never touched). Anything uncertain stays pending in
the recovery journal for ``arc recover``.

ARC's own lines go to stderr so the workload's stdout stays clean.
"""

from __future__ import annotations

import dataclasses
import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Optional

from .adapters import AdapterResult, detect_adapter
from .capability import CapabilityRegistry
from .errors import ErrorCode, code_for_exception
from .transactions import TransactionManager
from .verification import restore_is_safe


@dataclasses.dataclass
class PolicyOutcome:
    policy: str
    action: str
    pid: int
    status: str  # applied | skipped | unsupported | failed
    code: str = ""
    message: str = ""
    prev: dict = dataclasses.field(default_factory=dict)
    new: dict = dataclasses.field(default_factory=dict)
    transaction_id: str = ""


@dataclasses.dataclass
class RestorationOutcome:
    policy: str
    action: str
    pid: int
    status: str  # restored | restoration_unverified | recovery_required
    code: str = ""
    message: str = ""
    transaction_id: str = ""
    restored_to: dict = dataclasses.field(default_factory=dict)


_POLICY_LABELS = {"applied": "Applied", "skipped": "Skipped",
                  "unsupported": "Unsupported", "failed": "Failed"}
_RESTORE_LABELS = {"restored": "Restored",
                   "restoration_unverified": "Restoration unverified",
                   "recovery_required": "Recovery required"}


def receipt_exit_code(receipt: dict) -> int:
    """CLI exit code for a finished workload receipt.

    Priority: spawn failure (1) > interruption (130/143) > timeout (124)
    > the workload's own non-zero exit > unresolved restoration (3) > 0.
    """
    if receipt.get("spawn_error"):
        return 1
    sig = receipt.get("interruption_signal")
    if sig:
        return 128 + int(sig)
    if receipt.get("timed_out"):
        return 124
    exit_code = receipt.get("exit_code")
    if exit_code:
        return int(exit_code) if int(exit_code) > 0 else 128 + abs(int(exit_code))
    unresolved = [r for r in receipt.get("restorations", [])
                  if r.get("status") in ("restoration_unverified", "recovery_required")]
    return 3 if unresolved else 0


class WorkloadRunner:
    def __init__(self, command: list, adapter=None, journal=None,
                 log_dir: str = "logs", protect_foreground: bool = False,
                 foreground_min_cpu: float = 50.0, foreground_limit: int = 3,
                 workload_nice: int = -5, duration: Optional[float] = None,
                 poll_interval: float = 0.1, terminate_grace: float = 2.0,
                 sampler=None, popen_factory=None, echo: bool = True):
        if not command:
            raise ValueError("workload command must not be empty")
        self.command = [str(c) for c in command]
        self.adapter = adapter if adapter is not None else detect_adapter()
        self.journal = journal
        self.log_dir = log_dir
        self.protect_foreground = protect_foreground
        self.foreground_min_cpu = float(foreground_min_cpu)
        self.foreground_limit = int(foreground_limit)
        self.workload_nice = int(workload_nice)
        self.duration = duration
        self.poll_interval = max(0.01, float(poll_interval))
        self.terminate_grace = max(0.0, float(terminate_grace))
        self._sampler = sampler
        self._popen_factory = popen_factory or subprocess.Popen
        self.echo = echo

        self._child = None
        self._stop = threading.Event()
        self._interruption_signal: Optional[int] = None
        self._timed_out = False
        self._policies: list = []
        self._applied: list = []  # undo records, in application order
        self._tx = TransactionManager(journal) if journal is not None else None

    # -- public control --------------------------------------------------------
    def request_stop(self, signum: int = signal.SIGINT) -> None:
        self._interruption_signal = int(signum)
        self._stop.set()

    stop = request_stop

    # -- logging ----------------------------------------------------------------
    def _say(self, line: str) -> None:
        if self.echo:
            print(line, file=sys.stderr, flush=True)

    def _policy_line(self, o: PolicyOutcome) -> None:
        label = _POLICY_LABELS.get(o.status, o.status)
        parts = [f"[{label}] {o.policy}: {o.action} pid={o.pid}"]
        if o.prev and o.new:
            diff = ", ".join(f"{k} {o.prev.get(k)} -> {o.new.get(k)}"
                             for k in sorted(set(o.prev) & set(o.new))
                             if o.prev.get(k) != o.new.get(k))
            if diff:
                parts.append(diff)
        if o.code:
            parts.append(f"({o.code})")
        if o.message:
            parts.append(o.message)
        self._say(" ".join(parts))

    def _restore_line(self, o: RestorationOutcome) -> None:
        label = _RESTORE_LABELS.get(o.status, o.status)
        parts = [f"[{label}] {o.policy}: {o.action} pid={o.pid}"]
        if o.code:
            parts.append(f"({o.code})")
        if o.message:
            parts.append(o.message)
        self._say(" ".join(parts))

    # -- transaction helpers ------------------------------------------------------
    def _tx_begin(self, action, pid, create_time, previous, requested):
        if self._tx is None:
            return None
        return self._tx.begin(owner="arc-run", action_type=action, pid=pid,
                              process_create_time=create_time,
                              previous_state=previous, requested_state=requested)

    def _tx_mark_applied(self, tx_id, outcome: PolicyOutcome) -> None:
        if tx_id is None or self._tx is None:
            return
        try:
            self._tx.mark_applied(tx_id)
        except Exception as e:
            outcome.message = (outcome.message + " " if outcome.message else "") + \
                f"(journal mark_applied failed: {e}; record remains prepared)"

    def _tx_abandon(self, tx_id, reason) -> None:
        if tx_id is None or self._tx is None:
            return
        try:
            self._tx.abandon(tx_id, reason)
        except Exception:
            pass

    def _tx_mark_restored(self, tx_id) -> bool:
        if tx_id is None or self._tx is None:
            return True
        try:
            self._tx.mark_restored(tx_id)
            return True
        except Exception:
            return False

    # -- policies -------------------------------------------------------------------
    def _identity_matches(self, pid: int, create_time) -> bool:
        read = self.adapter.read_process_state(pid)
        if not read.ok:
            return False
        created = read.observed.get("create_time")
        return created is not None and abs(created - float(create_time)) < 0.01

    def _apply_set_nice(self, policy: str, pid: int, create_time, desired: int) -> PolicyOutcome:
        outcome = PolicyOutcome(policy=policy, action="set_nice", pid=pid,
                                status="skipped")
        read = self.adapter.read_process_state(pid)
        if not read.ok:
            outcome.code = read.code or ErrorCode.STALE_TARGET.value
            outcome.message = read.message or "process not found"
            self._policy_line(outcome)
            return outcome
        if create_time is not None and not self._identity_matches(pid, create_time):
            outcome.code = ErrorCode.STALE_TARGET.value
            outcome.message = "process identity changed (pid reuse?)"
            self._policy_line(outcome)
            return outcome
        prev_nice = read.observed.get("nice")
        if prev_nice is None:
            outcome.status = "failed"
            outcome.code = ErrorCode.VERIFICATION_FAILED.value
            outcome.message = "cannot read current nice value"
            self._policy_line(outcome)
            return outcome
        outcome.prev = {"nice": prev_nice}
        outcome.new = {"nice": int(desired)}
        if int(desired) == prev_nice:
            outcome.code = ErrorCode.NO_CHANGE.value
            outcome.message = f"already at nice {prev_nice}"
            self._policy_line(outcome)
            return outcome
        try:
            tx_id = self._tx_begin("set_nice", pid, read.observed.get("create_time", create_time),
                                   outcome.prev, outcome.new)
        except Exception as e:
            outcome.status = "failed"
            outcome.code = code_for_exception(e).value
            outcome.message = f"recovery journal prepare failed: {e}"
            self._policy_line(outcome)
            return outcome
        outcome.transaction_id = tx_id or ""
        result = self.adapter.set_nice(pid, int(desired))
        if not result.ok:
            if result.observed.get("nice") == prev_nice:
                self._tx_abandon(tx_id, f"mutation not applied ({result.code}): {result.message}")
            outcome.code = result.code
            outcome.message = result.message
            if result.code == ErrorCode.UNSUPPORTED.value:
                outcome.status = "unsupported"
            elif result.code in (ErrorCode.PERMISSION_DENIED.value,
                                 ErrorCode.STALE_TARGET.value,
                                 ErrorCode.NO_CHANGE.value):
                outcome.status = "skipped"
            else:
                outcome.status = "failed"
            self._policy_line(outcome)
            return outcome
        self._tx_mark_applied(tx_id, outcome)
        outcome.status = "applied"
        self._applied.append({
            "policy": policy, "action": "set_nice", "pid": pid,
            "create_time": read.observed.get("create_time", create_time),
            "prev": dict(outcome.prev), "new": dict(outcome.new),
            "transaction_id": tx_id or "",
        })
        self._policy_line(outcome)
        return outcome

    def _apply_foreground_protection(self) -> list:
        outcomes = []
        try:
            sampler = self._sampler
            if sampler is None:
                from .monitors import RealMonitor

                sampler = RealMonitor().sample
            sample = sampler()
        except Exception as e:
            outcome = PolicyOutcome(policy="foreground-protection", action="sample",
                                    pid=0, status="failed",
                                    code=code_for_exception(e).value,
                                    message=f"process scan failed: {e}")
            self._policy_line(outcome)
            return [outcome]
        own = {os.getpid()}
        if self._child is not None:
            own.add(self._child.pid)
        candidates = [p for p in sample.procs
                      if p.pid not in own and p.cpu_percent >= self.foreground_min_cpu]
        candidates.sort(key=lambda p: p.cpu_percent, reverse=True)
        for proc in candidates[:self.foreground_limit]:
            desired = min(19, (proc.nice if proc.nice is not None else 0) + 10)
            outcomes.append(self._apply_set_nice(
                "foreground-protection", proc.pid, proc.create_time, desired))
        if not candidates:
            outcome = PolicyOutcome(policy="foreground-protection", action="set_nice",
                                    pid=0, status="skipped",
                                    code=ErrorCode.NO_TARGETS.value,
                                    message=f"no other process at >= {self.foreground_min_cpu:.0f}% CPU")
            self._policy_line(outcome)
            outcomes.append(outcome)
        return outcomes

    # -- restoration ------------------------------------------------------------------
    def _restore_record(self, record: dict) -> RestorationOutcome:
        outcome = RestorationOutcome(
            policy=record["policy"], action=record["action"], pid=record["pid"],
            status="restoration_unverified", transaction_id=record.get("transaction_id", ""),
            restored_to=dict(record["prev"]))
        read = self.adapter.read_process_state(record["pid"])
        expected_create = record.get("create_time")
        identity_gone = (
            (not read.ok and read.code == ErrorCode.STALE_TARGET.value)
            or (read.ok and expected_create is not None
                and read.observed.get("create_time") is not None
                and abs(read.observed["create_time"] - float(expected_create)) >= 0.01))
        if identity_gone:
            if self._tx_mark_restored(outcome.transaction_id):
                outcome.status = "restored"
                outcome.message = "target exited; modification ended with the process"
            else:
                outcome.code = ErrorCode.FAILED.value
                outcome.message = "target exited but journal update failed"
            self._restore_line(outcome)
            return outcome
        if not read.ok:
            outcome.code = read.code or ErrorCode.FAILED.value
            outcome.message = read.message or "cannot verify current state"
            self._restore_line(outcome)
            return outcome
        if not restore_is_safe(record["action"], record["prev"], record["new"], read.observed):
            outcome.status = "recovery_required"
            outcome.code = ErrorCode.EXTERNAL_CONFLICT.value
            keys = [k for k in record["prev"] if k in read.observed]
            outcome.message = ("external change detected; left untouched. "
                               + ", ".join(f"{k}={read.observed.get(k)}" for k in keys))
            self._restore_line(outcome)
            return outcome
        target = record["prev"]
        if record["action"] == "set_nice":
            result = self.adapter.set_nice(record["pid"], int(target["nice"]))
        else:  # pragma: no cover - v1 records only set_nice
            result = AdapterResult.failure(ErrorCode.UNSUPPORTED, record["action"])
        if not result.ok:
            outcome.code = result.code
            outcome.message = result.message or "restore mutation failed"
            self._restore_line(outcome)
            return outcome
        verify = self.adapter.read_process_state(record["pid"])
        if not verify.ok or verify.observed.get("nice") != target.get("nice"):
            outcome.code = ErrorCode.VERIFICATION_FAILED.value
            outcome.message = (f"read-back nice={verify.observed.get('nice')!r} "
                               f"!= restored target {target.get('nice')!r}")
            self._restore_line(outcome)
            return outcome
        if not self._tx_mark_restored(outcome.transaction_id):
            outcome.code = ErrorCode.FAILED.value
            outcome.message = "state restored but journal record could not be closed"
            self._restore_line(outcome)
            return outcome
        outcome.status = "restored"
        self._restore_line(outcome)
        return outcome

    # -- process control ---------------------------------------------------------------
    def _spawn(self):
        kwargs = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True
        elif os.name == "nt":  # pragma: no cover - Windows branch
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        return self._popen_factory(self.command, **kwargs)

    def _signal_group(self, signum):
        proc = self._child
        if proc is None:
            return
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(proc.pid), signum)
            elif signum == signal.SIGTERM:  # pragma: no cover - Windows branch
                proc.terminate()
            else:  # pragma: no cover - Windows branch
                proc.kill()
        except Exception:
            try:
                if signum == signal.SIGKILL:
                    proc.kill()
                else:
                    proc.terminate()
            except Exception:
                pass

    def _terminate_child(self):
        self._signal_group(signal.SIGTERM)
        try:
            self._child.wait(timeout=self.terminate_grace)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            return
        self._signal_group(signal.SIGKILL)
        try:
            self._child.wait(timeout=max(1.0, self.terminate_grace))
        except Exception:
            pass

    def _install_signal_handlers(self):
        """Return a restore callable. Only valid on the main thread."""
        previous = {}
        if threading.current_thread() is not threading.main_thread():
            return lambda: None

        def handler(signum, _frame):
            self.request_stop(signum=signum)

        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                previous[sig] = signal.getsignal(sig)
                signal.signal(sig, handler)
            except (ValueError, OSError):
                previous.pop(sig, None)

        def restore():
            for sig, old in previous.items():
                try:
                    signal.signal(sig, old)
                except (ValueError, OSError):
                    pass

        return restore

    # -- main ---------------------------------------------------------------------------
    def run(self) -> dict:
        started_at = time.time()
        started_mono = time.monotonic()
        receipt = {
            "version": 1,
            "command": list(self.command),
            "pid": None,
            "create_time": None,
            "adapter": getattr(self.adapter, "os_name", "unknown"),
            "capabilities": self.adapter.capabilities().snapshot(),
            "started_at": started_at,
            "ended_at": None,
            "duration_sec": None,
            "exit_code": None,
            "interrupted": False,
            "interruption_signal": None,
            "timed_out": False,
            "spawn_error": "",
            "original_state": {},
            "policies": self._policies,
            "restorations": [],
        }
        restore_handlers = self._install_signal_handlers()
        self._say(f"[ARC] running {self.command!r} (adapter={receipt['adapter']})")
        try:
            try:
                self._child = self._spawn()
            except Exception as e:
                receipt["spawn_error"] = f"{type(e).__name__}: {e}"
                self._say(f"[Failed] spawn: {receipt['spawn_error']}")
                return self._finish(receipt, started_at, started_mono)

            read = self.adapter.read_process_state(self._child.pid)
            if read.ok:
                receipt["pid"] = self._child.pid
                receipt["create_time"] = read.observed.get("create_time")
                receipt["original_state"] = dict(read.observed)

            if receipt["create_time"] is not None:
                self._policies.append(self._apply_set_nice(
                    "workload-priority", self._child.pid,
                    receipt["create_time"], self.workload_nice))
            else:
                outcome = PolicyOutcome(policy="workload-priority", action="set_nice",
                                        pid=self._child.pid or 0, status="skipped",
                                        code=ErrorCode.STALE_TARGET.value,
                                        message="workload identity unavailable (already exited?)")
                self._policy_line(outcome)
                self._policies.append(outcome)

            if self.protect_foreground:
                self._policies.extend(self._apply_foreground_protection())

            deadline = (started_mono + self.duration) if self.duration else None
            while True:
                if self._child.poll() is not None:
                    break
                if self._stop.is_set():
                    receipt["interrupted"] = True
                    receipt["interruption_signal"] = self._interruption_signal
                    self._terminate_child()
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    receipt["timed_out"] = True
                    self._terminate_child()
                    break
                time.sleep(self.poll_interval)

            try:
                receipt["exit_code"] = self._child.poll()
                if receipt["exit_code"] is None:
                    receipt["exit_code"] = self._child.wait(timeout=2)
            except Exception:
                receipt["exit_code"] = self._child.returncode

            restorations = [self._restore_record(rec)
                            for rec in reversed(self._applied)]
            receipt["restorations"] = [dataclasses.asdict(r) for r in restorations]
            return self._finish(receipt, started_at, started_mono)
        finally:
            restore_handlers()

    def _finish(self, receipt: dict, started_at: float, started_mono: float) -> dict:
        receipt["ended_at"] = time.time()
        receipt["duration_sec"] = round(time.monotonic() - started_mono, 3)
        receipt["policies"] = [dataclasses.asdict(p) for p in self._policies]
        path = self._write_receipt(receipt)
        unresolved = [r for r in receipt["restorations"]
                      if r["status"] in ("restoration_unverified", "recovery_required")]
        if receipt["spawn_error"]:
            self._say(f"[Failed] workload could not start; receipt: {path}")
        else:
            self._say(f"[ARC] finished exit={receipt['exit_code']} "
                      f"in {receipt['duration_sec']:.1f}s; receipt: {path}")
        if unresolved:
            self._say(f"[Recovery required] {len(unresolved)} restoration(s) unresolved; "
                      "inspect with `arc recover status`")
        return receipt

    def _write_receipt(self, receipt: dict) -> str:
        os.makedirs(self.log_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(receipt["started_at"]))
        name = f"arc-run-{stamp}-{os.getpid()}.json"
        path = os.path.join(self.log_dir, name)
        receipt["receipt_file"] = name
        with open(path, "w", encoding="utf-8") as f:
            json.dump(receipt, f, indent=2, default=str)
        return path
