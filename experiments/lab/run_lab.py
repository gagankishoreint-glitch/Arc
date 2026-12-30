"""ARC reliability & performance laboratory runner.

Compares, on the *current* machine only:
  A. baseline without ARC
  B. ARC with resource management enabled (hogs deprioritised via
     SystemExecutor — the lever available without CAP_SYS_NICE; see
     README.md methodology for the exact privileged/unprivileged split)

Experiments:
  L1 foreground latency (P50/P95/P99) + background completion, paired
     ABBA-ordered trials with raw per-burst latencies preserved.
  L2 ARC engine overhead (subprocess, % of one core + RSS).
  L3 resource modification & restoration success rates per action.
  L4 failure injections FI-1..FI-6 (abrupt termination, partial
     completion, permission loss, external modification, workload
     crash, simulated restart).

Outputs (timestamped, never overwritten): results/runs/<run-id>.json
(machine-readable raw evidence) and <run-id>.md (human report), plus
results/REPORT.md / results/latest.json convenience copies of the newest
run. Failed trials/experiments are recorded with errors, never dropped.

Targets from the product hypothesis are evaluated as hypotheses against
this run's evidence; nothing here is a general performance claim.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
ROOT = LAB_DIR.parents[1]
sys.path.insert(0, str(ROOT))

import psutil  # noqa: E402

from arc import platform_compat as cap  # noqa: E402
from arc.actions import SystemExecutor  # noqa: E402
from arc.adapters import detect_adapter  # noqa: E402
from arc.capability import CapabilityRegistry  # noqa: E402
from arc.events import ProcessInfo, SystemSample, BatteryInfo  # noqa: E402
from arc.monitors import RealMonitor  # noqa: E402

PY = sys.executable
CHILDREN = [PY, "-m", "experiments.lab.children"]
ENV = {**os.environ, "PYTHONPATH": str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
TARGETS = {
    "foreground_p95_improvement_pct": 30.0,
    "background_regression_max_pct": 15.0,
    "arc_overhead_max_pct_one_core": 1.0,
}


def percentile(data, pct):
    """Percentile with linear interpolation (numpy 'linear' method)."""
    if not data:
        return None
    xs = sorted(data)
    if len(xs) == 1:
        return xs[0]
    rank = (pct / 100.0) * (len(xs) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(xs) - 1)
    frac = rank - lo
    return xs[lo] * (1 - frac) + xs[hi] * frac


def latency_summary(latencies):
    if not latencies:
        return {"n": 0}
    return {
        "n": len(latencies),
        "p50_ms": round(percentile(latencies, 50), 4),
        "p95_ms": round(percentile(latencies, 95), 4),
        "p99_ms": round(percentile(latencies, 99), 4),
        "mean_ms": round(statistics.fmean(latencies), 4),
        "min_ms": round(min(latencies), 4),
        "max_ms": round(max(latencies), 4),
    }


def median_or_none(values):
    vals = [v for v in values if v is not None]
    return round(statistics.median(vals), 4) if vals else None


def spawn_child(mode_args, **kw):
    return subprocess.Popen(CHILDREN + mode_args, cwd=str(ROOT), env=ENV, **kw)


def kill_quietly(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def proc_info(pid):
    p = psutil.Process(pid)
    return ProcessInfo(pid=pid, name=p.name(), cmdline=" ".join(p.cmdline() or []),
                       cpu_percent=0.0, mem_percent=0.0, nice=p.nice(),
                       status=p.status(), create_time=p.create_time())


def git_evidence():
    def run(*a):
        try:
            return subprocess.run(["git", *a], cwd=str(ROOT), capture_output=True,
                                  text=True, timeout=10).stdout.strip()
        except Exception as e:  # pragma: no cover
            return f"<{e}>"

    status = run("status", "--porcelain")
    return {"head": run("rev-parse", "HEAD"),
            "dirty_files": len(status.splitlines()) if status else 0}


def environment():
    from arc.resource_intelligence import profile_hardware

    try:
        profile = profile_hardware(detect_gpu=False).to_dict()
    except Exception as e:  # pragma: no cover
        profile = {"error": str(e)}
    try:
        load = list(psutil.getloadavg())
    except Exception:
        load = None
    return {
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "psutil": psutil.__version__,
        "cpu_count": psutil.cpu_count(logical=True),
        "loadavg_start": load,
        "adapter": detect_adapter().os_name,
        "can_raise_priority": cap.can_raise_priority(),
        "capabilities": CapabilityRegistry().snapshot(),
        "hardware_profile": profile,
        "git": git_evidence(),
    }


# --------------------------------------------------------------------- L1
def run_l1_trial(config, params, tmp):
    """One paired trial: hogs + foreground probe, with/without ARC."""
    hogs = []
    probe = None
    mod_outcomes = []
    executor = SystemExecutor() if config == "arc" else None
    try:
        start = time.monotonic()
        for _ in range(params["hog_count"]):
            hogs.append(spawn_child(["hog", "--iterations", str(params["hog_iterations"])]))
        out_file = tmp / f"probe-{config}-{time.time_ns()}.json"
        probe = spawn_child(["probe", "--bursts", str(params["bursts"]),
                             "--burst-iterations", str(params["burst_iterations"]),
                             "--out", str(out_file)])

        if config == "arc":
            sample = SystemSample(ts=time.time(), cpu_percent=0, mem_percent=0, load1=None,
                                  battery=BatteryInfo(None, None),
                                  procs=[proc_info(h.pid) for h in hogs])
            for h in hogs:
                result = executor.apply(
                    {"type": "set_nice", "target": {"pid": h.pid}, "nice": params["arc_nice"]},
                    sample, owner="lab-l1")
                mod_outcomes.append({
                    "pid": h.pid, "status": result.status, "code": result.code,
                    "message": result.message,
                    "verified": any(c.pid == h.pid for c in result.changes)})

        cpu_samples = []
        rss_samples = {"probe": [], "hog0": [], "hog1": []}
        hog_done = {}
        deadline = start + params["trial_timeout_sec"]
        while True:
            now = time.monotonic()
            for h in hogs:
                if h.pid not in hog_done and h.poll() is not None:
                    hog_done[h.pid] = round(now - start, 3)
            if probe.poll() is not None and len(hog_done) == len(hogs):
                break
            if now > deadline:
                raise TimeoutError(f"trial exceeded {params['trial_timeout_sec']}s")
            cpu_samples.append(psutil.cpu_percent(interval=None))
            # RSS while processes are alive (same cadence in both configs,
            # so the small observer cost is paired and cancels).
            for label, proc in [("probe", probe)] + \
                    [(f"hog{i}", h) for i, h in enumerate(hogs)]:
                try:
                    rss_samples[label].append(
                        psutil.Process(proc.pid).memory_info().rss / 1048576)
                except Exception:
                    pass
            time.sleep(0.05)

        latencies = []
        if out_file.exists():
            latencies = json.loads(out_file.read_text()).get("latencies_ms", [])
        rss = {}
        for label, samples in rss_samples.items():
            rss[label] = {
                "max_mb": round(max(samples), 2) if samples else None,
                "last_mb": round(samples[-1], 2) if samples else None,
                "samples": len(samples),
            }
        return {
            "config": config,
            "probe_latency": latency_summary(latencies),
            "probe_latencies_ms_raw": [round(x, 4) for x in latencies],
            "hog_completion_sec": hog_done,
            "background_completion_sec": max(hog_done.values()) if hog_done else None,
            "probe_exit_code": probe.returncode,
            "hog_exit_codes": [h.returncode for h in hogs],
            "arc_modifications": mod_outcomes,
            "system_cpu_percent_mean": round(statistics.fmean(cpu_samples), 2) if cpu_samples else None,
            "system_cpu_percent_max": max(cpu_samples) if cpu_samples else None,
            "memory_percent_end": round(psutil.virtual_memory().percent, 2),
            "rss_mb": rss,
            "trial_wall_sec": round(time.monotonic() - start, 3),
        }
    finally:
        if probe is not None:
            kill_quietly(probe)
        for h in hogs:
            kill_quietly(h)


def experiment_l1(params, tmp_root):
    trials = []
    errors = []
    for i in range(params["trials"]):
        # ABBA-ish ordering: alternate which config goes first each round.
        order = ["baseline", "arc"] if i % 2 == 0 else ["arc", "baseline"]
        for position, config in enumerate(order):
            try:
                trial = run_l1_trial(config, params, tmp_root)
                trial["trial"] = i
                trial["order_position"] = position
                trials.append(trial)
            except Exception as e:
                errors.append({"trial": i, "config": config, "order_position": position,
                               "error": f"{type(e).__name__}: {e}"})
            time.sleep(params["settle_sec"])

    def by_config(cfg):
        return [t for t in trials if t["config"] == cfg]

    base, arc = by_config("baseline"), by_config("arc")
    base_p95 = median_or_none([t["probe_latency"].get("p95_ms") for t in base])
    arc_p95 = median_or_none([t["probe_latency"].get("p95_ms") for t in arc])
    base_bg = median_or_none([t["background_completion_sec"] for t in base])
    arc_bg = median_or_none([t["background_completion_sec"] for t in arc])

    def improvement(b, a):
        return round(100.0 * (b - a) / b, 2) if b and a is not None else None

    def regression(b, a):
        return round(100.0 * (a - b) / b, 2) if b and a is not None else None

    fg_improvement = improvement(base_p95, arc_p95)
    bg_regression = regression(base_bg, arc_bg)
    return {
        "params": params,
        "trials": trials,
        "errors": errors,
        "aggregate": {
            "baseline_p95_median_ms": base_p95,
            "arc_p95_median_ms": arc_p95,
            "foreground_p95_improvement_pct": fg_improvement,
            "baseline_background_median_sec": base_bg,
            "arc_background_median_sec": arc_bg,
            "background_regression_pct": bg_regression,
            "baseline_modification_success": None,  # no modifications by design
            "arc_modification_success_rate": (
                round(sum(1 for t in arc for m in t["arc_modifications"] if m["verified"])
                      / max(1, sum(len(t["arc_modifications"]) for t in arc)), 4)
                if arc else None),
        },
        "hypothesis_evaluation": {
            "foreground_p95": {
                "target_pct": TARGETS["foreground_p95_improvement_pct"],
                "observed_pct": fg_improvement,
                "verdict": ("inconclusive" if len(base) < 3 or len(arc) < 3
                            else "supported" if fg_improvement is not None
                            and fg_improvement >= TARGETS["foreground_p95_improvement_pct"]
                            else "not_supported"),
            },
            "background_regression": {
                "target_max_pct": TARGETS["background_regression_max_pct"],
                "observed_pct": bg_regression,
                "verdict": ("inconclusive" if len(base) < 3 or len(arc) < 3
                            else "supported" if bg_regression is not None
                            and bg_regression <= TARGETS["background_regression_max_pct"]
                            else "not_supported"),
            },
        },
    }


# --------------------------------------------------------------------- L2
def experiment_l2(params):
    rows, errors = [], []
    for interval in params["overhead_intervals"]:
        for trial in range(params["overhead_trials"]):
            proc = None
            try:
                proc = spawn_child(["overhead", "--duration", str(params["overhead_duration_sec"]),
                                    "--interval", str(interval)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                out, err = proc.communicate(timeout=params["overhead_duration_sec"] + 30)
                data = json.loads(out.strip().splitlines()[-1])
                data["trial"] = trial
                rows.append(data)
            except Exception as e:
                errors.append({"interval": interval, "trial": trial,
                               "error": f"{type(e).__name__}: {e}"})
            finally:
                kill_quietly(proc)
    at_1s = [r["cpu_pct_one_core"] for r in rows if r.get("interval") == 1.0]
    overhead = median_or_none(at_1s)
    return {
        "params": params, "trials": rows, "errors": errors,
        "aggregate": {"overhead_pct_one_core_at_1s_median": overhead},
        "hypothesis_evaluation": {
            "arc_overhead": {
                "target_max_pct_one_core": TARGETS["arc_overhead_max_pct_one_core"],
                "observed_pct_one_core": overhead,
                "verdict": ("inconclusive" if not at_1s
                            else "supported" if overhead is not None
                            and overhead < TARGETS["arc_overhead_max_pct_one_core"]
                            else "not_supported"),
            }},
    }


# --------------------------------------------------------------------- L3
def spawn_dummy():
    return spawn_child(["dummy", "--marker", "lab-l3-dummy"])


def experiment_l3(tmp_root):
    from arc.recovery import RecoveryJournal

    trials = []
    adapter = detect_adapter()
    journal = RecoveryJournal(tmp_root / "l3.sqlite3")

    def run_trials(action, n, setup):
        ex = SystemExecutor(recovery_journal=journal)
        for _ in range(n):
            child = spawn_dummy()
            target = None
            try:
                time.sleep(0.25)
                target, action_dict = setup(child)
                sample = RealMonitor().sample()
                t0 = time.monotonic()
                result = ex.apply(action_dict, sample, owner="lab-l3")
                applied_change = next((c for c in result.changes if c.pid == target.pid), None)
                apply_duration = round(time.monotonic() - t0, 4)
                restored = False
                restore_code = ""
                if applied_change is not None:
                    t0 = time.monotonic()
                    ok = ex.restore(applied_change)
                    verify = adapter.read_process_state(target.pid)
                    restored = bool(ok and verify.ok
                                    and _matches_original(action, verify.observed, applied_change))
                    restore_code = "" if ok else "restore_returned_false"
                    restore_duration = round(time.monotonic() - t0, 4)
                else:
                    restore_duration = None
                trials.append({
                    "action": action, "pid": target.pid,
                    "apply_status": result.status, "apply_code": result.code,
                    "apply_verified": applied_change is not None,
                    "apply_duration_sec": apply_duration,
                    "restore_verified": restored, "restore_code": restore_code,
                    "restore_duration_sec": restore_duration,
                })
            except Exception as e:
                trials.append({"action": action, "pid": getattr(target, "pid", None),
                               "error": f"{type(e).__name__}: {e}"})
            finally:
                kill_quietly(child)

    def setup_nice(child):
        return child, {"type": "set_nice", "target": {"pid": child.pid}, "nice": 10}

    def setup_affinity(child):
        return child, {"type": "set_affinity", "target": {"pid": child.pid}, "cpus": [0]}

    def setup_suspend(child):
        return child, {"type": "suspend", "target": {"pid": child.pid}}

    run_trials("set_nice", 10, setup_nice)
    run_trials("set_affinity", 10, setup_affinity)
    run_trials("suspend", 5, setup_suspend)
    journal.close()

    aggregate = {}
    for action in ("set_nice", "set_affinity", "suspend"):
        rows = [t for t in trials if t["action"] == action]
        applied = [t for t in rows if t.get("apply_verified")]
        restored = [t for t in rows if t.get("restore_verified")]
        aggregate[action] = {
            "trials": len(rows),
            "apply_success_rate": round(len(applied) / len(rows), 4) if rows else None,
            "restore_success_rate_of_applied": (
                round(len(restored) / len(applied), 4) if applied else None),
            "error_trials": sum(1 for t in rows if "error" in t),
        }
    return {"trials": trials, "aggregate": aggregate,
            "environment_note": ("nice restoration to a lower value requires "
                                 "CAP_SYS_NICE/root; see can_raise_priority in "
                                 "the run environment record")}


def _matches_original(action, observed, change):
    if action == "set_nice":
        return observed.get("nice") == change.prev.get("nice")
    if action == "set_affinity":
        return sorted(observed.get("cpus") or []) == sorted(change.prev.get("cpus") or [])
    if action == "suspend":
        return observed.get("status") != psutil.STATUS_STOPPED
    return False


# --------------------------------------------------------------------- L4
def fi1_abrupt_termination(tmp_root):
    from arc.recovery import RecoveryJournal, restore_process_state

    dummy = spawn_dummy()
    result = {"id": "FI-1", "name": "abrupt ARC termination", "simulated": False}
    try:
        time.sleep(0.3)
        proc = psutil.Process(dummy.pid)
        original = sorted(proc.cpu_affinity())
        if len(original) < 2:
            result.update(status="skipped", observed=f"only {len(original)} cpu(s)")
            return result
        state_dir = tmp_root / "fi1-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        script = spawn_child(["apply-and-die", "--state-dir", str(state_dir),
                              "--pid", str(dummy.pid), "--cpus", str(original[0])])
        script.wait(timeout=15)
        journal = RecoveryJournal(state_dir / "recovery.sqlite3")
        pending_before = len(journal.pending())
        report = journal.recover_pending(restore_process_state)
        pending_after = len(journal.pending())
        journal.close()
        restored_affinity = sorted(psutil.Process(dummy.pid).cpu_affinity())
        result.update(
            status="observed",
            details={"script_exit_code": script.returncode,
                     "pending_before_recovery": pending_before,
                     "recovery_report": report,
                     "pending_after_recovery": pending_after,
                     "affinity_restored": restored_affinity == original},
            passed=bool(report.get("restored") == 1 and restored_affinity == original))
        return result
    finally:
        kill_quietly(dummy)


def fi2_partial_completion():
    marker = "labpartial42"
    dummies = [spawn_child(["dummy", "--marker", marker]) for _ in range(3)]
    result = {"id": "FI-2", "name": "partial operation completion (target dies mid-apply)",
              "simulated": False}
    try:
        time.sleep(0.4)
        sample = RealMonitor().sample()
        kill_quietly(dummies[1])  # dies after sampling, before apply
        ex = SystemExecutor()
        applied = ex.apply({"type": "set_nice",
                            "target": {"match": marker}, "nice": 10}, sample, owner="lab-fi2")
        changed = {c.pid for c in applied.changes}
        expected = {dummies[0].pid, dummies[2].pid}
        result.update(status="observed",
                      details={"apply_status": applied.status, "apply_code": applied.code,
                               "changed_pids": sorted(changed),
                               "expected_pids": sorted(expected),
                               "dead_target_excluded": dummies[1].pid not in changed},
                      passed=changed == expected)
        return result
    finally:
        for d in dummies:
            kill_quietly(d)


def fi3_permission_loss(tmp_root):
    from arc.engine import ArcEngine
    from arc.logger import ExecutionLog

    result = {"id": "FI-3", "name": "permission loss", "simulated": False,
              "parts": {}}
    dummy = spawn_dummy()
    try:
        time.sleep(0.3)
        proc = psutil.Process(dummy.pid)
        before = proc.nice()
        read = detect_adapter().set_nice(dummy.pid, -5)
        after = psutil.Process(dummy.pid).nice()
        if cap.can_raise_priority():
            passed_a = bool(read.ok and after == -5)
            if read.ok:
                detect_adapter().set_nice(dummy.pid, before)
        else:
            passed_a = bool(not read.ok and read.code == "permission_denied" and after == before)
        result["parts"]["real_permission_denied"] = {
            "ok": read.ok, "code": read.code, "before": before, "after": after,
            "passed": passed_a}
    finally:
        kill_quietly(dummy)

    # Simulated: permission vanishes between two actions of one activation.
    dummy = spawn_dummy()
    try:
        time.sleep(0.3)
        calls = {"n": 0}
        original_affinity = sorted(psutil.Process(dummy.pid).cpu_affinity())

        class PermissionLossExecutor(SystemExecutor):
            def apply(self, action, sample, owner=""):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise PermissionError("simulated permission loss mid-activation")
                return super().apply(action, sample, owner=owner)

        from arc.contracts import validate_contract_dict

        contract = validate_contract_dict({
            "name": "lab-fi3",
            "trigger": {"type": "process_appears", "match": "lab-fi3-dummy"},
            "actions": [
                {"type": "set_affinity", "target": {"pid": dummy.pid}, "cpus": [0]},
                {"type": "set_nice", "target": {"pid": dummy.pid}, "nice": 10}],
            "restore": {"mode": "on_trigger_clear"}})
        sample = SystemSample(
            ts=time.time(), cpu_percent=0, mem_percent=0, load1=None,
            battery=BatteryInfo(None, None),
            procs=[ProcessInfo(dummy.pid, "lab-fi3-dummy", "lab-fi3-dummy",
                               0.0, 0.0, 0, "running", psutil.Process(dummy.pid).create_time())])
        eng = ArcEngine([contract], monitor=object(),
                        executor=PermissionLossExecutor(), log=ExecutionLog(echo=False))
        eng.last_sample = sample
        eng._activate(eng.contracts[0], time.time())
        rt = eng.contracts[0]
        affinity_after = sorted(psutil.Process(dummy.pid).cpu_affinity())
        rolled_back = affinity_after == original_affinity and not rt.applied_changes
        result["parts"]["simulated_mid_activation"] = {
            "simulated": True,
            "rolled_back_first_action": rolled_back,
            "contract_state": rt.state.value,
            "last_error": rt.last_error,
            "passed": rolled_back}
        result["passed"] = bool(result["parts"]["real_permission_denied"]["passed"]
                                and rolled_back)
        result["status"] = "observed"
        return result
    finally:
        kill_quietly(dummy)


def fi4_external_modification():
    result = {"id": "FI-4", "name": "external resource modification before restore",
              "simulated": False}
    dummy = spawn_dummy()
    try:
        time.sleep(0.3)
        proc = psutil.Process(dummy.pid)
        if len(proc.cpu_affinity()) < 2:
            result.update(status="skipped", observed="need >= 2 cpus")
            return result
        ex = SystemExecutor()
        applied = ex.apply({"type": "set_affinity", "target": {"pid": dummy.pid}, "cpus": [0]},
                           RealMonitor().sample(), owner="lab-fi4")
        change = applied.changes[0]
        psutil.Process(dummy.pid).cpu_affinity([1])  # external actor
        restore_result = ex.restore(change)
        after = sorted(psutil.Process(dummy.pid).cpu_affinity())
        conflict_logged = any(j.get("op") == "restore_conflict" for j in ex.journal)
        result.update(status="observed",
                      details={"apply_status": applied.status,
                               "restore_returned": restore_result,
                               "affinity_after_restore_attempt": after,
                               "external_state_untouched": after == [1],
                               "conflict_logged": conflict_logged},
                      passed=bool(applied.status == "applied" and restore_result is False
                                  and after == [1] and conflict_logged))
        return result
    finally:
        kill_quietly(dummy)


def fi5_workload_crash(tmp_root):
    from arc.recovery import RecoveryJournal
    from arc.workload import WorkloadRunner

    result = {"id": "FI-5", "name": "workload crash (SIGABRT)", "simulated": False}
    state_dir = tmp_root / "fi5-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    journal = RecoveryJournal(state_dir / "recovery.sqlite3")
    runner = WorkloadRunner(
        [PY, "-m", "experiments.lab.children", "crash"],
        adapter=detect_adapter(), journal=journal,
        log_dir=str(tmp_root / "fi5-logs"), workload_nice=10, echo=False)
    receipt = runner.run()
    pending = len(journal.pending())
    journal.close()
    expected_signal = -signal.SIGABRT if os.name == "posix" else None
    result.update(status="observed",
                  details={"exit_code": receipt["exit_code"],
                           "expected_signal_exit": expected_signal,
                           "policy_status": receipt["policies"][0]["status"]
                           if receipt["policies"] else None,
                           "restorations": receipt["restorations"],
                           "journal_pending_after": pending},
                  passed=bool(receipt["exit_code"] == expected_signal
                              and receipt["policies"]
                              and receipt["policies"][0]["status"] == "applied"
                              and receipt["restorations"]
                              and receipt["restorations"][0]["status"] == "restored"
                              and pending == 0))
    return result


def fi6_simulated_restart(tmp_root):
    from arc.recovery import RecoveryJournal, restore_process_state

    result = {"id": "FI-6", "name": "system restart (simulated boot-id change)",
              "simulated": True}
    dummy = spawn_dummy()
    try:
        time.sleep(0.3)
        state_dir = tmp_root / "fi6-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        journal = RecoveryJournal(state_dir / "recovery.sqlite3")
        ex = SystemExecutor(recovery_journal=journal)
        applied = ex.apply({"type": "set_affinity", "target": {"pid": dummy.pid}, "cpus": [0]},
                           RealMonitor().sample(), owner="lab-fi6")
        op_id = applied.changes[0].recovery_id
        db = sqlite3.connect(str(state_dir / "recovery.sqlite3"))
        db.execute("UPDATE operations SET boot_id='simulated-other-boot' WHERE operation_id=?",
                   (op_id,))
        db.commit()
        db.close()
        report = journal.recover_pending(restore_process_state)
        pending_after_recovery = len(journal.pending())
        affinity_now = sorted(psutil.Process(dummy.pid).cpu_affinity())
        journal.mark_abandoned(op_id, "lab FI-6: simulated restart, operator abandon")
        pending_after_abandon = len(journal.pending())
        journal.close()
        result.update(status="observed",
                      details={"recovery_report": report,
                               "pending_after_recovery": pending_after_recovery,
                               "affinity_still_restricted": affinity_now == [0],
                               "pending_after_abandon": pending_after_abandon},
                      passed=bool(report.get("skipped", 0) >= 1
                                  and pending_after_recovery == 1
                                  and pending_after_abandon == 0))
        return result
    finally:
        kill_quietly(dummy)


def experiment_l4(tmp_root):
    outcomes = []
    for fn in (lambda: fi1_abrupt_termination(tmp_root), fi2_partial_completion,
               lambda: fi3_permission_loss(tmp_root), fi4_external_modification,
               lambda: fi5_workload_crash(tmp_root), lambda: fi6_simulated_restart(tmp_root)):
        try:
            outcomes.append(fn())
        except Exception as e:
            outcomes.append({"id": "?", "name": getattr(fn, "__name__", "unknown"),
                             "status": "error", "error": f"{type(e).__name__}: {e}",
                             "traceback": traceback.format_exc()})
    return {"injections": outcomes,
            "passed": sum(1 for o in outcomes if o.get("passed")),
            "total": len(outcomes)}


# ------------------------------------------------------------------ report
def pct(value, digits=1):
    return "n/a" if value is None else f"{value:.{digits}f}"


def write_report(results, path):
    env = results["environment"]
    l1 = results["experiments"]["L1"]
    l2 = results["experiments"]["L2"]
    l3 = results["experiments"]["L3"]
    l4 = results["experiments"]["L4"]
    agg = l1["aggregate"]
    ev = l1["hypothesis_evaluation"]
    ov = l2["hypothesis_evaluation"]["arc_overhead"]
    lines = []
    lines.append(f"# ARC Lab Report — run {results['run_id']}")
    lines.append("")
    lines.append("Raw machine-readable evidence: "
                 f"`results/runs/{results['run_id']}.json` (same directory). "
                 "Failed trials and errors are preserved in it, never discarded.")
    lines.append("")
    lines.append("## Environment (this run only)")
    lines.append("")
    lines.append(f"- Platform: {env['platform']} · Python {env['python']} · psutil {env['psutil']}")
    lines.append(f"- Logical CPUs: {env['cpu_count']} · adapter: {env['adapter']} · "
                 f"can_raise_priority: {env['can_raise_priority']}")
    lines.append(f"- Hardware profile: {json.dumps(env['hardware_profile'])[:300]}")
    lines.append(f"- Git HEAD: {env['git']['head']} · dirty files at run start: {env['git']['dirty_files']}")
    lines.append("")
    lines.append("## Targets vs this run's evidence (hypotheses, not general claims)")
    lines.append("")
    lines.append("| Hypothesis | Target | Observed (median) | Verdict on this evidence |")
    lines.append("|---|---|---|---|")
    lines.append(f"| Foreground P95 improvement | ≥{ev['foreground_p95']['target_pct']}% | "
                 f"{pct(ev['foreground_p95']['observed_pct'])}% | {ev['foreground_p95']['verdict']} |")
    lines.append(f"| Background completion regression | ≤{ev['background_regression']['target_max_pct']}% | "
                 f"{pct(ev['background_regression']['observed_pct'])}% | {ev['background_regression']['verdict']} |")
    lines.append(f"| ARC overhead | <{ov['target_max_pct_one_core']}% of one core | "
                 f"{pct(ov['observed_pct_one_core'])}% (1s interval) | {ov['verdict']} |")
    lines.append("")
    lines.append("## L1 — Foreground latency & background completion")
    lines.append("")
    lines.append(f"- Baseline P95 median: {pct(agg['baseline_p95_median_ms'],2)} ms · "
                 f"ARC P95 median: {pct(agg['arc_p95_median_ms'],2)} ms")
    lines.append(f"- Baseline background completion median: {pct(agg['baseline_background_median_sec'],2)} s · "
                 f"ARC: {pct(agg['arc_background_median_sec'],2)} s")
    lines.append(f"- ARC modification success rate (hog deprioritisation): "
                 f"{agg['arc_modification_success_rate']}")
    lines.append("")
    lines.append("| trial | config | P50 ms | P95 ms | P99 ms | bg completion s | probe exit |")
    lines.append("|---|---|---|---|---|---|---|")
    for t in l1["trials"]:
        lat = t["probe_latency"]
        lines.append(f"| {t['trial']} | {t['config']} | {lat.get('p50_ms')} | {lat.get('p95_ms')} | "
                     f"{lat.get('p99_ms')} | {t['background_completion_sec']} | {t['probe_exit_code']} |")
    if l1["errors"]:
        lines.append("")
        lines.append(f"Failed trials preserved ({len(l1['errors'])}): {json.dumps(l1['errors'])}")
    lines.append("")
    lines.append("## L2 — ARC overhead")
    lines.append("")
    lines.append("| interval s | trial | CPU % of one core | RSS MB | samples |")
    lines.append("|---|---|---|---|---|")
    for r in l2["trials"]:
        lines.append(f"| {r.get('interval')} | {r.get('trial')} | {round(r.get('cpu_pct_one_core',0),3)} | "
                     f"{round(r.get('rss_mb',0),1)} | {r.get('samples')} |")
    if l2["errors"]:
        lines.append(f"\nErrors preserved: {json.dumps(l2['errors'])}")
    lines.append("")
    lines.append("## L3 — Modification & restoration rates")
    lines.append("")
    lines.append(f"Note: {l3['environment_note']}.")
    lines.append("")
    lines.append("| action | trials | apply success | restore success (of applied) | error trials |")
    lines.append("|---|---|---|---|---|")
    for action, a in l3["aggregate"].items():
        lines.append(f"| {action} | {a['trials']} | {a['apply_success_rate']} | "
                     f"{a['restore_success_rate_of_applied']} | {a['error_trials']} |")
    lines.append("")
    lines.append("## L4 — Failure injection")
    lines.append("")
    lines.append("| id | scenario | simulated | behaved as designed |")
    lines.append("|---|---|---|---|")
    for o in l4["injections"]:
        lines.append(f"| {o.get('id')} | {o.get('name')} | {o.get('simulated')} | {o.get('passed')} |")
    lines.append("")
    lines.append("## Platform differences")
    lines.append("")
    lines.append(f"Measured on this run only: {env['platform']} (adapter `{env['adapter']}`). "
                 "Windows/macOS runs are pending — no cross-platform performance claim is made. "
                 "Re-run `python -m experiments.lab.run_lab` on each platform; "
                 "each run records its full environment in the JSON evidence.")
    lines.append("")
    lines.append("## Reproduce")
    lines.append("")
    lines.append("```bash")
    lines.append("python -m experiments.lab.run_lab            # full (5 paired trials)")
    lines.append("python -m experiments.lab.run_lab --quick    # reduced trials/iterations")
    lines.append("```")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="arc-lab", description=__doc__.splitlines()[0])
    parser.add_argument("--quick", action="store_true", help="reduced trials and work sizes")
    parser.add_argument("--trials", type=int, default=None)
    parser.add_argument("--out-dir", default=str(LAB_DIR / "results"))
    args = parser.parse_args(argv)

    params_l1 = {
        "trials": args.trials or (3 if args.quick else 5),
        "hog_count": 2,
        "hog_iterations": 20_000_000 if args.quick else 60_000_000,
        "bursts": 150 if args.quick else 300,
        "burst_iterations": 80_000,
        "arc_nice": 15,
        "settle_sec": 1.0,
        "trial_timeout_sec": 180,
    }
    params_l2 = {
        "overhead_intervals": [1.0] if args.quick else [0.5, 1.0, 2.0],
        "overhead_trials": 1,
        "overhead_duration_sec": 5 if args.quick else 8,
    }
    run_id = time.strftime("lab-%Y%m%d-%H%M%S")
    out_dir = Path(args.out_dir)
    runs_dir = out_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    results = {
        "run_id": run_id,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "environment": environment(),
        "targets": TARGETS,
        "experiments": {},
    }
    print(f"ARC lab run {run_id} on {results['environment']['platform']} "
          f"({results['environment']['cpu_count']} cpus)", flush=True)
    with tempfile.TemporaryDirectory(prefix="arc-lab-") as tmp:
        tmp_root = Path(tmp)
        for name, fn in (
            ("L1", lambda: experiment_l1(params_l1, tmp_root)),
            ("L2", lambda: experiment_l2(params_l2)),
            ("L3", lambda: experiment_l3(tmp_root)),
            ("L4", lambda: experiment_l4(tmp_root)),
        ):
            print(f"[{name}] running...", flush=True)
            try:
                results["experiments"][name] = fn()
            except Exception as e:
                results["experiments"][name] = {
                    "error": f"{type(e).__name__}: {e}",
                    "traceback": traceback.format_exc()}
                print(f"[{name}] FAILED (preserved in evidence): {e}", flush=True)

    json_path = runs_dir / f"{run_id}.json"
    md_path = runs_dir / f"{run_id}.md"
    json_path.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    write_report(results, md_path)
    (out_dir / "latest.json").write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    (out_dir / "REPORT.md").write_text(md_path.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"evidence: {json_path}")
    print(f"report:   {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
