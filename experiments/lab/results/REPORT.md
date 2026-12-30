# ARC Lab Report — run lab-20261230-123832

Raw machine-readable evidence: `results/runs/lab-20261230-123832.json` (same directory). Failed trials and errors are preserved in it, never discarded.

## Environment (this run only)

- Platform: Linux-6.1.158+-x86_64-with-glibc2.36 · Python 3.11.2 · psutil 7.2.2
- Logical CPUs: 2 · adapter: linux · can_raise_priority: False
- Hardware profile: {"os_name": "Linux", "os_release": "6.1.158+", "architecture": "x86_64", "cpu_model": "Intel(R) Xeon(R) Processor @ 2.60GHz", "logical_cpus": 2, "physical_cpus": 1, "ram_total_bytes": 4131278848, "swap_total_bytes": 0, "gpu": []}
- Git HEAD: f2ed13f3c3ed0293f9ea8b4c792c219bf5b3b4d7 · dirty files at run start: 28

## Targets vs this run's evidence (hypotheses, not general claims)

| Hypothesis | Target | Observed (median) | Verdict on this evidence |
|---|---|---|---|
| Foreground P95 improvement | ≥30.0% | 76.3% | supported |
| Background completion regression | ≤15.0% | -2.4% | supported |
| ARC overhead | <1.0% of one core | 1.1% (1s interval) | not_supported |

## L1 — Foreground latency & background completion

- Baseline P95 median: 9.89 ms · ARC P95 median: 2.34 ms
- Baseline background completion median: 1.98 s · ARC: 1.94 s
- ARC modification success rate (hog deprioritisation): 1.0

| trial | config | P50 ms | P95 ms | P99 ms | bg completion s | probe exit |
|---|---|---|---|---|---|---|
| 0 | baseline | 2.0837 | 10.3075 | 11.3751 | 2.144 | 0 |
| 0 | arc | 1.8757 | 2.5662 | 3.0892 | 2.199 | 0 |
| 1 | arc | 1.655 | 2.0503 | 2.4384 | 1.889 | 0 |
| 1 | baseline | 1.8823 | 9.8941 | 10.1093 | 2.086 | 0 |
| 2 | baseline | 1.8311 | 9.8789 | 11.5104 | 1.933 | 0 |
| 2 | arc | 1.7602 | 2.3418 | 2.9027 | 1.934 | 0 |
| 3 | arc | 1.697 | 1.9892 | 2.095 | 1.936 | 0 |
| 3 | baseline | 1.7208 | 9.7582 | 10.6617 | 1.983 | 0 |
| 4 | baseline | 1.8783 | 9.9494 | 10.8062 | 1.933 | 0 |
| 4 | arc | 1.7781 | 2.9089 | 3.2705 | 1.984 | 0 |

## L2 — ARC overhead

| interval s | trial | CPU % of one core | RSS MB | samples |
|---|---|---|---|---|
| 0.5 | 0 | 1.993 | 15.8 | 16 |
| 1.0 | 0 | 1.121 | 15.6 | 8 |
| 2.0 | 0 | 0.747 | 15.7 | 4 |

## L3 — Modification & restoration rates

Note: nice restoration to a lower value requires CAP_SYS_NICE/root; see can_raise_priority in the run environment record.

| action | trials | apply success | restore success (of applied) | error trials |
|---|---|---|---|---|
| set_nice | 10 | 1.0 | 0.0 | 0 |
| set_affinity | 10 | 1.0 | 1.0 | 0 |
| suspend | 5 | 1.0 | 1.0 | 0 |

## L4 — Failure injection

| id | scenario | simulated | behaved as designed |
|---|---|---|---|
| FI-1 | abrupt ARC termination | False | True |
| FI-2 | partial operation completion (target dies mid-apply) | False | True |
| FI-3 | permission loss | False | True |
| FI-4 | external resource modification before restore | False | True |
| FI-5 | workload crash (SIGABRT) | False | True |
| FI-6 | system restart (simulated boot-id change) | True | True |

## Platform differences

Measured on this run only: Linux-6.1.158+-x86_64-with-glibc2.36 (adapter `linux`). Windows/macOS runs are pending — no cross-platform performance claim is made. Re-run `python -m experiments.lab.run_lab` on each platform; each run records its full environment in the JSON evidence.

## Reproduce

```bash
python -m experiments.lab.run_lab            # full (5 paired trials)
python -m experiments.lab.run_lab --quick    # reduced trials/iterations
```
