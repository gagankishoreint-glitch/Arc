"""Transaction Manager: ownership-aware facade over the recovery journal.

A *transaction* is one prepared resource modification:

    begin(owner, action, pid, previous, requested) -> prepared
    mark_applied(tx)                                -> applied
    mark_restored(tx) / abandon(tx, reason)         -> terminal

The journal row is the durable receipt: it records the owning contract,
the exact previous/requested state, boot identity and process identity,
so any later process (or operator via ``arc recovery``) can inspect,
retry, or abandon it. Idempotence comes from the journal's guarded
transitions plus verify-before-mutate / verify-after-restore in the
executor: re-running recovery for a record that already matches its
previous state is a no-op success, not an error.
"""

from __future__ import annotations

from typing import Any, Callable, Optional


class TransactionManager:
    def __init__(self, journal):
        self.journal = journal

    # -- lifecycle ------------------------------------------------------------
    def begin(self, *, owner: str = "", action_type: str, pid: int,
              process_create_time: float, previous_state: dict,
              requested_state: dict) -> str:
        """Persist the rollback snapshot BEFORE the OS mutation."""
        return self.journal.prepare(
            action_type=action_type, pid=pid,
            process_create_time=process_create_time,
            previous_state=previous_state, requested_state=requested_state,
            owner=owner)

    def mark_applied(self, operation_id: str) -> None:
        self.journal.mark_applied(operation_id)

    def mark_restored(self, operation_id: str) -> None:
        self.journal.mark_restored(operation_id)

    def abandon(self, operation_id: str, reason: str) -> None:
        """Terminal operator/system decision: this record will not be retried."""
        self.journal.mark_abandoned(operation_id, reason)

    # -- receipts / inspection --------------------------------------------------
    def get(self, operation_id: str) -> Optional[dict[str, Any]]:
        """Full receipt for one operation, or None if it does not exist."""
        return self.journal.get(operation_id)

    def pending(self, owner: str | None = None) -> list[dict[str, Any]]:
        return self.journal.pending(owner=owner)

    # -- recovery ----------------------------------------------------------------
    def recover_pending(self, restore: Callable[[str, int, dict], bool]) -> dict[str, int]:
        return self.journal.recover_pending(restore)
