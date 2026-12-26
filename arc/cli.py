"""ARC command-line interface.

Commands:
  validate   - check a contract file against the schema
  run        - run the engine against the live system
  simulate   - replay a synthetic scenario through the same engine
  selftest   - built-in end-to-end smoke test (safe, no privileges needed)
  status     - print capability report for the current platform
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from . import __version__
from .actions import BaseExecutor, SystemExecutor
from .contracts import ContractError, load_contracts
from .engine import ArcEngine
from .logger import ExecutionLog
from .monitors import SyntheticMonitor
from .platform_compat import capabilities
from .resource_intelligence import estimate_model_memory, profile_hardware
from .recovery import ProcessLock, RecoveryJournal, restore_process_state


def cmd_validate(args) -> int:
    try:
        contracts = load_contracts(args.contracts)
    except (ContractError, OSError, json.JSONDecodeError) as e:
        print(f"INVALID: {e}")
        return 1
    for c in contracts:
        print(f"OK  {c.name:<22} trigger={c.trigger.type:<18} actions={[a['type'] for a in c.actions]} restore={c.restore_mode}")
    print(f"{len(contracts)} contract(s) valid.")
    return 0


def _run_engine(args, monitor, executor, log_dir, echo=True):
    contracts = load_contracts(args.contracts)
    log = ExecutionLog(log_dir=log_dir, echo=echo)
    engine = ArcEngine(contracts, monitor=monitor, executor=executor, log=log,
                       interval=args.interval)
    engine.run(duration=args.duration)
    return engine


def _default_state_dir() -> Path:
    """Return a per-user state directory without adding a platform dependency."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "ARC" / "state"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "ARC" / "state"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "arc"


@contextmanager
def managed_executor(state_dir: str | os.PathLike[str]):
    """Acquire exclusive ownership, recover old changes, then expose the executor.

    New policy execution is refused while any recovery record remains unresolved.
    This is intentionally fail-closed: a skipped recovery must not be hidden by
    starting another policy session.
    """
    state = Path(state_dir).expanduser()
    state.mkdir(parents=True, exist_ok=True)
    lock = ProcessLock(state / "arc.lock")
    if not lock.acquire():
        raise RuntimeError(f"another ARC instance owns {state / 'arc.lock'}")
    journal = None
    try:
        journal = RecoveryJournal(state / "recovery.sqlite3")
        report = journal.recover_pending(restore_process_state)
        remaining = journal.pending()
        if remaining:
            raise RuntimeError(
                "startup recovery is incomplete; refusing new policies "
                f"(restored={report['restored']}, skipped={report['skipped']}, "
                f"failed={report['failed']}, pending={len(remaining)}). "
                f"Inspect journal: {journal.path}"
            )
        yield SystemExecutor(recovery_journal=journal), journal, report
    finally:
        if journal is not None:
            journal.close()
        lock.release()


def cmd_run(args) -> int:
    with managed_executor(args.state_dir) as (executor, _journal, recovery):
        if any(recovery.values()):
            print("startup recovery:", json.dumps(recovery))
        engine = _run_engine(args, monitor=None, executor=executor, log_dir=args.log_dir)
        print("summary:", json.dumps(engine.log.summary()))
    return 0


def cmd_simulate(args) -> int:
    import os
    with open(args.scenario, encoding="utf-8") as f:
        scenario = json.load(f)
    speed = args.speed
    steps = scenario["steps"]
    monitor = SyntheticMonitor(steps, speed=speed, start_procs=scenario.get("start_procs", []))
    executor = SystemExecutor() if args.real_actions else BaseExecutor()
    total_t = max((s["t"] for s in steps), default=1.0) / speed
    if args.duration is None:
        # Default: just past the end of the virtual timeline (never runs forever).
        args.duration = total_t + 2.0
    engine = _run_engine(args, monitor=monitor, executor=executor, log_dir=args.log_dir)
    print("simulation finished; virtual timeline:", round(total_t, 2), "s")
    print("summary:", json.dumps(engine.log.summary()))
    engine.log.close()
    return 0


def cmd_demo(args) -> int:
    """Guided, cross-platform demonstration of the full ARC story.

    Pure Python (no bash): runs identically on Windows, WSL, macOS and Linux.
    """
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    contracts = args.contracts or os.path.join(root, "contracts", "examples", "full_suite.yaml")
    scenario = args.scenario or os.path.join(root, "demo", "scenario_compile_battery.json")

    banner = "=" * 68
    print(f"{banner}\n  ARC LIVE DEMO  -  Adaptive Resource Contract Engine\n"
          f"  trigger -> actions -> restoration, on this machine, right now\n{banner}")

    print("\n[1/4] Platform capability report")
    args.func = None
    rc = cmd_status(args)
    if rc:
        return rc

    print("\n[2/4] Contract validation")
    class _A:  # tiny args shim
        pass
    a = _A()
    a.contracts = contracts
    rc = cmd_validate(a)
    if rc:
        return rc

    print("\n[3/4] Scenario replay (compiler appears, CPU rises, battery drops)")
    s = _A()
    s.contracts = contracts
    s.scenario = scenario
    s.speed = args.speed
    s.interval = 1.0
    s.duration = None
    s.log_dir = args.log_dir
    s.real_actions = False
    cmd_simulate(s)

    print("\n[4/4] Built-in end-to-end selftest")
    cmd_selftest(args)

    print(f"\n{banner}\n  NEXT:  python3 -m arc web --contracts {os.path.relpath(contracts, root)}"
          f"\n         open http://localhost:8777 and run: python3 demo/generate_load.py 15\n"
          f"         to watch contracts fire on the live dashboard\n{banner}")
    return 0


def cmd_status(args) -> int:
    caps = capabilities()
    print(f"ARC {__version__} platform capability report")
    for k, v in caps.items():
        print(f"  {k:<16} {v}")
    return 0


def cmd_dashboard(args) -> int:
    """Terminal UI demo centerpiece: engine + live dashboard in one process."""
    from .actions import SystemExecutor
    from .dashboard import HAS_RICH, TerminalDashboard

    contracts = load_contracts(args.contracts)
    log = ExecutionLog(log_dir=args.log_dir, echo=False)  # the dashboard IS the echo
    with managed_executor(args.state_dir) as (executor, _journal, recovery):
        if any(recovery.values()):
            print("startup recovery:", json.dumps(recovery))
        engine = ArcEngine(contracts, monitor=None, executor=executor, log=log,
                           interval=args.interval)
        import threading
        th = threading.Thread(target=lambda: engine.run(duration=args.duration),
                              name="arc-engine", daemon=True)
        th.start()
        dash = TerminalDashboard(engine)
        if HAS_RICH:
            print("starting ARC terminal dashboard (Ctrl+C to stop) ...")
        try:
            dash.run(interval=0.5, duration=args.duration, screen=True)
        finally:
            engine.stop()
            th.join(timeout=3)
    return 0


def cmd_web(args) -> int:
    """Run the engine together with the live dashboard (for demonstrations)."""
    from .actions import SystemExecutor
    from .web import serve

    contracts = load_contracts(args.contracts)
    log = ExecutionLog(log_dir=args.log_dir, echo=True)
    with managed_executor(args.state_dir) as (executor, _journal, recovery):
        if any(recovery.values()):
            print("startup recovery:", json.dumps(recovery))
        engine = ArcEngine(contracts, monitor=None, executor=executor, log=log,
                           interval=args.interval)
        httpd = serve(engine, host=args.host, port=args.port)
        print(f"\n  ARC live dashboard:  http://localhost:{args.port}")
        print(f"  (open in a browser; generate load in another terminal to watch contracts fire)\n")
        try:
            engine.run(duration=args.duration)
        except KeyboardInterrupt:
            print("\ninterrupted; restoring any applied policies ...")
        finally:
            engine.stop()
            httpd.shutdown()
            httpd.server_close()
            web_thread = getattr(httpd, "_arc_thread", None)
            if web_thread is not None:
                web_thread.join(timeout=2)
    return 0


def cmd_selftest(args) -> int:
    """Deterministic end-to-end check using a synthetic scenario + dry run."""
    scenario = {
        "start_procs": [{"pid": 2001, "name": "idle-daemon", "cmdline": "idle-daemon --quiet"}],
        "steps": [
            {"t": 1.0, "op": "proc_add", "pid": 2002, "name": "cc1plus", "cmdline": "cc1plus -O2 main.c"},
            {"t": 6.0, "op": "proc_del", "pid": 2002},
        ],
    }
    contracts = [{
        "name": "selftest-compile",
        "description": "selftest",
        "trigger": {"type": "process_appears", "match": "cc1plus", "debounce_sec": 0.2},
        "actions": [
            {"type": "set_nice", "target": {"match": "cc1plus"}, "nice": -5},
            {"type": "set_nice", "target": {"match": "idle-daemon"}, "nice": 10},
        ],
        "restore": {"mode": "on_trigger_clear"},
        "cooldown_sec": 0.5,
    }]
    from .contracts import validate_contract_dict
    cs = [validate_contract_dict(c, i) for i, c in enumerate(contracts)]
    monitor = SyntheticMonitor(scenario["steps"], speed=2.0, start_procs=scenario["start_procs"])
    journal: list = []
    log = ExecutionLog(echo=True)
    engine = ArcEngine(cs, monitor=monitor, executor=BaseExecutor(journal=journal), log=log, interval=0.25)
    engine.run(duration=5.0)
    applies = [j for j in journal if j["op"] == "apply"]
    restores = [j for j in journal if j["op"] == "restore"]
    ok = len(applies) >= 2 and len(restores) >= 2
    print(f"\nSELFTEST {'PASSED' if ok else 'FAILED'} (applies={len(applies)}, restores={len(restores)})")
    return 0 if ok else 1



def cmd_profile(args) -> int:
    profile = profile_hardware(detect_gpu=not args.no_gpu)
    print(json.dumps(profile.to_dict(), indent=2))
    return 0


def cmd_assess_model(args) -> int:
    profile = profile_hardware(detect_gpu=not args.no_gpu)
    estimate = estimate_model_memory(
        args.parameters, args.bits, profile.ram_total_bytes,
        context_tokens=args.context, kv_cache_gib=args.kv_cache_gib,
        runtime_overhead_fraction=args.overhead,
        safety_reserve_gib=args.reserve,
    )
    print(json.dumps({"hardware": profile.to_dict(), "estimate": estimate.__dict__}, indent=2))
    print("\nNOTE: first-order estimate only; not a guarantee of runtime fit.")
    return 0 if estimate.fits_estimated_budget else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="arc", description="Adaptive Resource Contract Engine")
    p.add_argument("--version", action="version", version=f"arc {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate", help="validate a contract file")
    v.add_argument("contracts")
    v.set_defaults(func=cmd_validate)

    for name, fn in (("run", cmd_run), ("simulate", cmd_simulate)):
        sp = sub.add_parser(name)
        sp.add_argument("--contracts", required=True, help="YAML contract file")
        sp.add_argument("--interval", type=float, default=1.0)
        sp.add_argument("--duration", type=float, default=None, help="stop after N seconds")
        sp.add_argument("--log-dir", default="logs")
        sp.add_argument("--state-dir", default=str(_default_state_dir()),
                        help="ARC recovery state directory (live execution only)")
        if name == "simulate":
            sp.add_argument("--scenario", required=True, help="JSON scenario file")
            sp.add_argument("--speed", type=float, default=1.0, help="virtual-time acceleration")
            sp.add_argument("--real-actions", action="store_true",
                            help="really apply actions to matched live processes")
        sp.set_defaults(func=fn)

    pf = sub.add_parser("profile", help="read-only hardware and resource profile")
    pf.add_argument("--no-gpu", action="store_true", help="skip optional GPU discovery")
    pf.set_defaults(func=cmd_profile)

    am = sub.add_parser("assess-model", help="estimate local model memory requirements")
    am.add_argument("--parameters", type=float, required=True, help="model parameters in billions")
    am.add_argument("--bits", type=int, choices=(2, 3, 4, 5, 6, 8, 16, 32), default=4)
    am.add_argument("--context", type=int, default=4096)
    am.add_argument("--kv-cache-gib", type=float, default=None, help="supply architecture-specific KV cache estimate")
    am.add_argument("--overhead", type=float, default=0.20)
    am.add_argument("--reserve", type=float, default=1.0)
    am.add_argument("--no-gpu", action="store_true")
    am.set_defaults(func=cmd_assess_model)

    st = sub.add_parser("status", help="platform capability report")
    st.set_defaults(func=cmd_status)

    wb = sub.add_parser("web", help="run engine + live dashboard for demos")
    wb.add_argument("--contracts", required=True)
    wb.add_argument("--interval", type=float, default=1.0)
    wb.add_argument("--duration", type=float, default=None)
    wb.add_argument("--log-dir", default="logs")
    wb.add_argument("--state-dir", default=str(_default_state_dir()))
    wb.add_argument("--port", type=int, default=8777)
    wb.add_argument("--host", default="127.0.0.1",
                    help="interface to bind (default: 127.0.0.1; use 0.0.0.0 only on trusted networks)")
    wb.set_defaults(func=cmd_web)

    db = sub.add_parser("dashboard", help="engine + live terminal UI (best for projectors/SSH)")
    db.add_argument("--contracts", required=True)
    db.add_argument("--interval", type=float, default=1.0)
    db.add_argument("--duration", type=float, default=None)
    db.add_argument("--log-dir", default="logs")
    db.add_argument("--state-dir", default=str(_default_state_dir()))
    db.set_defaults(func=cmd_dashboard)

    dm = sub.add_parser("demo", help="guided cross-platform demonstration (pure Python)")
    dm.add_argument("--contracts", default=None)
    dm.add_argument("--scenario", default=None)
    dm.add_argument("--speed", type=float, default=3.0)
    dm.add_argument("--log-dir", default="logs")
    dm.set_defaults(func=cmd_demo)

    se = sub.add_parser("selftest", help="built-in end-to-end smoke test")
    se.set_defaults(func=cmd_selftest)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "run" and args.duration is None:
        args.duration = None  # run until interrupted
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\ninterrupted; restoring any applied policies ...")
        return 130
    except ContractError as e:
        print(f"contract error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
