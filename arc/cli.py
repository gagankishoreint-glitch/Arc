"""ARC command-line interface.

Commands:
  validate   - check a contract file against the schema
  run        - run the contract engine (--contracts), or supervise a
               workload command (`arc run -- <command>`, no YAML needed)
  simulate   - replay a synthetic scenario through the same engine
  selftest   - built-in end-to-end smoke test (safe, no privileges needed)
  status     - print capability report for the current platform
  explain    - explain what ARC changed, why, and the recovery outcome
  history    - list past sessions and workload receipts in the log directory
  recovery   - inspect/retry/abandon unresolved recovery-journal records
  recover    - alias for `recovery retry` (bare), or status/abandon actions
  doctor     - diagnose platform capabilities and recovery state
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from . import __version__
from .actions import BaseExecutor, SystemExecutor
from .adapters import detect_adapter
from .capability import CapabilityRegistry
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
                f"Inspect journal: {journal.path}. Manage records with "
                "`arc recovery status`, `arc recovery retry`, or "
                "`arc recovery abandon <operation_id> --reason ...`."
            )
        yield SystemExecutor(recovery_journal=journal), journal, report
    finally:
        if journal is not None:
            journal.close()
        lock.release()


@contextmanager
def _locked_journal(state_dir):
    """Open the recovery journal under the single-instance lock.

    Raises RuntimeError when another ARC instance owns the state directory,
    so operator mutations never race a live engine.
    """
    state = Path(state_dir).expanduser()
    lock = ProcessLock(state / "arc.lock")
    if not lock.acquire():
        raise RuntimeError(
            f"another ARC instance owns {state / 'arc.lock'}; "
            "stop it before modifying recovery records")
    journal = None
    try:
        journal = RecoveryJournal(state / "recovery.sqlite3")
        yield journal
    finally:
        if journal is not None:
            journal.close()
        lock.release()


def cmd_recovery_status(args) -> int:
    """List unresolved journal records. Exit 1 while any exist (health check)."""
    state = Path(args.state_dir).expanduser()
    journal = RecoveryJournal(state / "recovery.sqlite3")
    try:
        pending = journal.pending()
    finally:
        journal.close()
    if args.json:
        print(json.dumps({"pending": pending}, indent=2, default=str))
    elif not pending:
        print(f"no unresolved recovery records in {state / 'recovery.sqlite3'}")
    else:
        print(f"{len(pending)} unresolved recovery record(s) in {state}:")
        for r in pending:
            created = time.strftime("%Y-%m-%d %H:%M:%S",
                                    time.localtime(r["created_at"]))
            print(f"  {r['operation_id']}  {r['action_type']} pid={r['pid']} "
                  f"owner={r.get('owner') or '-'} "
                  f"status={r['status']} boot={r['boot_id']} created={created}")
            print(f"    previous={r['previous_state']} requested={r['requested_state']}"
                  + (f" error={r['error']}" if r.get("error") else ""))
            print(f"    retry:  arc recovery retry --state-dir {state}")
            print(f"    abandon: arc recovery abandon {r['operation_id']} "
                  f"--reason \"<why this is safe>\" --state-dir {state}")
    return 1 if pending else 0


def cmd_recovery_retry(args) -> int:
    """Re-attempt startup recovery for all pending records. Exit 1 if any remain."""
    with _locked_journal(args.state_dir) as journal:
        report = journal.recover_pending(restore_process_state)
        remaining = journal.pending()
    if args.json:
        print(json.dumps({"report": report, "remaining": len(remaining)},
                         indent=2, default=str))
    else:
        print("recovery retry:", json.dumps(report))
        print(f"{len(remaining)} unresolved record(s) remain"
              + ("" if not remaining else "; inspect with `arc recovery status`"))
    return 0 if not remaining else 1


def cmd_recovery_abandon(args) -> int:
    """Mark one record abandoned with an auditable reason (operator decision)."""
    with _locked_journal(args.state_dir) as journal:
        try:
            journal.mark_abandoned(args.operation_id, args.reason)
        except ValueError as e:
            print(f"cannot abandon operation: {e}", file=sys.stderr)
            return 1
        remaining = journal.pending()
    print(f"abandoned {args.operation_id}: {args.reason}")
    print(f"{len(remaining)} unresolved record(s) remain")
    return 0


def _format_explain_event(e: dict) -> str:
    wall = e.get("wall") or (time.strftime("%H:%M:%S", time.localtime(e["ts"]))
                             if isinstance(e.get("ts"), (int, float)) else "??:??:??")
    event = e.get("event", "?")
    contract = e.get("contract", "?")
    detail = ""
    if event == "TRIGGER_ON":
        parts = [f"trigger={e['trigger']}"] if e.get("trigger") else []
        if e.get("desc"):
            parts.append(f"desc={e['desc']}")
        detail = " ".join(parts)
    elif event == "ACTIONS_APPLIED":
        bits = []
        for t in e.get("targets") or []:
            if isinstance(t, dict):
                prev, new = t.get("prev") or {}, t.get("new") or {}
                # Show resource-state keys present on both sides only:
                # dry-run changes also carry action metadata (optional,
                # message, ...) and one-sided keys that are not a transition.
                state_keys = {"nice", "cpus", "status", "signal", "cgroup_path"}
                common = set(prev) & set(new)
                keys = (sorted(common & state_keys) or sorted(common)
                        or sorted(set(prev) | set(new)))
                diffs = [f"{k} {prev.get(k)} -> {new.get(k)}"
                         for k in keys
                         if prev.get(k) != new.get(k)]
                bits.append(f"pid {t.get('pid')}: " + (", ".join(diffs) or "applied"))
        detail = f"action={e.get('action')} " + "; ".join(bits)
        if e.get("note"):
            detail += f" ({e['note']})"
    elif event == "RESTORED":
        detail = f"restored {e.get('restored')}/{e.get('of')}"
    elif event == "ACTION_SKIPPED":
        detail = f"action={e.get('action')} reason={e.get('reason')}"
    elif event != "ENGINE_START":
        extras = {k: v for k, v in e.items()
                  if k not in ("ts", "wall", "event", "contract")}
        if event == "ENGINE_STOP":
            extras.pop("summary", None)
        detail = " ".join(f"{k}={v}" for k, v in extras.items())
    return f"[{wall}] {event:<15} {contract} {detail}".rstrip()


def cmd_explain(args) -> int:
    """Explain what ARC changed, why, and the recovery outcome.

    Reads the JSONL audit log (latest file in --log-dir, or --log) and the
    recovery journal's unresolved records. Prints facts from those records
    only; it never claims restoration succeeded beyond what they show.
    """
    if args.limit is not None and args.limit < 1:
        print("error: --limit must be >= 1", file=sys.stderr)
        return 1
    if args.log:
        path = Path(args.log)
        if not path.is_file():
            print(f"error: log file not found: {path}", file=sys.stderr)
            return 1
    else:
        log_dir = Path(args.log_dir)
        if not log_dir.is_dir():
            print(f"error: log directory not found: {log_dir}", file=sys.stderr)
            return 1
        candidates = sorted(log_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
        if not candidates:
            print(f"error: no .jsonl logs in {log_dir}", file=sys.stderr)
            return 1
        path = candidates[-1]

    entries, skipped = [], 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                skipped += 1

    shown = [e for e in entries
             if args.contract is None or e.get("contract") == args.contract]
    if args.limit is not None:
        shown = shown[-args.limit:]

    summary: dict = {}
    for e in shown:
        summary[e.get("event", "?")] = summary.get(e.get("event", "?"), 0) + 1
    restored_total = sum(int(e.get("restored") or 0) for e in shown
                         if e.get("event") == "RESTORED")
    changes_total = sum(int(e.get("of") or 0) for e in shown
                        if e.get("event") == "RESTORED")

    pending = []
    state = Path(args.state_dir).expanduser()
    db_path = state / "recovery.sqlite3"
    if db_path.is_file():
        journal = RecoveryJournal(db_path)
        try:
            pending = journal.pending()
        finally:
            journal.close()

    if args.json:
        print(json.dumps({
            "log_file": str(path),
            "events": shown,
            "summary": summary,
            "restored_total": restored_total,
            "changes_total": changes_total,
            "skipped_lines": skipped,
            "pending_recovery": pending,
        }, indent=2, default=str))
        return 0

    print(f"ARC explanation - log: {path} ({len(entries)} events"
          + (f", {skipped} unreadable line(s) skipped" if skipped else "") + ")")
    for e in shown:
        print(_format_explain_event(e))
    print(f"summary: {json.dumps(summary)}")
    print(f"restored {restored_total}/{changes_total} change(s) per RESTORED events above")
    if pending:
        print(f"unresolved recovery records: {len(pending)}")
        for r in pending:
            print(f"  {r['operation_id']}  {r['action_type']} pid={r['pid']} "
                  f"status={r['status']}")
        print("  manage with: arc recovery status")
    else:
        print("unresolved recovery records: 0")
    return 0


def cmd_recover(args) -> int:
    """Alias for the recovery actions: bare `arc recover` retries recovery."""
    action = getattr(args, "action", None) or "retry"
    shim = SimpleNamespace(state_dir=args.state_dir,
                           json=getattr(args, "json", False))
    if action == "status":
        return cmd_recovery_status(shim)
    if action == "retry":
        return cmd_recovery_retry(shim)
    if action == "abandon":
        if not getattr(args, "operation_id", None) or not getattr(args, "reason", None):
            print("error: arc recover abandon requires <operation_id> --reason \"...\"",
                  file=sys.stderr)
            return 1
        shim.operation_id = args.operation_id
        shim.reason = args.reason
        return cmd_recovery_abandon(shim)
    print(f"error: unknown recover action {action!r}", file=sys.stderr)
    return 1


def cmd_history(args) -> int:
    """List past contract-engine sessions and workload run receipts."""
    if args.limit is not None and args.limit < 1:
        print("error: --limit must be >= 1", file=sys.stderr)
        return 1
    log_dir = Path(args.log_dir)
    entries = []
    if log_dir.is_dir():
        for path in sorted(log_dir.glob("arc-run-*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            restorations = data.get("restorations") or []
            restored = sum(1 for r in restorations if r.get("status") == "restored")
            entries.append({
                "kind": "workload",
                "ts": data.get("started_at") or path.stat().st_mtime,
                "command": " ".join(str(c) for c in data.get("command") or []),
                "exit_code": data.get("exit_code"),
                "interrupted": bool(data.get("interrupted")),
                "restored": f"{restored}/{len(restorations)}",
                "path": str(path),
            })
        for path in sorted(log_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)[-50:]:
            contracts, ts, summary = [], path.stat().st_mtime, {}
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("event") == "ENGINE_START":
                        ts = event.get("ts", ts)
                        contracts = event.get("contracts") or []
                    elif event.get("event") == "ENGINE_STOP" and event.get("summary"):
                        summary = event["summary"]
            except OSError:
                continue
            entries.append({
                "kind": "session",
                "ts": ts,
                "contracts": contracts,
                "summary": summary,
                "path": str(path),
            })
    entries.sort(key=lambda e: e["ts"], reverse=True)
    entries = entries[:args.limit] if args.limit else entries

    if args.json:
        print(json.dumps({"history": entries}, indent=2, default=str))
        return 0
    if not entries:
        print(f"no history in {log_dir} (run `arc run -- <command>` or `arc run --contracts FILE` first)")
        return 0
    for e in entries:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e["ts"]))
        if e["kind"] == "workload":
            print(f"{when}  workload exit={e['exit_code']} restored={e['restored']} "
                  f"interrupted={e['interrupted']}  {e['command']}  ({e['path']})")
        else:
            counts = " ".join(f"{k}={v}" for k, v in (e["summary"] or {}).items())
            print(f"{when}  session contracts={','.join(e['contracts']) or '-'} {counts}  ({e['path']})")
    return 0


def cmd_doctor(args) -> int:
    """Diagnose platform, capabilities and recovery state. Exit 1 on errors."""
    checks = []

    def add(name, status, message):
        checks.append({"name": name, "status": status, "message": message})

    adapter = detect_adapter()
    registry = CapabilityRegistry(adapter.os_name)
    add("platform", "ok",
        f"{sys.platform} · adapter {adapter.os_name} · Python {platform.python_version()}")
    for cap_name, info in registry.snapshot().items():
        status = "ok" if info["state"] == "available" else "warn"
        detail = f"{info['state']}"
        if info["reason"]:
            detail += f" — {info['reason']}"
        if info["requires_privilege"]:
            detail += " [privilege required]"
        add(f"capability {cap_name}", status, detail)

    pending = 0
    state = Path(args.state_dir).expanduser()
    db_path = state / "recovery.sqlite3"
    if db_path.is_file():
        journal = RecoveryJournal(db_path)
        try:
            pending = len(journal.pending())
        finally:
            journal.close()
        if pending:
            add("recovery journal", "error",
                f"{pending} unresolved record(s) — run `arc recover status`")
        else:
            add("recovery journal", "ok", "no unresolved recovery records")
    else:
        add("recovery journal", "ok", f"no journal yet at {db_path}")

    lock_path = state / "arc.lock"
    if lock_path.exists():
        lock = ProcessLock(lock_path)
        if lock.acquire():
            lock.release()
            add("state lock", "ok", "free (no live ARC instance owns this state dir)")
        else:
            add("state lock", "warn", "held by another ARC instance")
    else:
        add("state lock", "ok", "free (no live ARC instance owns this state dir)")

    log_dir = Path(args.log_dir)
    if log_dir.is_dir():
        add("log directory", "ok" if os.access(log_dir, os.W_OK) else "error",
            f"{log_dir} exists" + ("" if os.access(log_dir, os.W_OK) else " but is not writable"))
    elif log_dir.exists():
        add("log directory", "error", f"{log_dir} exists but is not a directory")
    else:
        add("log directory", "warn", f"{log_dir} does not exist yet (created on next run)")

    if args.json:
        print(json.dumps({
            "checks": checks,
            "capabilities": registry.snapshot(),
            "adapter": adapter.os_name,
            "pending_recovery": pending,
        }, indent=2, default=str))
    else:
        for c in checks:
            print(f"{c['status'].upper():<5} {c['name']}: {c['message']}")
    return 1 if any(c["status"] == "error" for c in checks) else 0


def _workload_command(args) -> list:
    command = list(getattr(args, "command", None) or [])
    if command and command[0] == "--":
        command = command[1:]
    return command


def cmd_run(args) -> int:
    command = _workload_command(args)
    if args.interval <= 0:
        print("error: --interval must be > 0", file=sys.stderr)
        return 1
    if command and args.contracts:
        print("error: provide either --contracts (engine mode) or a workload "
              "command after --, not both", file=sys.stderr)
        return 1
    if command:
        if not (-20 <= args.workload_nice <= 19):
            print("error: --workload-nice must be between -20 and 19", file=sys.stderr)
            return 1
        if args.duration is not None and args.duration < 0:
            print("error: --duration must be >= 0", file=sys.stderr)
            return 1
        if not (0 <= args.foreground_min_cpu <= 100):
            print("error: --foreground-min-cpu must be between 0 and 100", file=sys.stderr)
            return 1
        if args.foreground_limit < 1:
            print("error: --foreground-limit must be >= 1", file=sys.stderr)
            return 1
        if args.terminate_grace < 0:
            print("error: --terminate-grace must be >= 0", file=sys.stderr)
            return 1
        from .workload import WorkloadRunner, receipt_exit_code

        with managed_executor(args.state_dir) as (executor, journal, recovery):
            if any(recovery.values()):
                print("startup recovery:", json.dumps(recovery), file=sys.stderr)
            runner = WorkloadRunner(
                command, adapter=executor.adapter, journal=journal,
                log_dir=args.log_dir, protect_foreground=args.protect_foreground,
                foreground_min_cpu=args.foreground_min_cpu,
                foreground_limit=args.foreground_limit,
                workload_nice=args.workload_nice, duration=args.duration,
                terminate_grace=args.terminate_grace)
            receipt = runner.run()
        return receipt_exit_code(receipt)
    if not args.contracts:
        print("error: arc run needs --contracts FILE (engine mode) or a workload "
              "command: arc run -- <command>", file=sys.stderr)
        return 1
    with managed_executor(args.state_dir) as (executor, _journal, recovery):
        if any(recovery.values()):
            print("startup recovery:", json.dumps(recovery))
        engine = _run_engine(args, monitor=None, executor=executor, log_dir=args.log_dir)
        print("summary:", json.dumps(engine.log.summary()))
        engine.log.close()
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
    print("capabilities (structured):")
    for name, info in CapabilityRegistry().snapshot().items():
        detail = f"  {info['reason']}" if info["reason"] else ""
        priv = " [privilege required]" if info["requires_privilege"] else ""
        print(f"  {name:<16} {info['state']:<12}{detail}{priv}")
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
            log.close()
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
            log.close()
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
        sp.add_argument("--contracts", required=(name == "simulate"), default=None,
                        help="YAML contract file (engine mode; omit when running "
                             "a workload command after --)")
        sp.add_argument("--interval", type=float, default=1.0)
        sp.add_argument("--duration", type=float, default=None,
                        help="stop after N seconds (workload mode: terminate after N seconds)")
        sp.add_argument("--log-dir", default="logs")
        sp.add_argument("--state-dir", default=str(_default_state_dir()),
                        help="ARC recovery state directory (live execution only)")
        if name == "run":
            sp.add_argument("command", nargs=argparse.REMAINDER,
                            help="workload command, e.g. arc run -- make test")
            sp.add_argument("--workload-nice", type=int, default=-5,
                            help="nice value requested for the workload "
                                 "(default -5; skipped when not authorized)")
            sp.add_argument("--protect-foreground", action="store_true",
                            help="deprioritise other heavy processes while the workload "
                                 "runs (modifies other processes; off by default)")
            sp.add_argument("--foreground-min-cpu", type=float, default=50.0,
                            help="min CPU %% for foreground protection targets")
            sp.add_argument("--foreground-limit", type=int, default=3,
                            help="max processes deprioritised by foreground protection")
            sp.add_argument("--terminate-grace", type=float, default=2.0,
                            help="seconds between SIGTERM and SIGKILL on interruption/timeout")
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

    rec = sub.add_parser("recovery",
                         help="inspect and resolve pending recovery-journal records")
    rec_sub = rec.add_subparsers(dest="recovery_cmd", required=True)
    rs = rec_sub.add_parser("status",
                            help="list unresolved records (exit 1 while any exist)")
    rs.add_argument("--state-dir", default=str(_default_state_dir()))
    rs.add_argument("--json", action="store_true")
    rs.set_defaults(func=cmd_recovery_status)
    rr = rec_sub.add_parser("retry",
                            help="re-attempt recovery of pending records (exit 1 if any remain)")
    rr.add_argument("--state-dir", default=str(_default_state_dir()))
    rr.add_argument("--json", action="store_true")
    rr.set_defaults(func=cmd_recovery_retry)
    ra = rec_sub.add_parser("abandon",
                            help="mark one record abandoned with a required reason")
    ra.add_argument("operation_id")
    ra.add_argument("--reason", required=True,
                    help="why abandoning this operation is safe (recorded in the journal)")
    ra.add_argument("--state-dir", default=str(_default_state_dir()))
    ra.set_defaults(func=cmd_recovery_abandon)

    ex = sub.add_parser("explain",
                        help="explain what ARC changed, why, and the recovery outcome")
    ex.add_argument("--log-dir", default="logs")
    ex.add_argument("--log", default=None,
                    help="specific .jsonl log file (default: latest in --log-dir)")
    ex.add_argument("--contract", default=None, help="only show this contract")
    ex.add_argument("--limit", type=int, default=None, help="show only the last N events")
    ex.add_argument("--state-dir", default=str(_default_state_dir()))
    ex.add_argument("--json", action="store_true")
    ex.set_defaults(func=cmd_explain)

    hi = sub.add_parser("history",
                        help="list past sessions and workload receipts in the log directory")
    hi.add_argument("--log-dir", default="logs")
    hi.add_argument("--limit", type=int, default=20)
    hi.add_argument("--json", action="store_true")
    hi.set_defaults(func=cmd_history)

    rv = sub.add_parser("recover",
                        help="recover pending resource changes (bare = retry; "
                             "or `recover status`, `recover abandon <id> --reason ...`)")
    rv.add_argument("action", nargs="?", choices=("status", "retry", "abandon"), default=None,
                    help="default: retry")
    rv.add_argument("operation_id", nargs="?", default=None,
                    help="operation id (abandon only)")
    rv.add_argument("--reason", default=None,
                    help="why abandoning is safe (abandon only; recorded in the journal)")
    rv.add_argument("--state-dir", default=str(_default_state_dir()))
    rv.add_argument("--json", action="store_true")
    rv.set_defaults(func=cmd_recover)

    dr = sub.add_parser("doctor",
                        help="diagnose platform capabilities and recovery state")
    dr.add_argument("--state-dir", default=str(_default_state_dir()))
    dr.add_argument("--log-dir", default="logs")
    dr.add_argument("--json", action="store_true")
    dr.set_defaults(func=cmd_doctor)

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
    except (RuntimeError, OSError) as e:
        # Routine operational failures (lock held, missing files, recovery
        # incomplete) are exit-1 errors with a message, not tracebacks.
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
