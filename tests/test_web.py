import json
import os
import sys
import threading
import time
import urllib.request

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from arc.actions import BaseExecutor
from arc.contracts import validate_contract_dict
from arc.engine import ArcEngine
from arc.logger import ExecutionLog
from arc.monitors import SyntheticMonitor
from arc.web import Dashboard, serve
from arc.cli import build_parser


def make_engine():
    c = validate_contract_dict({
        "name": "web-demo",
        "trigger": {"type": "process_appears", "match": "cc1plus", "debounce_sec": 0.1},
        "actions": [{"type": "set_nice", "target": {"match": "cc1plus"}, "nice": 5}],
        "restore": {"mode": "on_trigger_clear"},
        "cooldown_sec": 0.1,
    })
    mon = SyntheticMonitor(
        [{"t": 0.2, "op": "proc_add", "pid": 9001, "name": "cc1plus", "cmdline": "cc1plus a.c"}],
        speed=3.0,
    )
    return ArcEngine([c], monitor=mon, executor=BaseExecutor(), log=ExecutionLog(echo=False),
                     interval=0.2)


class TestDashboard:
    def test_state_shape(self):
        eng = make_engine()
        state = Dashboard(eng).state()
        for key in ("ts", "caps", "metrics", "contracts", "events", "samples"):
            assert key in state
        assert state["capabilities"]["process_snapshot"]["state"] == "available"
        assert state["contracts"][0]["name"] == "web-demo"
        assert state["contracts"][0]["state"] in ("IDLE", "PENDING", "ACTIVE", "RESTORING")

    def test_http_endpoint_and_live_transition(self):
        eng = make_engine()
        t = threading.Thread(target=lambda: eng.run(duration=3.0), daemon=True)
        t.start()
        httpd = serve(eng, host="127.0.0.1", port=0)  # random free port
        port = httpd.server_address[1]
        try:
            time.sleep(1.2)  # let the synthetic trigger fire
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as r:
                state = json.loads(r.read())
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                html = r.read().decode()
        finally:
            httpd.shutdown()
            httpd.server_close()
            eng.stop()
            t.join(timeout=5)
        assert not t.is_alive(), "engine thread did not stop within 5 seconds"
        assert "<title>ARC" in html
        assert state["contracts"][0]["activations"] >= 1
        kinds = [e["event"] for e in state["events"]]
        assert "TRIGGER_ON" in kinds and "ACTIONS_APPLIED" in kinds


def test_dashboard_defaults_to_loopback():
    args = build_parser().parse_args(["web", "--contracts", "contracts/examples/full_suite.yaml"])
    assert args.host == "127.0.0.1"


def test_dashboard_explicit_host_override_is_preserved():
    args = build_parser().parse_args(["web", "--contracts", "contracts/examples/full_suite.yaml", "--host", "0.0.0.0"])
    assert args.host == "0.0.0.0"


def test_serve_function_defaults_to_loopback():
    eng = make_engine()
    httpd = serve(eng, port=0)
    try:
        assert httpd.server_address[0] == "127.0.0.1"
    finally:
        httpd.shutdown()
        httpd.server_close()
        httpd.server_close()


class TestWebHardening:
    def test_unknown_path_returns_404(self):
        import urllib.error

        eng = make_engine()
        httpd = serve(eng, host="127.0.0.1", port=0)
        port = httpd.server_address[1]
        try:
            with pytest.raises(urllib.error.HTTPError) as ei:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=5)
            assert ei.value.code == 404
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_page_escapes_untrusted_values(self):
        from arc.web import PAGE

        assert "function esc(" in PAGE
        assert "${esc(c.name)}" in PAGE
        assert "${esc(c.desc)}" in PAGE
        assert "${esc(e.contract)}" in PAGE
        # unescaped interpolations of server/attacker-controlled data must go
        assert "${c.name}" not in PAGE
        assert "${c.desc}" not in PAGE
        assert "${e.contract}" not in PAGE
        assert "${s.proc_names[a.pid]" not in PAGE

    def test_proc_names_prefer_sample_name_over_pid_string(self):
        from arc.actions import AppliedChange
        from arc.events import BatteryInfo, ProcessInfo, SystemSample

        eng = make_engine()
        proc = ProcessInfo(pid=9100, name="cc1plus", cmdline="cc1plus",
                           cpu_percent=1.0, mem_percent=0.1, nice=0,
                           status="running", create_time=1.0)
        eng.last_sample = SystemSample(ts=0.0, cpu_percent=0, mem_percent=0,
                                       load1=0, battery=BatteryInfo(None, None),
                                       procs=[proc])
        eng.contracts[0].applied_changes = [
            AppliedChange("set_nice", 9100, 1.0, {"nice": 0}, {"nice": 5})]
        state = Dashboard(eng).state()
        assert state["proc_names"][9100] == "cc1plus"
