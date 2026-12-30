"""Developer-facing CLI: supervised workload runs + history/recover/doctor.

Unit tests use a fake adapter + fake child process for deterministic
policy/restoration outcomes; two integration tests run the real CLI in a
subprocess for interruption (SIGINT) and termination (SIGKILL) behaviour.
"""
import json
import os
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psutil
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------

class FakeChild:
    pid = 424242

    def __init__(self, exit_code=0, polls_before_exit=2):
        self.exit_code = exit_code
        self.polls_before_exit = polls_before_exit
        self.returncode = None
        self.polls = 0

    def poll(self):
        self.polls += 1
        if self.returncode is None and self.polls > self.polls_before_exit:
            self.returncode = self.exit_code
        return self.returncode

    def terminate(self):
        if self.returncode is None:
            self.returncode = -signal.SIGTERM

    def kill(self):
        if self.returncode is None:
            self.returncode = -signal.SIGKILL

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = -signal.SIGTERM
        return self.returncode


class FakeAdapter:
    """In-memory PlatformAdapter with scriptable nice failures."""
    os_name = "fake"

    def __init__(self, registry_os="linux"):
        from arc.capability import CapabilityRegistry

        self._registry = CapabilityRegistry(registry_os)
        self.states = {}          # pid -> state dict
        self.fail_values = {}     # (pid, value) -> error code
        self.on_set = None        # callback(pid, old, new) after success
        self.set_calls = []

    def capabilities(self):
        return self._registry

    def read_process_state(self, pid):
        from arc.adapters import AdapterResult

        if pid not in self.states:
            return AdapterResult.failure("stale_target", f"pid {pid} gone")
        return AdapterResult.success(dict(self.states[pid]))

    def set_nice(self, pid, value):
        from arc.adapters import AdapterResult
        from arc.errors import ErrorCode

        self.set_calls.append((pid, value))
        if pid not in self.states:
            return AdapterResult.failure("stale_target", "gone")
        code = self.fail_values.get((pid, value))
        if code:
            return AdapterResult.failure(code, f"scripted {code}", dict(self.states[pid]))
        old = self.states[pid]["nice"]
        self.states[pid]["nice"] = value
        if self.on_set:
            self.on_set(pid, old, value)
        return AdapterResult.success(dict(self.states[pid]))

    def set_affinity(self, pid, cpus):
        from arc.adapters import AdapterResult

        return AdapterResult.failure("unsupported", "fake adapter")

    def suspend(self, pid):
        from arc.adapters import AdapterResult

        return AdapterResult.failure("unsupported", "fake adapter")

    def resume(self, pid):
        from arc.adapters import AdapterResult

        return AdapterResult.failure("unsupported", "fake adapter")


def child_state(nice=0):
    return {"create_time": 111.0, "nice": nice, "status": "running", "cpus": [0, 1]}


def make_runner(tmp_path, adapter, child, **kw):
    from arc.recovery import RecoveryJournal
    from arc.workload import WorkloadRunner

    adapter.states.setdefault(FakeChild.pid, child_state())
    journal = RecoveryJournal(tmp_path / "state" / "recovery.sqlite3")
    runner = WorkloadRunner(
        ["fake-cmd", "--flag"], adapter=adapter, journal=journal,
        log_dir=str(tmp_path / "logs"),
        popen_factory=lambda cmd, **kw2: child,
        poll_interval=0.01, terminate_grace=0.2, **kw)
    return runner, journal


class TestWorkloadRunner:
    def test_success_applies_restores_and_writes_receipt(self, tmp_path, capsys):
        from arc.workload import receipt_exit_code

        adapter = FakeAdapter()
        child = FakeChild(exit_code=0, polls_before_exit=2)
        runner, journal = make_runner(tmp_path, adapter, child)
        receipt = runner.run()
        journal.close()

        assert receipt["exit_code"] == 0
        assert receipt["policies"][0]["status"] == "applied"
        assert receipt["policies"][0]["prev"] == {"nice": 0}
        assert receipt["policies"][0]["new"] == {"nice": -5}
        assert receipt["restorations"][0]["status"] == "restored"
        assert adapter.states[FakeChild.pid]["nice"] == 0
        assert receipt_exit_code(receipt) == 0

        err = capsys.readouterr().err
        assert "[Applied]" in err
        assert "[Restored]" in err

        receipt_files = list((tmp_path / "logs").glob("arc-run-*.json"))
        assert len(receipt_files) == 1
        on_disk = json.loads(receipt_files[0].read_text())
        assert on_disk["pid"] == FakeChild.pid
        assert on_disk["command"] == ["fake-cmd", "--flag"]

    def test_failed_execution_propagates_exit_code(self, tmp_path):
        from arc.workload import receipt_exit_code

        adapter = FakeAdapter()
        runner, journal = make_runner(tmp_path, adapter,
                                      FakeChild(exit_code=3, polls_before_exit=1))
        receipt = runner.run()
        journal.close()
        assert receipt["exit_code"] == 3
        assert receipt_exit_code(receipt) == 3
        assert receipt["restorations"][0]["status"] == "restored"

    def test_user_interruption_terminates_and_restores(self, tmp_path):
        import threading

        from arc.workload import receipt_exit_code

        adapter = FakeAdapter()
        runner, journal = make_runner(tmp_path, adapter,
                                      FakeChild(polls_before_exit=10 ** 9))
        result = {}
        th = threading.Thread(target=lambda: result.update(runner.run()), daemon=True)
        th.start()
        time.sleep(0.3)
        runner.request_stop(signum=signal.SIGINT)
        th.join(timeout=5)
        journal.close()
        assert not th.is_alive()
        assert result["interrupted"] is True
        assert result["restorations"][0]["status"] == "restored"
        assert receipt_exit_code(result) == 130

    def test_partial_application_is_reported_per_target(self, tmp_path, capsys):
        from arc.events import ProcessInfo, SystemSample, BatteryInfo
        from arc.workload import WorkloadRunner  # noqa: F401  (runner built below)

        adapter = FakeAdapter()
        adapter.states[5001] = {"create_time": 222.0, "nice": 0,
                                "status": "running", "cpus": [0, 1]}
        adapter.states[5002] = {"create_time": 333.0, "nice": 0,
                                "status": "running", "cpus": [0, 1]}
        adapter.fail_values[(5002, 10)] = "permission_denied"

        def sampler():
            return SystemSample(
                ts=time.time(), cpu_percent=90, mem_percent=0, load1=0,
                battery=BatteryInfo(None, None),
                procs=[
                    ProcessInfo(5001, "hog-a", "hog-a", 99.0, 1.0, 0, "running", 222.0),
                    ProcessInfo(5002, "hog-b", "hog-b", 95.0, 1.0, 0, "running", 333.0),
                ])

        runner, journal = make_runner(tmp_path, adapter, FakeChild(),
                                      protect_foreground=True, sampler=sampler)
        receipt = runner.run()
        journal.close()
        fg = [p for p in receipt["policies"] if p["policy"] == "foreground-protection"]
        assert [p["status"] for p in fg] == ["applied", "skipped"]
        assert fg[1]["code"] == "permission_denied"
        assert adapter.states[5001]["nice"] == 0  # hog-a restored
        err = capsys.readouterr().err
        assert "[Applied]" in err and "[Skipped]" in err

    def test_restoration_failure_is_unverified_not_restored(self, tmp_path, capsys):
        from arc.workload import receipt_exit_code

        adapter = FakeAdapter()
        adapter.fail_values[(FakeChild.pid, 0)] = "permission_denied"  # restore fails
        runner, journal = make_runner(tmp_path, adapter, FakeChild())
        receipt = runner.run()
        pending = journal.pending()
        journal.close()
        assert receipt["restorations"][0]["status"] == "restoration_unverified"
        assert adapter.states[FakeChild.pid]["nice"] == -5  # still changed
        assert len(pending) == 1  # recoverable record retained
        assert receipt_exit_code(receipt) == 3
        assert "[Restoration unverified]" in capsys.readouterr().err

    def test_external_conflict_blocks_restoration(self, tmp_path, capsys):
        adapter = FakeAdapter()

        def external(pid, old, new):
            if new == -5:
                adapter.states[pid]["nice"] = 7  # someone else grabbed the knob

        adapter.on_set = external
        runner, journal = make_runner(tmp_path, adapter, FakeChild())
        receipt = runner.run()
        pending = journal.pending()
        journal.close()
        assert receipt["restorations"][0]["status"] == "recovery_required"
        assert receipt["restorations"][0]["code"] == "external_conflict"
        assert adapter.states[FakeChild.pid]["nice"] == 7  # untouched
        assert len(pending) == 1
        assert "[Recovery required]" in capsys.readouterr().err

    def test_unsupported_capability_is_not_success(self, tmp_path, capsys):
        adapter = FakeAdapter()
        adapter.fail_values[(FakeChild.pid, -5)] = "unsupported"
        runner, journal = make_runner(tmp_path, adapter, FakeChild())
        receipt = runner.run()
        pending = journal.pending()
        journal.close()
        assert receipt["policies"][0]["status"] == "unsupported"
        assert receipt["policies"][0]["code"] == "unsupported"
        assert receipt["restorations"] == []
        assert pending == []  # prepared record abandoned: nothing mutated
        assert "[Unsupported]" in capsys.readouterr().err


class TestRunCommandParsing:
    def test_legacy_contracts_mode_preserved(self):
        from arc.cli import build_parser

        args = build_parser().parse_args(
            ["run", "--contracts", "c.yaml", "--duration", "1"])
        assert args.contracts == "c.yaml"
        assert not getattr(args, "command", None)

    def test_workload_command_after_double_dash(self):
        from arc.cli import _workload_command, build_parser

        args = build_parser().parse_args(
            ["run", "--", "python3", "-c", "import time; time.sleep(1)"])
        # argparse REMAINDER retains the leading "--"; the CLI strips it.
        assert _workload_command(args) == ["python3", "-c", "import time; time.sleep(1)"]
        assert args.contracts is None

    def test_run_without_contracts_or_command_fails(self, tmp_path, capsys):
        from arc.cli import main

        rc = main(["run", "--state-dir", str(tmp_path / "s"),
                   "--log-dir", str(tmp_path / "l")])
        assert rc == 1
        assert "--contracts" in capsys.readouterr().err

    def test_run_with_both_contracts_and_command_fails(self, tmp_path, capsys):
        from arc.cli import main

        rc = main(["run", "--contracts", "c.yaml", "--state-dir", str(tmp_path / "s"),
                   "--log-dir", str(tmp_path / "l"), "--", "echo", "hi"])
        assert rc == 1
        assert "both" in capsys.readouterr().err.lower()

    def test_run_missing_binary_fails_with_receipt(self, tmp_path, capsys):
        from arc.cli import main

        rc = main(["run", "--state-dir", str(tmp_path / "s"),
                   "--log-dir", str(tmp_path / "l"),
                   "--", "arc-definitely-not-a-real-binary-xyz"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "[Failed]" in err
        assert list((tmp_path / "l").glob("arc-run-*.json"))


def spawn_arc_workload(tmp_path, extra_args):
    """Start `arc run -- <sleep>`; return (arc_proc, grandchild_pid)."""
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    arc = psutil.Popen(
        [sys.executable, "-m", "arc", "run", "--state-dir", str(state),
         "--log-dir", str(logs), "--workload-nice", "10", *extra_args,
         "--", sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env=env)
    deadline = time.time() + 10
    grandchild = None
    while time.time() < deadline:
        if arc.poll() is not None:
            break
        try:
            children = psutil.Process(arc.pid).children()
        except psutil.NoSuchProcess:
            children = []
        if children:
            grandchild = children[0].pid
            try:
                if psutil.Process(grandchild).nice() == 10:
                    break
            except psutil.NoSuchProcess:
                pass
        time.sleep(0.05)
    return arc, grandchild, state, logs


class TestRunIntegration:
    def test_sigint_restores_and_receipts(self, tmp_path):
        arc, grandchild, _state, logs = spawn_arc_workload(tmp_path, [])
        assert grandchild is not None
        arc.send_signal(signal.SIGINT)
        _out, _err = arc.communicate(timeout=15)
        assert arc.returncode == 130
        assert not psutil.pid_exists(grandchild)
        receipts = list(logs.glob("arc-run-*.json"))
        assert len(receipts) == 1
        data = json.loads(receipts[0].read_text())
        assert data["interrupted"] is True
        assert data["restorations"][0]["status"] == "restored"

    def test_sigkill_leaves_recovery_record(self, tmp_path):
        from arc.cli import main
        from arc.recovery import RecoveryJournal

        arc, grandchild, state, _logs = spawn_arc_workload(tmp_path, [])
        assert grandchild is not None
        arc.kill()  # SIGKILL: ARC cannot restore or receipt
        arc.wait(timeout=10)
        journal = RecoveryJournal(state / "recovery.sqlite3")
        pending = journal.pending()
        journal.close()
        assert len(pending) == 1
        assert pending[0]["owner"] == "arc-run"
        assert psutil.Process(grandchild).nice() == 10  # still applied
        # Exit-code/recovery state is inspectable; clean up the orphan.
        rc = main(["recovery", "abandon", pending[0]["operation_id"],
                   "--reason", "integration test cleanup",
                   "--state-dir", str(state)])
        assert rc == 0
        try:
            os.killpg(os.getpgid(grandchild), signal.SIGKILL)
        except Exception:
            psutil.Process(grandchild).kill()


class TestHistoryRecoverDoctor:
    def _pending_journal(self, tmp_path):
        from arc.recovery import RecoveryJournal

        state = tmp_path / "state"
        journal = RecoveryJournal(state / "recovery.sqlite3")
        proc = psutil.Process(os.getpid())
        op = journal.prepare(action_type="unsupported_action", pid=proc.pid,
                             process_create_time=proc.create_time(),
                             previous_state={"nice": 0},
                             requested_state={"nice": 1})
        journal.close()
        return state, op

    def test_history_lists_workloads_and_sessions(self, tmp_path, capsys):
        from arc.cli import main

        logs = tmp_path / "logs"
        logs.mkdir()
        (logs / "arc-run-20260101-000000.json").write_text(json.dumps({
            "command": ["make", "-j4"], "pid": 111, "started_at": 1000.0,
            "ended_at": 1002.0, "exit_code": 0, "interrupted": False,
            "policies": [], "restorations": [{"status": "restored"}]}))
        with open(logs / "arc-20260101-000000.jsonl", "w") as f:
            f.write(json.dumps({"ts": 900.0, "wall": "09:00:00",
                                "event": "ENGINE_START", "contract": "_engine",
                                "contracts": ["compile-boost"]}) + "\n")
            f.write(json.dumps({"ts": 910.0, "wall": "09:00:10",
                                "event": "ENGINE_STOP", "contract": "_engine",
                                "summary": {"TRIGGER_ON": 1, "RESTORED": 1}}) + "\n")
        using = time.time()
        # stamp mtimes so ordering is by recorded ts anyway
        os.utime(logs / "arc-run-20260101-000000.json", (using, using))

        assert main(["history", "--log-dir", str(logs)]) == 0
        out = capsys.readouterr().out
        assert "workload" in out and "make -j4" in out
        assert "session" in out and "compile-boost" in out

        assert main(["history", "--log-dir", str(logs), "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        kinds = {e["kind"] for e in data["history"]}
        assert kinds == {"workload", "session"}

    def test_history_empty_dir(self, tmp_path, capsys):
        from arc.cli import main

        logs = tmp_path / "logs"
        logs.mkdir()
        assert main(["history", "--log-dir", str(logs)]) == 0
        assert "no history" in capsys.readouterr().out

    def test_recover_alias_status_retry_abandon(self, tmp_path, capsys):
        from arc.cli import main

        state, op = self._pending_journal(tmp_path)
        assert main(["recover", "status", "--state-dir", str(state)]) == 1
        assert op in capsys.readouterr().out
        assert main(["recover", "--state-dir", str(state)]) == 1  # retry: still pending
        assert main(["recover", "abandon", op, "--reason", "test cleanup",
                     "--state-dir", str(state)]) == 0
        assert main(["recover", "status", "--state-dir", str(state)]) == 0

    def test_doctor_clean_and_pending(self, tmp_path, capsys):
        from arc.cli import main

        state = tmp_path / "state"
        assert main(["doctor", "--state-dir", str(state),
                     "--log-dir", str(tmp_path / "logs")]) == 0
        out = capsys.readouterr().out
        assert "OK" in out and "capabilit" in out

        state2, _op = self._pending_journal(tmp_path)
        assert main(["doctor", "--state-dir", str(state2),
                     "--log-dir", str(tmp_path / "logs")]) == 1
        out = capsys.readouterr().out
        assert "ERROR" in out and "recovery" in out.lower()

    def test_doctor_json(self, tmp_path, capsys):
        from arc.cli import main

        assert main(["doctor", "--state-dir", str(tmp_path / "s"),
                     "--log-dir", str(tmp_path / "l"), "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["pending_recovery"] == 0
        assert data["capabilities"]["process_snapshot"]["state"] == "available"
