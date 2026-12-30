"""Child workload programs for the ARC laboratory.

Invoked as:  python -m experiments.lab.children <mode> [options]
Modes: hog (fixed CPU work), probe (foreground burst latency),
dummy (sleep), crash (SIGABRT self), overhead (run ARC engine in-process),
apply-and-die (journal + affinity mutation, then abrupt os._exit).
"""
import argparse
import json
import os
import signal
import sys
import time


def _spin(n):
    x = 0
    for i in range(n):
        x += i
    return x


def main():
    p = argparse.ArgumentParser()
    p.add_argument("mode")
    p.add_argument("--iterations", type=int, default=25_000_000)
    p.add_argument("--bursts", type=int, default=220)
    p.add_argument("--burst-iterations", type=int, default=60_000)
    p.add_argument("--out", default=None)
    p.add_argument("--duration", type=float, default=8.0)
    p.add_argument("--interval", type=float, default=1.0)
    p.add_argument("--state-dir", default=None)
    p.add_argument("--pid", type=int, default=None)
    p.add_argument("--cpus", default="0")
    p.add_argument("--marker", default="lab-dummy")
    args = p.parse_args()

    if args.mode == "hog":
        t0 = time.perf_counter()
        total = _spin(args.iterations)
        elapsed = time.perf_counter() - t0
        print(json.dumps({"done": True, "elapsed_sec": elapsed, "checksum": total % 1_000_003}), flush=True)
    elif args.mode == "probe":
        latencies = []
        for _ in range(args.bursts):
            t0 = time.perf_counter()
            _spin(args.burst_iterations)
            latencies.append((time.perf_counter() - t0) * 1000.0)
        payload = {"latencies_ms": latencies}
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(payload, f)
        print(json.dumps({"bursts": len(latencies)}), flush=True)
    elif args.mode == "dummy":
        print(f"dummy-ready {args.marker} pid={os.getpid()}", flush=True)
        while True:
            time.sleep(3600)
    elif args.mode == "crash":
        # Brief delay so a supervising ARC can apply/restore its policy first.
        time.sleep(0.3)
        sys.stdout.flush()
        os.kill(os.getpid(), signal.SIGABRT)
        time.sleep(10)
    elif args.mode == "overhead":
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        import psutil
        from arc.contracts import validate_contract_dict
        from arc.engine import ArcEngine
        from arc.logger import ExecutionLog
        from arc.monitors import RealMonitor

        contract = validate_contract_dict({
            "name": "lab-benign",
            "trigger": {"type": "process_appears", "match": "never-matches-lab-xyz"},
            "actions": [{"type": "log", "message": "noop"}]})
        me = psutil.Process()
        cpu0 = me.cpu_times()
        t0 = time.monotonic()
        eng = ArcEngine([contract], monitor=RealMonitor(),
                        log=ExecutionLog(echo=False), interval=args.interval)
        eng.run(duration=args.duration)
        wall = time.monotonic() - t0
        cpu1 = me.cpu_times()
        delta = (cpu1.user - cpu0.user) + (cpu1.system - cpu0.system)
        print(json.dumps({
            "wall_sec": wall, "cpu_time_sec": delta,
            "cpu_pct_one_core": 100.0 * delta / wall if wall else 0.0,
            "rss_mb": me.memory_info().rss / (1024 * 1024),
            "samples": eng.samples_seen, "interval": args.interval}), flush=True)
    elif args.mode == "apply-and-die":
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        import psutil
        from arc.recovery import RecoveryJournal

        journal = RecoveryJournal(os.path.join(args.state_dir, "recovery.sqlite3"))
        proc = psutil.Process(args.pid)
        requested = [int(c) for c in args.cpus.split(",")]
        previous = {"cpus": proc.cpu_affinity()}
        op = journal.prepare(action_type="set_affinity", pid=args.pid,
                             process_create_time=proc.create_time(),
                             previous_state=previous,
                             requested_state={"cpus": requested}, owner="lab-fi1")
        proc.cpu_affinity(requested)
        if sorted(proc.cpu_affinity()) != sorted(requested):
            os._exit(4)
        journal.mark_applied(op)
        os._exit(3)  # abrupt: no close, no restore
    else:
        p.error(f"unknown mode {args.mode}")


if __name__ == "__main__":
    main()
