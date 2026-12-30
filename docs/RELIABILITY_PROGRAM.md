# ARC Developer Workload Reliability Program

Evidence-backed plan and status for evolving ARC into a cross-platform
developer workload reliability platform. Product vision: *"I can start
something heavy and keep working, and I never have to wonder what ARC did
to my machine."*

This document records what was verified, what was implemented (in small,
independently testable stages), and what remains. Nothing here claims
platform support or performance that has not been measured.

## Baseline established (2026-12-30)

| Item | Evidence |
|---|---|
| Repository structure | `arc/` core (~2,650 LOC across 14 modules), `tests/`, `experiments/`, `demo/`, `contracts/examples/`, `docs/`; root docs `README.md`, `ROADMAP.md`, `GAP_ANALYSIS.md`, `DEMO_GUIDE.md` |
| Existing functionality | Contract engine (trigger → actions → restoration), system/synthetic monitors, capability detection, SQLite recovery journal, terminal + web dashboards, `status`/`validate`/`run`/`simulate`/`dashboard`/`web`/`demo`/`selftest`/`profile`/`assess-model` CLI commands |
| Architecture | Sampler thread → event queue → coordinator (serial apply/restore) → executor (psutil/signals/cgroups); platform differences behind `arc/platform_compat.py` capability checks |
| Tests at baseline | **71 passed** (Python 3.11, Linux container, unprivileged, 2026-12-30) |
| Platform support | Linux exercised natively. macOS/Windows paths are unit-tested with mocks/fakes only (see `tests/test_platform_gaps.py`); **native macOS/Windows verification is outstanding** and CI is Linux-only (`.github/workflows/tests.yml`). No macOS/Windows support is claimed beyond that. |
| Known reliability gaps found by re-probing | Malformed contracts accepted then crashing at enforcement time; executor exceptions orphaning OS mutations; no operator escape hatch from fail-closed recovery; dashboard XSS and wrong process names; unbounded in-memory log; WSL battery charging misclassified as unplugged |

## Provisional performance targets (hypotheses, not claims)

| Target | Status |
|---|---|
| Foreground P95 response latency ≥30% improvement under a defined heavy workload | Measured by the lab (Stage 7) on one Linux container host only: 73.8% / 76.3% median P95 improvement in the two full runs (`experiments/lab/results/runs/`). Not yet verified on other hardware or platforms. |
| Background workload completion ≤15% regression | Measured by the lab: median −0.4% / −2.4% (paired per-trial range −9.4%…+2.6%, i.e. noise around zero) in the two full runs. Same one-host caveat. |
| Every modification has a verified restoration outcome or explicit unresolved state | Journal + verify-after-mutate exists for nice/affinity/suspend; cgroup controller config is not one transaction (known gap, Stage 8). |
| One command explains what changed, why, and recovery outcome | `arc explain` (Stage 3) + `arc recovery status` (Stage 2). |
| Setup <5 minutes without mandatory YAML | `arc demo` / `arc selftest` need no contracts; default live flows still take `--contracts`. Supervised-command mode is Stage 6. |
| ARC overhead <1% of one CPU core | **Not met at the default 1s sampling interval** on the lab host (1.12–1.36% of one core across three lab runs; 0.75–0.87% at 2s, ~2% at 0.5s). Cost scales with sampling frequency (`RealMonitor` enumerates all processes per sample) — optimisation target, see lab increment below. |

## Implemented stages

Each stage was tests-first (new tests verified failing, then passing) and
kept independent of the others.

### Stage 1 — Contract validation hardening + activation fault containment
Files: `arc/contracts.py`, `arc/engine.py`; tests: `tests/test_contracts.py`
(`TestValidationHardening`, 14 tests), `tests/test_engine.py` (2 tests).

- All numeric fields (`threshold`, `for_sec`, `debounce_sec`,
  `cooldown_sec`, `restore.timeout_sec`) must be finite numbers — strings,
  bools and NaN are rejected with `ContractError` at load, not at runtime.
  Durations must be ≥ 0; `timeout_sec: 0` is now valid (was rejected by a
  falsy check).
- Action fields validated per type: `set_nice.nice` integer in [-20, 19],
  `set_affinity.cpus` non-empty list of non-negative integers,
  `target.pid` positive integer, `target.limit` positive integer,
  `cgroup_limit` group/quota sanity, `log.message` string.
- **Action target regexes are compiled at load** — a bad regex can no
  longer pass `arc validate` and explode on the coordinator thread.
- Non-dict contracts/actions/restore blocks, non-list `contracts`,
  duplicate contract names, and malformed YAML all raise `ContractError`.
- `battery_below` requires a below-sense op (`<`/`<=`, percent 0–100) and
  **never fires on unknown plug state** (`plugged=None`).
- An executor exception mid-activation no longer orphans earlier changes:
  the engine rolls back this activation's changes, retains any that cannot
  be rolled back for shutdown/trigger-clear retry, records `last_error`
  and a `WARN`, and the coordinator loop survives. A raising `restore()`
  is treated as a failed restore, not a crash.

### Stage 2 — Recovery operator CLI
Files: `arc/cli.py`, `arc/recovery.py` (unchanged API); tests:
`tests/test_recovery.py` (`TestRecoveryCli`, 8 tests).

- `arc recovery status [--state-dir D] [--json]` lists unresolved journal
  records (exit 1 while any exist — usable as a health check).
- `arc recovery retry [--state-dir D] [--json]` re-attempts recovery under
  the single-instance lock (exit 1 if anything remains).
- `arc recovery abandon <operation_id> --reason "..."` marks one record
  abandoned with the reason persisted in the journal. Mutating commands
  refuse to run while a live ARC instance owns the state directory.
- Startup-refusal messages now point at these commands. Routine
  operational errors (`RuntimeError`/`OSError`) exit 1 with a message in
  `main()` instead of a traceback.

### Stage 3 — `arc explain`
Files: `arc/cli.py`; tests: `tests/test_explain.py` (5 tests).

- `arc explain [--log FILE | --log-dir D] [--contract NAME] [--limit N]
  [--state-dir D] [--json]` prints a chronological, human-readable account
  from the JSONL audit log: what ARC changed (pid, old → new), why
  (trigger + contract), per-event restoration counts, and unresolved
  recovery-journal records. Missing logs exit 1. It reports only what the
  records show; it does not infer success beyond them.

### Stage 4 — Web dashboard hardening
Files: `arc/web.py`; tests: `tests/test_web.py` (`TestWebHardening`, 3 tests).

- All server-supplied strings (contract name/description, process names,
  event fields, change details) are HTML-escaped before insertion.
- Unknown paths return 404 (previously every path served the page);
  responses carry CSP/`nosniff`/`Referrer-Policy` headers. The dashboard
  still binds loopback by default.
- Fixed managed-process names showing the pid string instead of the
  process name when the process is present in the current sample.

### Stage 5 — Bounded log + WSL battery correctness
Files: `arc/logger.py`, `arc/monitors.py`, `arc/cli.py` close-outs; tests:
`tests/test_platform_gaps.py` (`TestStage5Hardening`, 4 tests).

- `ExecutionLog` keeps a bounded in-memory tail (`max_entries`, default
  10000); the JSONL/text files remain the complete audit record.
  `summary()` snapshots under lock; `record()` reads the clock once.
- CLI live commands close the log on exit.
- WSL battery: charging/fully-charged Win32 statuses (2, 3, 6–9) read as
  plugged; discharging-class statuses (1, 4, 5) as unplugged; undefined
  statuses (10, 11) as unknown (`None`) — never a guessed state. Failed
  PowerShell invocations are skipped instead of parsed as battery data.

Test count after Stages 1–5: **108 passed** (71 baseline + 37 new),
Python 3.11, Linux container, unprivileged. Re-run before relying on this.

### Cross-platform architecture increment
Files: `arc/capability.py`, `arc/errors.py`, `arc/adapters.py`,
`arc/transactions.py`, `arc/verification.py` (new); `arc/actions.py`,
`arc/engine.py`, `arc/recovery.py`, `arc/platform_compat.py`, `arc/cli.py`,
`arc/web.py` (modified); tests: `tests/test_architecture.py` (23 tests).
Full design, contracts and migration plan: `docs/ARCHITECTURE.md`.

- Structured capability registry (available/limited/unsupported +
  `requires_privilege`) built on the existing probes; explicit
  windows/macos/linux families are testable on any host. Surfaced in
  `arc status` and `/api/state`.
- Platform adapters (`PosixPlatformAdapter`, `WindowsPlatformAdapter`,
  `MacOSPlatformAdapter`) behind a `PlatformAdapter` protocol; every OS
  process primitive returns a structured `AdapterResult`. Unsupported
  operations (Windows suspend, macOS affinity) return `unsupported`
  before touching a pid; permission failures are `permission_denied`,
  distinct from unsupported. `SystemExecutor` now delegates OS calls to
  the detected/injected adapter.
- Error model (`arc/errors.py`): eight codes carried on `ActionResult.code`
  alongside the existing status strings.
- Transaction Manager facade over the recovery journal with **ownership**
  (`owner` column, engine-stamped from the contract name, owner-filtered
  pending lists, full receipts via `get()`); prepared records whose
  mutation verifiably did not happen are abandoned with a reason.
- Verification engine: restoration (live and startup recovery) refuses to
  overwrite a *third* state created by an external actor — the record
  stays pending for an operator instead. `restore_process_state` now
  verifies after restoring.
- Cgroup membership remains an executor-side Linux path behind the
  capability gate (migration step 5 in `docs/ARCHITECTURE.md`); native
  macOS/Windows execution remains unverified (simulated-family contracts
  only).

Test count after this increment: **130 passed, 1 skipped** (131 collected),
Python 3.11, Linux container, unprivileged.

### Developer CLI increment — `arc run -- <command>`
Files: `arc/workload.py` (new), `arc/cli.py` (run mode split, `history`,
`recover`, `doctor`); tests: `tests/test_workload.py` (19 tests).

- `arc run -- <command>` supervises a workload with no YAML: spawn in its
  own process group/session → identity (pid + create_time) → original
  state capture → default *workload-priority* policy (`--workload-nice`,
  journaled with owner `arc-run`, only when supported/authorized) →
  monitor → restore in reverse with read-back verification → JSON receipt
  in the log directory. `--protect-foreground` optionally deprioritises
  other heavy processes (off by default: it modifies processes ARC did
  not start). `--duration` terminates after N seconds.
- Interruption (SIGINT/SIGTERM/SIGBREAK) forwards termination to the
  workload group (grace → kill), then restores. SIGKILL of ARC leaves
  journaled transactions pending for `arc recover` — tested.
- User-facing labels are exactly: Applied / Skipped / Unsupported /
  Failed / Restored / Restoration unverified / Recovery required.
  Restoration is claimed only on verified read-back (or provable target
  exit); third-state conflicts stay pending untouched. ARC lines go to
  stderr; the workload keeps stdout. Exit codes: workload's own, else
  124 timeout, 128+signal interruption, 3 unresolved restoration.
- Reconciled commands: `run --contracts` keeps the engine mode (both
  modes together are an error), `status`/`explain` unchanged,
  `recovery …` unchanged and aliased by `arc recover` (bare = retry),
  plus new `arc history` (sessions + receipts) and `arc doctor`
  (capability/journal/lock health, exit 1 only on errors).

Test count after this increment: **149 passed, 1 skipped** (150 collected),
Python 3.11, Linux container, unprivileged.

### Reliability & performance laboratory increment
Files: `experiments/lab/run_lab.py`, `experiments/lab/children.py`,
methodology + evidence in `experiments/lab/README.md` and
`experiments/lab/results/` (append-only; three preserved runs).

- Paired ABBA-ordered trials on the run host: baseline vs ARC
  (`SystemExecutor` deprioritising two CPU hogs to nice 15 — the
  unprivileged lever; `can_raise_priority` recorded per run).
  Foreground probe: 300 CPU bursts/trial, raw latencies preserved.
- **Foreground P95:** baseline median 9.89–10.02 ms → ARC 2.34–3.15 ms
  (68.6% / 73.8% / 76.3% improvement across quick + two full runs;
  per-trial ranges do not overlap between configs). P50 unchanged
  (~1.8 ms): ARC removes the queueing tail under 3-runnable-on-2-cores
  contention, not the typical burst. Residual tail consistent with
  hypervisor steal on this shared host.
- **Background completion:** median −0.4% / −2.4% regression (paired
  range −9.4%…+2.6% — noise around zero at ±5–10% per trial).
- **ARC overhead:** 1.12–1.36% of one core at 1s interval → the <1%
  target is **not supported** at default settings; 0.75–0.87% at 2s.
  Sampling cost dominates → first optimisation target.
- **Modification/restoration (L3):** apply 100% for nice/affinity/
  suspend; restore affinity/suspend 100%; nice *restore* 0/10
  unprivileged (lowering nice back needs CAP_SYS_NICE — expected,
  recorded, surfaced as unverified rather than hidden).
- **Failure injection (L4), 6/6 behaved as designed in all runs:**
  abrupt termination + journal recovery, partial completion (target
  dies mid-apply), permission loss (real denied raise + simulated
  mid-activation rollback), external-modification restore refusal,
  workload SIGABRT crash under supervision, simulated restart
  (boot-id rewrite → skip → operator abandon).
- Scope limits: one Linux container host (2 vCPU shared Xeon,
  Python 3.11, unprivileged). No cross-platform or privileged-mode
  claim is made; Windows/macOS/privileged runs are pending reruns of
  the same lab (Stage 9).

## Remaining stages (not implemented — do not claim)

### Stage 6 — Supervised workload mode: `arc run -- <command>`
Core implemented in the developer CLI increment above (process-group
ownership, signal forwarding, exit-code propagation, restoration on
exit/interrupt, conservative reversible default policy, receipts).
Remaining refinements: Windows process-group termination verified only
by code path (no Windows host available here), shell-style command
convenience, and evaluating whether foreground-protection heuristics
(CPU% threshold) are the right default shape.

### Stage 7 — Performance evaluation harness
Implemented as the reliability & performance laboratory
(`experiments/lab/`, increment recorded above): fixed burst-latency probe,
fixed-work hogs, paired ABBA baseline-vs-ARC trials, overhead and
restoration-rate experiments, six failure injections, append-only raw
evidence under `experiments/lab/results/runs/`.
Remaining: rerun on privileged hardware (foreground-raising lever),
dedicated (non-shared) hardware to remove steal noise, IO/memory-pressure
workloads, and Windows/macOS hosts (Stage 9). No target above is "met"
beyond the recorded one-host evidence until those reruns exist.

### Stage 8 — Known correctness gaps intentionally left open
- **Contract arbitration:** two active contracts can target the same
  process/resource (e.g. `cpu-hot-guard` and `memory-guard` both take the
  heaviest process in `contracts/examples/full_suite.yaml`); each
  snapshots independently and one restore can clobber the other's intent.
  Needs per-(pid, resource) ownership leases with priority.
- **`restore.mode: "never"`** is accepted by validation but has no
  distinct engine semantics (changes still restore at shutdown). Decide:
  implement, or remove from `VALID_RESTORE_MODES`.
- **Unprivileged nice irreversibility:** without `CAP_SYS_NICE`, raising
  priority back can fail after deprioritising; the apply path can report
  "applied" for a clamped no-op. Preflight against
  `platform_compat.can_raise_priority()` and mark such changes explicitly.
- **`cgroup_limit`** writes controller config before validating targets
  and its controller-config rollback is not transactional with membership.
- **`resume` has no inverse** journal record by design; lifecycle ordering
  handles it only within a live engine.

### Stage 9 — Platform verification matrix
CI is Linux-only (`ubuntu-latest`, Python 3.10–3.12). Add macOS/Windows
jobs, native interactive verification of each capability row claimed in
`GAP_ANALYSIS.md`, and a privileged delegated-cgroup integration test on
Linux. Until then, macOS/Windows support is "code-reviewed + mock-tested",
nothing more.

### Stage 10 — Packaging and setup time
No `pyproject.toml`: installation is `pip install -r requirements.txt` in a
venv, tests manipulate `sys.path`, and there is no `arc` console script.
Measure the "<5 minutes" setup target against the documented flow, then
package (lean runtime deps; experiments-only deps such as matplotlib as an
extra).

## Definition-of-done checklist applied per stage

Acceptance criteria per stage above; new tests red→green; failure cases
tested (malformed contracts, mid-activation exception, failed rollback,
lock held, unknown abandon id, missing logs, unknown battery states);
platform-specific behavior verified only where exercised (Linux here;
WSL battery logic unit-tested, not run under WSL); documentation updated
(this file + README); unsupported capabilities listed in Stage 8–9; no
unrelated changes (dashboard rendering, engine threading model, and
executor semantics beyond fault containment were left untouched).
