"""Cross-platform architecture contract tests (tests-first).

Stage A: capability model, error model, adapter contracts, verification,
transaction ownership — the interfaces SystemExecutor/engine will build on.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psutil
import pytest

from arc import platform_compat as cap


@pytest.fixture
def child():
    p = psutil.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    time.sleep(0.15)
    proc = psutil.Process(p.pid)
    before = proc.nice()
    yield p, before
    try:
        p.kill()
        p.wait(timeout=3)
    except (psutil.NoSuchProcess, psutil.TimeoutExpired):
        pass


class TestCapabilityRegistry:
    def test_snapshot_is_structured_and_serializable(self):
        from arc.capability import Capability, CapabilityRegistry

        reg = CapabilityRegistry()
        snap = reg.snapshot()
        assert set(snap) == {c.value for c in Capability}
        json.dumps(snap)
        for info in snap.values():
            assert info["state"] in ("available", "limited", "unsupported")
            assert isinstance(info["requires_privilege"], bool)
        assert reg.get(Capability.PROCESS_SNAPSHOT).state.value == "available"

    def test_detected_registry_matches_host_probes(self):
        from arc.capability import Capability, CapabilityRegistry

        reg = CapabilityRegistry()
        affinity = reg.get(Capability.AFFINITY).state.value
        assert (affinity == "available") == cap.supports_affinity()
        suspend = reg.get(Capability.SUSPEND).state.value
        assert (suspend == "available") == cap.supports_suspend()

    def test_explicit_os_registries(self):
        from arc.capability import Capability, CapabilityRegistry

        win = CapabilityRegistry("windows")
        assert win.get(Capability.SUSPEND).state.value == "unsupported"
        assert win.get(Capability.AFFINITY).state.value == "available"
        assert win.get(Capability.CGROUP_LIMIT).state.value == "unsupported"

        mac = CapabilityRegistry("macos")
        assert mac.get(Capability.AFFINITY).state.value == "unsupported"
        assert mac.get(Capability.CGROUP_LIMIT).state.value == "unsupported"
        assert mac.get(Capability.SUSPEND).state.value == "available"

        linux = CapabilityRegistry("linux")
        expected = "available" if cap.supports_cgroups() else "unsupported"
        # cgroup *availability* of the mount is host-dependent; the simulated
        # linux registry still probes the real mount on this host.
        assert linux.get(Capability.CGROUP_LIMIT).state.value in (expected, "limited")


class TestErrorModel:
    def test_code_for_exception_distinguishes_permission_and_stale(self):
        from arc.errors import ErrorCode, code_for_exception

        assert code_for_exception(PermissionError("denied")) is ErrorCode.PERMISSION_DENIED
        assert code_for_exception(psutil.AccessDenied(pid=1)) is ErrorCode.PERMISSION_DENIED
        assert code_for_exception(psutil.NoSuchProcess(999999, "x")) is ErrorCode.STALE_TARGET
        assert code_for_exception(ValueError("x")) is ErrorCode.INVALID_ARGUMENT
        assert code_for_exception(RuntimeError("x")) is ErrorCode.FAILED

    def test_typed_errors_carry_codes(self):
        from arc.errors import ErrorCode, PermissionDeniedError, UnsupportedCapabilityError

        assert UnsupportedCapabilityError("x").code is ErrorCode.UNSUPPORTED
        assert PermissionDeniedError("x").code is ErrorCode.PERMISSION_DENIED


class TestAdapters:
    def test_detect_adapter_matches_platform_family(self):
        from arc.adapters import detect_adapter
        from arc.capability import Capability

        adapter = detect_adapter()
        assert adapter.os_name in ("windows", "macos", "linux")
        info = adapter.capabilities().get(Capability.PROCESS_SNAPSHOT)
        assert info.state.value == "available"

    def test_windows_suspend_is_structured_unsupported(self):
        from arc.adapters import WindowsPlatformAdapter
        from arc.errors import ErrorCode

        result = WindowsPlatformAdapter().suspend(999999)
        assert result.ok is False
        assert result.code == ErrorCode.UNSUPPORTED.value

    def test_macos_affinity_is_structured_unsupported(self):
        from arc.adapters import MacOSPlatformAdapter
        from arc.errors import ErrorCode

        result = MacOSPlatformAdapter().set_affinity(999999, [0])
        assert result.ok is False
        assert result.code == ErrorCode.UNSUPPORTED.value

    def test_missing_process_is_distinguishable(self):
        from arc.adapters import PosixPlatformAdapter
        from arc.errors import ErrorCode

        result = PosixPlatformAdapter().read_process_state(999999999)
        assert result.ok is False
        assert result.code == ErrorCode.STALE_TARGET.value

    def test_nice_set_is_verified_by_readback(self, child):
        from arc.adapters import PosixPlatformAdapter

        proc, before = child
        if before >= 19:
            pytest.skip("no headroom to deprioritise")
        adapter = PosixPlatformAdapter()
        result = adapter.set_nice(proc.pid, before + 1)
        assert result.ok is True
        assert psutil.Process(proc.pid).nice() == before + 1
        read = adapter.read_process_state(proc.pid)
        assert read.ok is True
        assert read.observed["nice"] == before + 1
        assert read.observed["create_time"] == pytest.approx(
            psutil.Process(proc.pid).create_time())

    def test_unprivileged_raise_is_permission_denied_not_unsupported(self, child):
        from arc.adapters import PosixPlatformAdapter
        from arc.errors import ErrorCode

        if cap.can_raise_priority():
            pytest.skip("running privileged")
        proc, before = child
        if before <= -5:
            pytest.skip("already raised")
        result = PosixPlatformAdapter().set_nice(proc.pid, -5)
        assert result.ok is False
        assert result.code == ErrorCode.PERMISSION_DENIED.value


class TestVerification:
    def test_restore_safe_accepts_prev_or_new_rejects_third_state(self):
        from arc.verification import restore_is_safe

        assert restore_is_safe("set_nice", {"nice": 0}, {"nice": 10}, {"nice": 10}) is True
        assert restore_is_safe("set_nice", {"nice": 0}, {"nice": 10}, {"nice": 0}) is True
        assert restore_is_safe("set_nice", {"nice": 0}, {"nice": 10}, {"nice": 5}) is False

    def test_restore_safe_affinity_compares_as_sets(self):
        from arc.verification import restore_is_safe

        assert restore_is_safe("set_affinity", {"cpus": [0, 1]}, {"cpus": [0]},
                               {"cpus": [0]}) is True
        assert restore_is_safe("set_affinity", {"cpus": [0, 1]}, {"cpus": [0]},
                               {"cpus": [1]}) is False

    def test_restore_safe_suspend_accepts_stopped_or_prev(self):
        from arc.verification import restore_is_safe

        assert restore_is_safe("suspend", {"status": "running"}, {"signal": 19},
                               {"status": "stopped"}) is True
        assert restore_is_safe("suspend", {"status": "running"}, {"signal": 19},
                               {"status": "running"}) is True
        assert restore_is_safe("suspend", {"status": "running"}, {"signal": 19},
                               {"status": "zombie"}) is False


class TestTransactions:
    def _begin(self, tm, owner="compile-boost", pid=4242):
        return tm.begin(owner=owner, action_type="set_nice", pid=pid,
                        process_create_time=1.0,
                        previous_state={"nice": 0}, requested_state={"nice": 10})

    def test_owner_scoped_pending_and_receipt(self, tmp_path):
        from arc.recovery import RecoveryJournal
        from arc.transactions import TransactionManager

        journal = RecoveryJournal(tmp_path / "r.sqlite3")
        tm = TransactionManager(journal)
        op = self._begin(tm)
        self._begin(tm, owner="other", pid=777)
        receipt = tm.get(op)
        assert receipt["owner"] == "compile-boost"
        assert receipt["status"] == "prepared"
        assert receipt["previous_state"] == {"nice": 0}
        assert len(tm.pending(owner="compile-boost")) == 1
        assert len(tm.pending(owner="other")) == 1
        assert len(tm.pending()) == 2
        tm.mark_applied(op)
        assert tm.get(op)["status"] == "applied"
        tm.mark_restored(op)
        assert tm.get(op)["status"] == "restored"
        assert [r for r in tm.pending() if r["operation_id"] == op] == []
        journal.close()

    def test_abandon_persists_reason(self, tmp_path):
        from arc.recovery import RecoveryJournal
        from arc.transactions import TransactionManager

        journal = RecoveryJournal(tmp_path / "r.sqlite3")
        tm = TransactionManager(journal)
        op = self._begin(tm)
        tm.abandon(op, "verified manually: process exited in 2025")
        receipt = tm.get(op)
        assert receipt["status"] == "abandoned"
        assert "verified manually" in receipt["error"]
        assert tm.get("no-such-id") is None
        journal.close()


class TestExecutorArchitecture:
    def test_unsupported_capability_is_structured(self, child):
        from arc.actions import SystemExecutor
        from arc.adapters import MacOSPlatformAdapter
        from arc.errors import ErrorCode
        from arc.monitors import RealMonitor

        proc, _before = child
        result = SystemExecutor(adapter=MacOSPlatformAdapter()).apply(
            {"type": "set_affinity", "target": {"pid": proc.pid}, "cpus": [0]},
            RealMonitor().sample())
        assert result.status == "skipped"
        assert result.code == ErrorCode.UNSUPPORTED.value

    def test_owner_recorded_in_change_and_journal(self, child, tmp_path):
        from arc.actions import SystemExecutor
        from arc.monitors import RealMonitor
        from arc.recovery import RecoveryJournal

        proc, before = child
        if before >= 19:
            pytest.skip("no headroom")
        journal = RecoveryJournal(tmp_path / "r.sqlite3")
        ex = SystemExecutor(recovery_journal=journal)
        result = ex.apply(
            {"type": "set_nice", "target": {"pid": proc.pid}, "nice": before + 1},
            RealMonitor().sample(), owner="my-contract")
        assert result.status == "applied"
        change = result.changes[0]
        assert change.owner == "my-contract"
        pending = journal.pending()
        assert len(pending) == 1
        assert pending[0]["owner"] == "my-contract"
        ex.restore(change)
        journal.close()

    def test_restore_does_not_overwrite_external_change(self, child):
        from arc.actions import SystemExecutor
        from arc.monitors import RealMonitor

        proc, before = child
        if before + 2 > 19:
            pytest.skip("no headroom")
        ex = SystemExecutor()
        result = ex.apply(
            {"type": "set_nice", "target": {"pid": proc.pid}, "nice": before + 1},
            RealMonitor().sample())
        assert result.status == "applied"
        change = result.changes[0]
        psutil.Process(proc.pid).nice(before + 2)  # someone else now owns this knob
        assert ex.restore(change) is False
        assert psutil.Process(proc.pid).nice() == before + 2  # untouched
        assert any(j.get("op") == "restore_conflict" for j in ex.journal)

    def test_engine_stamps_owner_on_legacy_executor_changes(self):
        from arc.actions import ActionResult, AppliedChange, BaseExecutor
        from arc.contracts import validate_contract_dict
        from arc.engine import ArcEngine
        from arc.events import BatteryInfo, ProcessInfo, SystemSample
        from arc.logger import ExecutionLog

        class LegacyExecutor(BaseExecutor):
            def apply(self, action, sample):  # pre-owner signature
                change = AppliedChange("set_nice", 5150, 1.0,
                                       {"nice": 0}, {"nice": 10})
                return ActionResult("applied", [change])

        contract = validate_contract_dict({
            "name": "owned-contract",
            "trigger": {"type": "process_appears", "match": "worker"},
            "actions": [{"type": "set_nice", "target": {"match": "worker"}, "nice": 10}],
        })
        eng = ArcEngine([contract], monitor=object(), executor=LegacyExecutor(),
                        log=ExecutionLog(echo=False))
        proc = ProcessInfo(pid=5150, name="worker", cmdline="worker",
                           cpu_percent=1.0, mem_percent=0.1, nice=0,
                           status="running", create_time=1.0)
        eng.last_sample = SystemSample(time.time(), 0, 0, 0,
                                       BatteryInfo(None, None), [proc])
        eng._activate(eng.contracts[0], time.time())
        assert eng.contracts[0].applied_changes[0].owner == "owned-contract"


class TestRecoveryConflict:
    def test_recovery_skips_third_state_and_stays_pending(self, child, tmp_path):
        from arc.recovery import RecoveryJournal, current_boot_id, restore_process_state

        if current_boot_id() == "unknown":
            pytest.skip("boot identity unavailable")
        proc, before = child
        if before + 2 > 19:
            pytest.skip("no headroom")
        journal = RecoveryJournal(tmp_path / "r.sqlite3")
        process = psutil.Process(proc.pid)
        op = journal.prepare(action_type="set_nice", pid=proc.pid,
                             process_create_time=process.create_time(),
                             previous_state={"nice": before},
                             requested_state={"nice": before + 1}, owner="c")
        process.nice(before + 1)
        journal.mark_applied(op)
        process.nice(before + 2)  # external actor moved it again
        report = journal.recover_pending(restore_process_state)
        assert report["restored"] == 0
        assert len(journal.pending()) == 1
        assert psutil.Process(proc.pid).nice() == before + 2
        journal.close()

    def test_recovery_restores_when_current_matches_requested(self, child, tmp_path):
        from arc.recovery import RecoveryJournal, current_boot_id, restore_process_state

        if current_boot_id() == "unknown" or not cap.can_raise_priority():
            pytest.skip("needs boot id and privilege to restore lower nice")
        proc, before = child
        if before + 1 > 19:
            pytest.skip("no headroom")
        journal = RecoveryJournal(tmp_path / "r.sqlite3")
        process = psutil.Process(proc.pid)
        op = journal.prepare(action_type="set_nice", pid=proc.pid,
                             process_create_time=process.create_time(),
                             previous_state={"nice": before},
                             requested_state={"nice": before + 1})
        process.nice(before + 1)
        journal.mark_applied(op)
        report = journal.recover_pending(restore_process_state)
        assert report["restored"] == 1
        assert journal.pending() == []
        assert psutil.Process(proc.pid).nice() == before
        journal.close()


def test_status_prints_structured_capabilities(capsys):
    from arc.cli import main

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "structured" in out
    assert "affinity" in out
