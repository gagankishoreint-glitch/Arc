# ARC Reliability & Performance Laboratory

Evidence-driven measurements for ARC's central hypothesis:

> ARC lets a developer keep working interactively while demanding
> background workloads run.

This laboratory compares two repeatable conditions on the machine it
runs on, records **all** raw measurements (including failures), and
evaluates pre-registered target hypotheses against the evidence.
Nothing here is a general performance claim: every number is bound to
its recorded environment.

## Conditions

| | A — baseline | B — ARC |
|---|---|---|
| ARC process | none | `SystemExecutor` applies policy |
| Lever used | — | deprioritise background hogs (`set_nice` to 15) |

Unprivileged hosts cannot raise foreground priority
(`can_raise_priority()` is recorded per run), so on this container the
ARC lever is deprioritising the background. The privileged lever
(raise foreground / raise shares) is a different code path and is
**not** measured by these runs; re-running as root/another platform
will select it via the recorded capabilities.

## Workloads (`children.py`)

- `hog` — fixed CPU work: pure-Python spin of N iterations. Two hogs
  on a 2-CPU host oversubscribe both cores before the probe starts.
- `probe` — foreground: 300 short CPU bursts (80k iterations each);
  each burst's wall time is one latency sample (300 per trial,
  preserved raw).
- `dummy` — idle sleep process for L3/L4 target processes.
- `crash` — waits 0.3s, then SIGABRT (FI-5).
- `overhead` — runs the real ARC engine in-process against a benign
  contract; reports CPU % of one core and RSS (L2).
- `apply-and-die` — journals an affinity change, applies it, then
  `os._exit(3)` with no cleanup (FI-1).

Calibration on the run host (for sizing): 200k-iteration spin ≈ 12.5ms,
1M ≈ 71ms in-process; hogs run at ~36ms/1M under no contention.

## Experiments

### L1 — Foreground latency vs background completion

5 paired trials, ABBA-ordered (config order alternates per trial to
cancel drift), 1s settle between trials. Per trial: foreground
P50/P95/P99 (from 300 raw burst latencies), background completion
time (last hog exit), system CPU mean/max, system memory % at end,
per-process RSS (max/last, sampled at 50ms while alive — same cadence
in both configs so observer cost cancels), exit codes, and ARC
modification outcomes. Aggregates are medians across trials;
per-trial paired differences are in the JSON.

### L2 — ARC overhead

Engine subprocess at sampling intervals 0.5s / 1.0s / 2.0s for 8s
each. Reports CPU-time % of one core and total process RSS
(interpreter + psutil included, so RSS is an upper bound on ARC's
incremental footprint).

### L3 — Modification & restoration rates

10× `set_nice` (10), 10× `set_affinity` ([0]), 5× `suspend`, each
applied then restored via `SystemExecutor` with a real recovery
journal; success = verified read-back of the original state.

### L4 — Failure injection

| ID | Scenario | Real or simulated |
|---|---|---|
| FI-1 | Abrupt ARC termination mid-operation (`os._exit` after journal+apply), then journal recovery | real |
| FI-2 | Partial completion: a target pid dies between sampling and apply | real |
| FI-3 | Permission loss: real denied `nice(-5)` unprivileged + simulated `PermissionError` on the 2nd action of one activation (engine must roll back the 1st) | both |
| FI-4 | External actor changes affinity after ARC applies; restore must refuse and log `restore_conflict` | real |
| FI-5 | Supervised workload crashes (SIGABRT) under journaled policy; restoration + clean journal required | real |
| FI-6 | Simulated restart: journal boot-id rewritten to another boot; recovery must skip, operator abandon must clear | simulated (a real reboot is out of scope for the lab host) |

## Hypotheses under test

Pre-registered targets (product hypotheses, **not** results):

1. Foreground P95 improvement ≥ 30% (B vs A).
2. Background completion regression ≤ 15%.
3. ARC overhead < 1% of one CPU core.

A verdict of `supported` means *this run's evidence* meets the
target under the recorded conditions; `inconclusive` means too few
successful trials; `not_supported` means the evidence contradicts
the target. Re-runs are never used to shop for a passing verdict:
every run is preserved in `results/runs/`.

## Results so far (Linux container, 2 vCPU Xeon, unprivileged)

Full record per run in `results/runs/<run-id>.json|md`;
`results/REPORT.md` / `results/latest.json` mirror the newest run.

| Run | Mode | FG P95 improvement | BG regression | Overhead @1s | L3 | L4 |
|---|---|---|---|---|---|---|
| lab-20261230-123641 | quick (3 trials) | 68.6% (10.02→3.15ms) | +0.7% | 1.18% | nice restore 0/10 (unpriv.), affinity/suspend 100% | 6/6 |
| lab-20261230-123712 | full (5 trials) | 73.8% (9.89→2.59ms) | −0.4% | 1.36% | same | 6/6 |
| lab-20261230-123832 | full (5 trials) + RSS sampling | 76.3% (9.89→2.34ms) | −2.4% | 1.12% | same | 6/6 |

Reading the evidence honestly:

- **Foreground tail:** baseline P95 is tightly clustered
  (9.76–10.31ms across full-run trials) vs ARC 1.99–3.67ms — no
  overlap between configs in either full run. Mechanism: with
  3 runnable CPU-bound processes on 2 cores, roughly a third of
  baseline bursts queue behind a hog; deprioritising hogs to nice 15
  removes most of that queueing. P50 is unchanged (~1.8ms both
  configs): ARC fixes the *tail*, not the typical burst. Residual
  ARC-config tail (P95 ≈ 2–3.7ms vs P50 ≈ 1.8ms) is consistent with
  hypervisor steal on this shared host.
- **Background cost:** paired per-trial completion differences range
  −9.4%…+2.6% around a ~0 median — no consistent regression detected
  at this scale; per-trial noise is ~±5–10%.
- **Overhead target NOT met at the default 1s interval**
  (1.12–1.36% of one core across runs; 0.75–0.87% at 2s; ~2% at
  0.5s). Cost scales with sampling frequency because `RealMonitor`
  enumerates all processes per sample. This is the lab's clearest
  negative result and a concrete optimisation target.
- **Restoration:** `set_nice` restore to a *lower* nice value fails
  10/10 unprivileged (requires CAP_SYS_NICE) — expected platform
  behaviour, recorded not hidden. Affinity/suspend restore 100%.
- **Failure injection:** 6/6 behaved as designed in every run.

## Limitations

- One host class only: Linux container, 2 vCPUs on a shared Xeon,
  Python 3.11, unprivileged. Absolute latencies will not transfer;
  the *paired comparison* is the evidence.
- Only the unprivileged lever (deprioritise background) is measured.
  Privileged foreground-raising and cgroup limits need a privileged
  host.
- CPU-burst contention only; no IO, memory-bandwidth, or GPU
  pressure in L1.
- Windows/macOS: **not measured**. Rerun the lab on each platform;
  each run self-records its environment. No cross-platform claim is
  made until then.
- FI-6 simulates a restart via boot-id rewrite; a real reboot test
  belongs in CI on a disposable VM.

## Reproduce

```bash
python -m experiments.lab.run_lab            # full: 5 paired trials, ~1-2 min
python -m experiments.lab.run_lab --quick    # 3 paired trials, reduced work
python -m experiments.lab.run_lab --trials 7 # custom paired-trial count
```

Each run writes a new timestamped pair to `results/runs/` and updates
`results/REPORT.md` + `results/latest.json`. Runs are append-only:
failed trials appear under `errors`, failed experiments with
tracebacks, never discarded.

## Layout

- `children.py` — workload/target child programs.
- `run_lab.py` — runner, experiments L1–L4, report writer.
- `results/runs/` — append-only raw evidence + reports.
- `results/REPORT.md`, `results/latest.json` — newest run convenience copies.
