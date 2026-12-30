import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def write_log(log_dir, entries, name="arc-test.jsonl"):
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, name)
    with open(path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    return path


ENTRIES = [
    {"ts": 1.0, "wall": "10:00:00", "event": "ENGINE_START", "contract": "_engine"},
    {"ts": 2.0, "wall": "10:00:01", "event": "TRIGGER_ON", "contract": "compile-boost",
     "trigger": "process_appears", "desc": "compiler appeared"},
    {"ts": 2.5, "wall": "10:00:01", "event": "ACTIONS_APPLIED", "contract": "compile-boost",
     "action": "set_nice",
     "targets": [{"action": "set_nice", "pid": 4242, "prev": {"nice": 0},
                  "new": {"nice": 10}, "detail": ""}],
     "note": ""},
    {"ts": 3.0, "wall": "10:00:02", "event": "TRIGGER_OFF", "contract": "compile-boost",
     "restore_mode": "on_trigger_clear"},
    {"ts": 3.5, "wall": "10:00:02", "event": "RESTORED", "contract": "compile-boost",
     "restored": 1, "of": 1},
    {"ts": 4.0, "wall": "10:00:03", "event": "TRIGGER_ON", "contract": "other",
     "trigger": "metric_threshold", "desc": ""},
]


class TestExplain:
    def test_human_timeline(self, tmp_path, capsys):
        from arc.cli import main

        write_log(str(tmp_path / "logs"), ENTRIES)
        rc = main(["explain", "--log-dir", str(tmp_path / "logs"),
                   "--state-dir", str(tmp_path / "state")])
        out = capsys.readouterr().out
        assert rc == 0
        assert "compile-boost" in out
        assert "pid 4242" in out
        assert "nice 0 -> 10" in out
        assert "restored 1/1" in out

    def test_contract_filter(self, tmp_path, capsys):
        from arc.cli import main

        write_log(str(tmp_path / "logs"), ENTRIES)
        rc = main(["explain", "--log-dir", str(tmp_path / "logs"),
                   "--contract", "compile-boost",
                   "--state-dir", str(tmp_path / "state")])
        out = capsys.readouterr().out
        assert rc == 0
        assert "compile-boost" in out
        # the other contract's trigger must be filtered out
        assert "other" not in out

    def test_json_output(self, tmp_path, capsys):
        from arc.cli import main

        write_log(str(tmp_path / "logs"), ENTRIES)
        rc = main(["explain", "--log-dir", str(tmp_path / "logs"), "--json",
                   "--state-dir", str(tmp_path / "state")])
        data = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert data["log_file"].endswith(".jsonl")
        assert len(data["events"]) == len(ENTRIES)
        assert data["pending_recovery"] == []
        assert data["summary"]["RESTORED"] == 1

    def test_pending_recovery_is_surfaced(self, tmp_path, capsys):
        import os as _os

        import psutil

        from arc.cli import main
        from arc.recovery import RecoveryJournal

        write_log(str(tmp_path / "logs"), ENTRIES)
        state = tmp_path / "state"
        journal = RecoveryJournal(state / "recovery.sqlite3")
        proc = psutil.Process(_os.getpid())
        journal.prepare(action_type="set_nice", pid=proc.pid,
                        process_create_time=proc.create_time(),
                        previous_state={"nice": 0}, requested_state={"nice": 5})
        journal.close()
        rc = main(["explain", "--log-dir", str(tmp_path / "logs"),
                   "--state-dir", str(state)])
        out = capsys.readouterr().out
        assert rc == 0
        assert "unresolved recovery" in out
        assert "set_nice" in out

    def test_missing_log_dir_fails(self, tmp_path, capsys):
        from arc.cli import main

        rc = main(["explain", "--log-dir", str(tmp_path / "nope"),
                   "--state-dir", str(tmp_path / "state")])
        assert rc == 1


def test_format_filters_dryrun_noise():
    from arc.cli import _format_explain_event

    e = {"wall": "10:00:01", "event": "ACTIONS_APPLIED", "contract": "c",
         "action": "set_nice",
         "targets": [{"pid": 7, "prev": {"nice": 0, "status": "running"},
                      "new": {"nice": 10, "optional": True}}]}
    line = _format_explain_event(e)
    assert "nice 0 -> 10" in line
    assert "optional" not in line
    assert "status" not in line
