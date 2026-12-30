import pytest

from arc.recovery import RecoveryJournal


def make_journal(tmp_path):
    return RecoveryJournal(tmp_path / "state" / "recovery.sqlite3")


def test_prepare_is_persisted_and_reopened(tmp_path):
    path = tmp_path / "recovery.sqlite3"
    journal = RecoveryJournal(path)
    op = journal.prepare(action_type="set_nice", pid=123, process_create_time=10.5,
                         previous_state={"nice": 0}, requested_state={"nice": 5})
    journal.close()
    reopened = RecoveryJournal(path)
    records = reopened.pending()
    assert len(records) == 1
    assert records[0]["operation_id"] == op
    assert records[0]["previous_state"] == {"nice": 0}
    assert records[0]["status"] == "prepared"
    reopened.close()


def test_state_transitions_are_enforced(tmp_path):
    journal = make_journal(tmp_path)
    op = journal.prepare(action_type="set_nice", pid=1, process_create_time=1.0,
                         previous_state={"nice": 0}, requested_state={"nice": 4})
    journal.mark_applied(op)
    assert journal.pending()[0]["status"] == "applied"
    journal.mark_restored(op)
    assert journal.pending() == []
    with pytest.raises(ValueError):
        journal.mark_restored(op)
    journal.close()


def test_abandoned_operation_is_not_retried(tmp_path):
    journal = make_journal(tmp_path)
    op = journal.prepare(action_type="set_affinity", pid=2, process_create_time=2.0,
                         previous_state={"cpus": [0, 1]}, requested_state={"cpus": [0]})
    journal.mark_abandoned(op, "process identity changed")
    assert journal.pending() == []
    journal.close()


def test_recovery_callback_marks_record_only_after_success(tmp_path):
    import os
    import psutil
    from arc.recovery import current_boot_id

    journal = make_journal(tmp_path)
    process = psutil.Process(os.getpid())
    op = journal.prepare(action_type="set_nice", pid=process.pid,
                         process_create_time=process.create_time(),
                         previous_state={"nice": process.nice()}, requested_state={"nice": process.nice() + 1})
    called = []
    result = journal.recover_pending(lambda action, pid, previous: called.append((action, pid)) or True)
    if current_boot_id() != "unknown":
        assert result["restored"] == 1
        assert called == [("set_nice", process.pid)]
        assert journal.pending() == []
    else:
        assert result["skipped"] == 1
        assert journal.pending()[0]["operation_id"] == op
    journal.close()


def test_recovery_failure_remains_pending(tmp_path):
    import os
    import psutil
    from arc.recovery import current_boot_id

    journal = make_journal(tmp_path)
    process = psutil.Process(os.getpid())
    journal.prepare(action_type="set_nice", pid=process.pid,
                    process_create_time=process.create_time(),
                    previous_state={"nice": process.nice()}, requested_state={"nice": process.nice()})
    result = journal.recover_pending(lambda *_args: False)
    if current_boot_id() != "unknown":
        assert result["failed"] == 1
        assert len(journal.pending()) == 1
    journal.close()


def test_process_lock_excludes_second_instance(tmp_path):
    from arc.recovery import ProcessLock

    path = tmp_path / "arc.lock"
    first, second = ProcessLock(path), ProcessLock(path)
    assert first.acquire()
    assert not second.acquire()
    first.release()
    assert second.acquire()
    second.release()


def test_executor_journals_nice_before_mutation_and_restoration(tmp_path):
    import os
    import time
    import psutil
    from arc.actions import SystemExecutor
    from arc.monitors import RealMonitor

    child = psutil.Popen([__import__("sys").executable, "-c", "import time; time.sleep(30)"])
    time.sleep(0.15)
    journal = make_journal(tmp_path)
    executor = SystemExecutor(recovery_journal=journal)
    try:
        before = psutil.Process(child.pid).nice()
        sample = RealMonitor().sample()
        # Use a no-op value so restoration is testable without CAP_SYS_NICE.
        result = executor.apply({"type": "set_nice", "target": {"pid": child.pid}, "nice": before}, sample)
        change = next(item for item in result.changes if item.pid == child.pid)
        assert change.recovery_id
        pending = journal.pending()
        assert len(pending) == 1
        assert pending[0]["status"] == "applied"
        assert pending[0]["previous_state"] == {"nice": before}
        assert executor.restore(change)
        assert psutil.Process(child.pid).nice() == before
        assert journal.pending() == []
    finally:
        child.kill()
        child.wait()
        journal.close()


def test_failed_journal_prepare_prevents_nice_mutation(tmp_path):
    import time
    import psutil
    from arc.actions import SystemExecutor
    from arc.monitors import RealMonitor

    class BrokenJournal:
        def prepare(self, **_kwargs):
            raise OSError("journal unavailable")

    child = psutil.Popen([__import__("sys").executable, "-c", "import time; time.sleep(30)"])
    time.sleep(0.15)
    try:
        process = psutil.Process(child.pid)
        before = process.nice()
        result = SystemExecutor(recovery_journal=BrokenJournal()).apply(
            {"type": "set_nice", "target": {"pid": child.pid}, "nice": min(19, before + 1)},
            RealMonitor().sample(),
        )
        assert result.status == "failed"
        assert process.nice() == before
    finally:
        child.kill()
        child.wait()


def test_executor_journals_affinity_before_mutation_and_restoration(tmp_path):
    import sys
    import time
    import psutil
    from arc import platform_compat as cap
    from arc.actions import SystemExecutor
    from arc.monitors import RealMonitor

    if not cap.supports_affinity():
        pytest.skip("affinity unsupported")
    child = psutil.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    time.sleep(0.15)
    journal = make_journal(tmp_path)
    executor = SystemExecutor(recovery_journal=journal)
    try:
        process = psutil.Process(child.pid)
        before = process.cpu_affinity()
        target = [before[0]]
        result = executor.apply({"type": "set_affinity", "target": {"pid": child.pid}, "cpus": target}, RealMonitor().sample())
        change = next(item for item in result.changes if item.pid == child.pid)
        assert change.recovery_id
        assert journal.pending()[0]["action_type"] == "set_affinity"
        assert executor.restore(change)
        assert process.cpu_affinity() == before
        assert journal.pending() == []
    finally:
        child.kill()
        child.wait()
        journal.close()


def test_executor_journals_suspend_before_signal_and_restores(tmp_path):
    import sys
    import time
    import psutil
    from arc import platform_compat as cap
    from arc.actions import SystemExecutor
    from arc.monitors import RealMonitor

    if not cap.supports_suspend():
        pytest.skip("signals unsupported")
    child = psutil.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    time.sleep(0.15)
    journal = make_journal(tmp_path)
    executor = SystemExecutor(recovery_journal=journal)
    try:
        result = executor.apply({"type": "suspend", "target": {"pid": child.pid}}, RealMonitor().sample())
        change = next(item for item in result.changes if item.pid == child.pid)
        assert change.recovery_id
        assert journal.pending()[0]["action_type"] == "suspend"
        assert executor.restore(change)
        assert journal.pending() == []
    finally:
        try:
            child.resume()
        except psutil.Error:
            pass
        child.kill()
        child.wait()
        journal.close()


def test_managed_executor_recovers_before_yield(tmp_path):
    import os
    import psutil
    from arc.cli import managed_executor
    from arc.recovery import RecoveryJournal

    process = psutil.Process(os.getpid())
    journal = RecoveryJournal(tmp_path / "recovery.sqlite3")
    journal.prepare(
        action_type="set_nice", pid=process.pid,
        process_create_time=process.create_time(),
        previous_state={"nice": process.nice()},
        requested_state={"nice": process.nice()},
    )
    journal.close()

    with managed_executor(tmp_path) as (executor, opened, report):
        assert executor.recovery_journal is opened
        assert report["restored"] == 1
        assert opened.pending() == []


def test_managed_executor_refuses_second_instance(tmp_path):
    from arc.cli import managed_executor

    with managed_executor(tmp_path):
        with pytest.raises(RuntimeError, match="another ARC instance"):
            with managed_executor(tmp_path):
                pass


def test_managed_executor_fails_closed_on_unresolved_recovery(tmp_path):
    import os
    import psutil
    from arc.cli import managed_executor
    from arc.recovery import RecoveryJournal

    process = psutil.Process(os.getpid())
    journal = RecoveryJournal(tmp_path / "recovery.sqlite3")
    journal.prepare(
        action_type="unsupported_action", pid=process.pid,
        process_create_time=process.create_time(),
        previous_state={}, requested_state={},
    )
    journal.close()

    with pytest.raises(RuntimeError, match="startup recovery is incomplete"):
        with managed_executor(tmp_path):
            pytest.fail("new policies must not start with unresolved recovery")


def test_cli_live_commands_have_state_dir_option():
    from arc.cli import build_parser

    args = build_parser().parse_args(["run", "--contracts", "contracts.yaml"])
    assert args.state_dir
    web_args = build_parser().parse_args(["web", "--contracts", "contracts.yaml"])
    assert web_args.state_dir
    dashboard_args = build_parser().parse_args(["dashboard", "--contracts", "contracts.yaml"])
    assert dashboard_args.state_dir


def test_recovery_after_executor_process_crashes_after_mutation(tmp_path):
    """A separate executor process exits abruptly after a durable mutation."""
    import os
    import subprocess
    import sys
    import time
    import psutil
    from arc.cli import managed_executor

    target = psutil.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    time.sleep(0.15)
    process = psutil.Process(target.pid)
    original_affinity = process.cpu_affinity()
    requested_affinity = [original_affinity[0]]
    state_dir = tmp_path / "arc-state"
    state_dir.mkdir()
    script = r'''\
import os, sys, psutil
from arc.recovery import RecoveryJournal
state, pid, created, requested = sys.argv[1], int(sys.argv[2]), float(sys.argv[3]), [int(x) for x in sys.argv[4].split(",")]
journal = RecoveryJournal(os.path.join(state, "recovery.sqlite3"))
process = psutil.Process(pid)
previous = {"cpus": process.cpu_affinity()}
op = journal.prepare(action_type="set_affinity", pid=pid, process_create_time=created,
                     previous_state=previous, requested_state={"cpus": requested})
process.cpu_affinity(requested)
if process.cpu_affinity() != requested:
    os._exit(3)
journal.mark_applied(op)
os._exit(0)  # abrupt process exit; SQLite connection is not cleanly closed
'''
    env = dict(os.environ)
    project_root = str(__import__("pathlib").Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = project_root + os.pathsep + env.get("PYTHONPATH", "")
    try:
        result = subprocess.run(
            [sys.executable, "-c", script, str(state_dir), str(target.pid),
             str(process.create_time()), ",".join(map(str, requested_affinity))],
            env=env, timeout=10, check=False,
        )
        assert result.returncode == 0
        assert process.cpu_affinity() == requested_affinity
        with managed_executor(state_dir) as (_executor, journal, report):
            assert report["restored"] == 1
            assert process.cpu_affinity() == original_affinity
            assert journal.pending() == []
    finally:
        target.kill()
        target.wait()


def test_boot_identity_uses_portable_boot_time_when_not_linux(monkeypatch):
    import psutil
    import arc.recovery as recovery

    monkeypatch.setattr(recovery.sys, "platform", "darwin")
    monkeypatch.setattr(psutil, "boot_time", lambda: 1_700_000_000.75)
    assert recovery.current_boot_id() == "darwin:1700000000"


def test_boot_identity_unknown_when_boot_time_unavailable(monkeypatch):
    import psutil
    import arc.recovery as recovery

    monkeypatch.setattr(recovery.sys, "platform", "darwin")
    def unavailable():
        raise OSError("not available")
    monkeypatch.setattr(psutil, "boot_time", unavailable)
    assert recovery.current_boot_id() == "unknown"


class TestRecoveryCli:
    """Operator escape hatch for fail-closed startup recovery."""

    def _journal_with_pending(self, tmp_path, action="unsupported_action"):
        import os
        import psutil
        from arc.recovery import RecoveryJournal

        state = tmp_path / "state"
        journal = RecoveryJournal(state / "recovery.sqlite3")
        process = psutil.Process(os.getpid())
        op = journal.prepare(
            action_type=action, pid=process.pid,
            process_create_time=process.create_time(),
            previous_state={"nice": process.nice()},
            requested_state={"nice": process.nice()},
        )
        journal.close()
        return state, op

    def test_status_reports_pending_and_exits_nonzero(self, tmp_path, capsys):
        from arc.cli import main

        state, op = self._journal_with_pending(tmp_path)
        rc = main(["recovery", "status", "--state-dir", str(state)])
        out = capsys.readouterr().out
        assert rc == 1
        assert op in out
        assert "unsupported_action" in out

    def test_status_clean_exits_zero(self, tmp_path, capsys):
        from arc.cli import main

        rc = main(["recovery", "status", "--state-dir", str(tmp_path / "state")])
        out = capsys.readouterr().out
        assert rc == 0
        assert "no unresolved" in out

    def test_status_json(self, tmp_path, capsys):
        import json as _json

        from arc.cli import main

        state, op = self._journal_with_pending(tmp_path)
        rc = main(["recovery", "status", "--state-dir", str(state), "--json"])
        data = _json.loads(capsys.readouterr().out)
        assert rc == 1
        assert data["pending"][0]["operation_id"] == op

    def test_abandon_requires_reason_and_clears_record(self, tmp_path, capsys):
        from arc.cli import main
        from arc.recovery import RecoveryJournal

        state, op = self._journal_with_pending(tmp_path)
        with pytest.raises(SystemExit):
            main(["recovery", "abandon", op, "--state-dir", str(state)])
        rc = main(["recovery", "abandon", op, "--reason",
                   "process exited long ago; verified manually",
                   "--state-dir", str(state)])
        assert rc == 0
        journal = RecoveryJournal(state / "recovery.sqlite3")
        assert journal.pending() == []
        journal.close()

    def test_abandon_unknown_id_fails(self, tmp_path, capsys):
        from arc.cli import main

        rc = main(["recovery", "abandon", "no-such-id", "--reason", "x",
                   "--state-dir", str(tmp_path / "state")])
        assert rc == 1
        captured = capsys.readouterr()
        assert "no-such-id" in captured.out + captured.err

    def test_retry_unsupported_stays_pending(self, tmp_path, capsys):
        from arc.cli import main
        from arc.recovery import RecoveryJournal

        state, op = self._journal_with_pending(tmp_path)
        rc = main(["recovery", "retry", "--state-dir", str(state)])
        assert rc == 1
        journal = RecoveryJournal(state / "recovery.sqlite3")
        assert len(journal.pending()) == 1
        journal.close()

    def test_retry_restores_supported_record(self, tmp_path, capsys):
        import os

        import psutil

        from arc.cli import main
        from arc.recovery import RecoveryJournal, current_boot_id

        if current_boot_id() == "unknown":
            pytest.skip("boot identity unavailable on this platform")
        state, op = self._journal_with_pending(tmp_path, action="set_nice")
        rc = main(["recovery", "retry", "--state-dir", str(state)])
        assert rc == 0
        journal = RecoveryJournal(state / "recovery.sqlite3")
        assert journal.pending() == []
        journal.close()

    def test_mutating_commands_refuse_while_instance_running(self, tmp_path, capsys):
        from arc.cli import main
        from arc.recovery import ProcessLock

        state, op = self._journal_with_pending(tmp_path)
        lock = ProcessLock(state / "arc.lock")
        assert lock.acquire()
        try:
            rc = main(["recovery", "retry", "--state-dir", str(state)])
        finally:
            lock.release()
        assert rc == 1
        captured = capsys.readouterr()
        assert "another ARC instance" in captured.out + captured.err
