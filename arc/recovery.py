"""Durable recovery journal primitives for ARC.

This module provides the persistence and state-transition layer for the
write-ahead recovery design. It deliberately does not claim that existing OS
executors are crash-safe until each executor records a prepared snapshot
before its corresponding system call.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import psutil


def current_boot_id() -> str:
    """Return a stable boot identifier where the OS exposes one."""
    if sys.platform.startswith("linux"):
        try:
            return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        except OSError:
            pass
    # psutil.boot_time() is available on macOS and Windows. It is not as strong
    # as Linux's kernel UUID, but it distinguishes boots while remaining stable
    # across ARC restarts within the same boot. Process creation time is checked
    # independently before any recovery callback is invoked.
    try:
        boot_time = int(psutil.boot_time())
        if boot_time > 0:
            return f"{sys.platform}:{boot_time}"
    except (OSError, RuntimeError, ValueError):
        pass
    return "unknown"


class RecoveryJournal:
    """SQLite-backed, transactionally durable operation journal."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS operations (
                operation_id TEXT PRIMARY KEY,
                action_type TEXT NOT NULL,
                pid INTEGER NOT NULL,
                process_create_time REAL NOT NULL,
                previous_state TEXT NOT NULL,
                requested_state TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('prepared','applied','restored','abandoned')),
                owner TEXT NOT NULL DEFAULT '',
                boot_id TEXT NOT NULL DEFAULT 'unknown',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_operations_status ON operations(status);
        """)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(operations)")}
        if "boot_id" not in columns:
            self._db.execute("ALTER TABLE operations ADD COLUMN boot_id TEXT NOT NULL DEFAULT 'unknown'")
        if "owner" not in columns:
            self._db.execute("ALTER TABLE operations ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
        self._db.commit()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def prepare(self, *, action_type: str, pid: int, process_create_time: float,
                previous_state: dict[str, Any], requested_state: dict[str, Any],
                owner: str = "") -> str:
        """Durably persist the rollback snapshot before an OS mutation.

        ``owner`` names the accountable source (contract name, operator
        command, ...) so every modification has a clear owner in its receipt.
        """
        op_id = uuid.uuid4().hex
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO operations "
                "(operation_id, action_type, pid, process_create_time, previous_state, "
                "requested_state, status, owner, boot_id, created_at, updated_at, error) "
                "VALUES (?, ?, ?, ?, ?, ?, 'prepared', ?, ?, ?, ?, '')",
                (op_id, action_type, int(pid), float(process_create_time),
                 json.dumps(previous_state, sort_keys=True),
                 json.dumps(requested_state, sort_keys=True), str(owner),
                 current_boot_id(), now, now),
            )
        return op_id

    def mark_applied(self, operation_id: str) -> None:
        self._transition(operation_id, 'prepared', 'applied')

    def mark_restored(self, operation_id: str) -> None:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE operations SET status='restored', updated_at=? "
                "WHERE operation_id=? AND status IN ('prepared','applied')",
                (time.time(), operation_id),
            )
            if cur.rowcount != 1:
                raise ValueError(f"operation {operation_id} is not recoverable")

    def mark_abandoned(self, operation_id: str, reason: str) -> None:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE operations SET status='abandoned', updated_at=?, error=? "
                "WHERE operation_id=? AND status IN ('prepared','applied')",
                (time.time(), str(reason), operation_id),
            )
            if cur.rowcount != 1:
                raise ValueError(f"operation {operation_id} is not recoverable")

    def _transition(self, operation_id: str, old: str, new: str) -> None:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE operations SET status=?, updated_at=? "
                "WHERE operation_id=? AND status=?",
                (new, time.time(), operation_id, old),
            )
            if cur.rowcount != 1:
                raise ValueError(f"operation {operation_id} is not in {old} state")

    @staticmethod
    def _row_to_dict(row) -> dict[str, Any]:
        return {**dict(row), "previous_state": json.loads(row["previous_state"]),
                "requested_state": json.loads(row["requested_state"])}

    def get(self, operation_id: str) -> dict[str, Any] | None:
        """Return the full receipt for one operation, or None."""
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM operations WHERE operation_id=?", (operation_id,)
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def pending(self, owner: str | None = None) -> list[dict[str, Any]]:
        """Return prepared/applied operations in reverse creation order,
        optionally restricted to one owner."""
        with self._lock:
            if owner is None:
                rows = self._db.execute(
                    "SELECT * FROM operations WHERE status IN ('prepared','applied') "
                    "ORDER BY created_at DESC, rowid DESC"
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT * FROM operations WHERE status IN ('prepared','applied') "
                    "AND owner=? ORDER BY created_at DESC, rowid DESC",
                    (owner,),
                ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def recover_pending(self, restore: Callable[[str, int, dict[str, Any]], bool]) -> dict[str, int]:
        """Attempt safe recovery of unfinished operations in reverse order.

        The callback receives action type, PID and the persisted previous state.
        A record is marked restored only when the callback confirms success.
        Identity and boot checks happen before the callback. Unknown boot IDs are
        deliberately not auto-recovered because the original process identity
        cannot be established reliably across a reboot.
        """
        counts = {"restored": 0, "skipped": 0, "failed": 0}
        boot_id = current_boot_id()
        for record in self.pending():
            if record.get("boot_id") in (None, "unknown") or boot_id == "unknown" or record["boot_id"] != boot_id:
                counts["skipped"] += 1
                continue
            try:
                process = psutil.Process(int(record["pid"]))
                if abs(process.create_time() - float(record["process_create_time"])) >= 0.01:
                    counts["skipped"] += 1
                    continue
                if not _current_matches_recorded_state(record, process):
                    # A third state: someone else changed this process after
                    # ARC. Never blindly overwrite it — leave the record
                    # pending for an operator via `arc recovery`.
                    counts["skipped"] += 1
                    continue
                if restore(record["action_type"], int(record["pid"]), record["previous_state"]):
                    self.mark_restored(record["operation_id"])
                    counts["restored"] += 1
                else:
                    counts["failed"] += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError, ValueError, TypeError):
                counts["skipped"] += 1
        return counts

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> "RecoveryJournal":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def _current_matches_recorded_state(record: dict[str, Any], process) -> bool:
    """True if the process is in the state ARC applied or originally found.

    Recovery may safely proceed (idempotently) in either case. A mismatch
    with both means an external actor owns the current state. Unknown
    action types defer to the restore callback, as before.
    """
    action = record.get("action_type")
    previous = record.get("previous_state") or {}
    requested = record.get("requested_state") or {}
    try:
        if action == "set_nice":
            current = process.nice()
            return current in (requested.get("nice"), previous.get("nice"))
        if action == "set_affinity":
            current = sorted(process.cpu_affinity())
            return (current == sorted(requested.get("cpus") or [])
                    or current == sorted(previous.get("cpus") or []))
        if action == "suspend":
            current = process.status()
            return current == psutil.STATUS_STOPPED or current == previous.get("status")
        if action == "cgroup_limit":
            with open(f"/proc/{int(record['pid'])}/cgroup", encoding="utf-8") as f:
                entries = [line.strip() for line in f if line.strip().startswith("0::")]
            if not entries:
                return False
            root = os.path.realpath("/sys/fs/cgroup")
            current = os.path.realpath(os.path.join(root, entries[0][3:].lstrip("/")))
            return current in {requested.get("cgroup_path"), previous.get("cgroup_path")}
    except (psutil.Error, OSError, ValueError, TypeError, KeyError):
        return False
    return True


def restore_process_state(action_type: str, pid: int, previous_state: dict[str, Any]) -> bool:
    """Restore supported process state from a journal snapshot.

    This function is intentionally conservative. Unsupported or ambiguous
    operations return False and remain pending for operator review.
    """
    try:
        process = psutil.Process(pid)
        if action_type == "set_nice":
            target = int(previous_state["nice"])
            process.nice(target)
            return process.nice() == target  # verified, not assumed
        elif action_type == "set_affinity":
            target = [int(cpu) for cpu in previous_state["cpus"]]
            process.cpu_affinity(target)
            return sorted(process.cpu_affinity()) == sorted(target)
        elif action_type == "suspend":
            if previous_state.get("status") != psutil.STATUS_STOPPED:
                import signal
                if not hasattr(signal, "SIGCONT"):
                    return False
                process.send_signal(signal.SIGCONT)
                # The resumed state is not instantaneous on every OS; poll briefly.
                for _ in range(10):
                    if process.status() != psutil.STATUS_STOPPED:
                        break
                    time.sleep(0.05)
                return process.status() != psutil.STATUS_STOPPED
        elif action_type == "cgroup_limit":
            root = os.path.realpath("/sys/fs/cgroup")
            original_path = os.path.realpath(str(previous_state["cgroup_path"]))
            try:
                if os.path.commonpath((root, original_path)) != root:
                    return False
            except ValueError:
                return False
            if not os.path.isfile(os.path.join(original_path, "cgroup.procs")):
                return False
            with open(os.path.join(original_path, "cgroup.procs"), "w", encoding="ascii") as stream:
                stream.write(str(pid))
        else:
            return False
        return True
    except (KeyError, TypeError, ValueError, psutil.Error, OSError):
        return False


class ProcessLock:
    """Cross-platform advisory lock preventing concurrent ARC instances."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path).expanduser()
        self._stream = None

    def acquire(self) -> bool:
        if self._stream is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        try:
            os.chmod(self.path, 0o600)
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                if self.path.stat().st_size == 0:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ImportError):
            stream.close()
            return False
        self._stream = stream
        return True

    def release(self) -> None:
        if self._stream is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._stream.seek(0)
                msvcrt.locking(self._stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._stream.fileno(), fcntl.LOCK_UN)
        finally:
            self._stream.close()
            self._stream = None

    def __enter__(self) -> "ProcessLock":
        if not self.acquire():
            raise RuntimeError("another ARC instance already holds the process lock")
        return self

    def __exit__(self, *_exc) -> None:
        self.release()
