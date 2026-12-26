# ARC Product Roadmap

## Product direction

ARC is evolving from a prototype resource-contract engine into a cross-platform resource intelligence and management platform. Its purpose is to help people understand hardware constraints, identify resource contention, and manage workloads safely—including local AI workloads—without claiming that software can remove an application's intrinsic compute or memory requirements.

The product is built around four capabilities:

1. **Resource intelligence:** explain CPU, memory, GPU/VRAM, storage, power and pressure signals where the platform exposes them.
2. **Resource optimisation:** identify waste and contention, then recommend or apply bounded, reversible policies with user consent.
3. **AI workload enablement:** estimate workload feasibility and recommend model/runtime configurations based on available hardware.
4. **Safe management:** provide policy arbitration, durable recovery, auditability and clear platform capability reporting.

## Architecture direction

Use one shared policy and resource-management core with operating-system-specific adapters. The core owns policy evaluation, conflict resolution, safety checks and recovery. Adapters expose only capabilities supported by the current OS. Unsupported operations must be reported as unsupported, never represented as successful.

Linux is the first implementation target. Windows and macOS follow once the core interfaces and safety semantics are stable. The existing Python implementation remains the reference implementation until profiling demonstrates that a performance-sensitive component should move to a lower-level implementation such as Rust.

## Delivery stages

### Stage 1 — Reliable baseline
- Establish automated CI across supported Python versions.
- Make optional hardware telemetry fail gracefully when sensors are absent.
- Bind the local dashboard to loopback by default.
- Preserve explicit host overrides and document their security implications.
- Keep the test suite reproducible.

### Stage 2 — Correctness and safety
- Preserve partial action results when an operation fails.
- Retain failed restoration records for retry.
- Verify process identity before applying and restoring actions.
- Correct cgroup membership snapshots and restoration.
- Define safe suspend/resume semantics and contract shutdown behavior.
- Escape untrusted dashboard values and add access-control considerations before remote exposure.

### Stage 3 — Durable recovery
- Design a write-ahead recovery journal.
- Persist original state before applying OS changes.
- Make recovery idempotent and safe across PID reuse and reboot boundaries.
- Test interruption at every transaction boundary, including journal corruption and concurrent instances.

### Stage 4 — Resource intelligence
- Add bounded telemetry storage and adaptive sampling.
- Profile CPU, memory, swap, GPU/VRAM and pressure signals where available.
- Explain bottlenecks and distinguish measured facts from estimates.
- Benchmark ARC's own CPU and memory overhead.

### Stage 5 — AI workload enablement
- Build a hardware and model feasibility estimator.
- Account for weights, quantisation, context length, KV cache, runtime overhead and concurrency.
- Integrate with local inference runtimes through documented APIs.
- Start with recommendations; only automate runtime controls that are supported and reversible.

### Stage 6 — Cross-platform product
- Implement and test Windows and macOS adapters.
- Add a desktop interface, permission model and capability registry.
- Publish extension interfaces and reproducible evaluations.

## Evaluation principles

ARC must be evaluated against an unmodified baseline and a static-policy baseline. Track its own CPU/RAM overhead, trigger-to-action latency, recovery correctness, unintended modifications, workload performance, fairness and policy stability. Any optimisation claim must be supported by reproducible measurements on named hardware and workloads.

## Current scope

The first implementation increment is intentionally narrow: CI, graceful handling of absent battery sensors, and loopback-only dashboard defaults. It does not yet implement durable recovery, AI workload scheduling or cross-platform resource enforcement. Those require separate designs and fault-injection tests.

## Implementation increment: resource-engine correctness

This increment hardens the existing Python prototype before introducing durable
recovery or new workload features:

- Preserve `AppliedChange` records returned by partially failed actions.
- Retain failed restoration records and retry them on subsequent trigger-clear
  evaluations rather than silently dropping them.
- Validate process creation time immediately before applying process actions.
- Avoid resuming a process during restoration when it was already stopped
  before ARC suspended it.
- Snapshot each target process's actual unified cgroup path and restore it to
  that path instead of moving every process to the cgroup mount root.
- Reject cgroup group names that could escape the cgroup mount directory.

These changes do not provide crash-safe recovery. The in-memory engine still
loses its recovery records if ARC is terminated unexpectedly. A durable,
write-ahead journal remains a separate milestone and must be designed and
fault-injection tested before being described as supported.

## Resource intelligence preview (read-only)

The next development increment introduces hardware profiling, bounded telemetry,
an adaptive sampling controller and a first-order local-model memory estimator.
These are observation and planning primitives only: no automatic optimisation
or resource changes are enabled. The estimator explicitly reports assumptions;
KV-cache use must be supplied for architecture-specific accuracy. GPU discovery
currently has an optional NVIDIA `nvidia-smi` adapter, not universal GPU support.

Before enabling automatic resource management, ARC still needs a durable
recovery journal with a pre-apply intent/snapshot protocol, startup recovery,
single-instance coordination and fault-injection evidence. The current in-memory
restoration tracking is not crash-safe. This preview must not be represented as
completion of that milestone.

## Durable recovery journal — implementation foundation

`arc.recovery.RecoveryJournal` provides a SQLite WAL-backed operation ledger
with FULL synchronous commits, restrictive file permissions, durable
preparation snapshots, explicit applied/restored/abandoned transitions, and
startup enumeration of unfinished records. This is the persistence primitive
for the recovery design, not yet an end-to-end crash-recovery guarantee.

Before claiming crash safety, each real executor must call `prepare()` with a
complete rollback snapshot before its OS mutation, call `mark_applied()` only
after verifying the mutation, and mark restoration only after verifying the
rollback. Startup recovery must additionally validate boot identity and process
creation time, reconcile uncertain `prepared` records, and be tested with
fault injection at every boundary. Until that integration is complete, the
journal must not be used to imply that ARC automatically restores changes
following an unexpected termination.

## Recovery orchestration increment (partial)

The recovery foundation now includes:

- Boot-identity metadata on journal records, with a schema migration for existing databases.
- A conservative `recover_pending()` coordinator that checks boot identity and process creation time before invoking a restoration callback.
- A process-state restoration helper for supported nice, affinity, suspend and cgroup snapshots. Unsupported or ambiguous actions remain pending.
- A cross-platform advisory process lock to prevent two ARC instances from coordinating the same journal simultaneously.
- Tests for successful recovery, failed recovery retention and lock exclusion.

This is still not end-to-end crash-safe enforcement. The real `SystemExecutor` mutation paths are not yet wired to `prepare()` before every OS mutation and `mark_applied()` after verification; the CLI does not yet acquire the lock and invoke startup recovery. cgroup restoration requires a privileged integration test on a delegated cgroup v2 hierarchy. Do not enable automatic resource enforcement on the basis of these primitives alone.

## Executor journal integration — narrow transactional slice

The `SystemExecutor` now accepts an optional `RecoveryJournal`. The `set_nice`
path persists its original and requested values before mutation, verifies the
resulting nice value, then marks the operation applied. Restoration verifies
the restored value before marking the journal record restored. If journal
preparation fails, the process mutation is not attempted. If the applied-state
commit fails after the OS mutation, the prepared record remains recoverable.

This is intentionally a narrow integration slice. Affinity, suspend/resume and
cgroup mutations are not yet journal-wired; CLI startup recovery and process
lock lifecycle are also not enabled. Do not enable automatic enforcement based
on this partial integration. Recovery remains opt-in through dependency
injection for now. The tests validate the nice transaction path and the
fail-closed behavior when journal preparation is unavailable.

## Recovery integration update (2026-12-26)

- Durable journal integration is now enabled for `set_nice`, `set_affinity`, and
  `suspend`: each captures the previous process state before the OS mutation and
  records the applied transition afterward.
- Restoration verifies the resulting state before marking the journal record
  restored. A failed or interrupted transition remains pending for recovery.
- `resume` remains intentionally non-reversible: ARC does not claim it can
  reconstruct a process's prior stopped/running state after an independent
  resume operation.
- The full Linux test suite currently reports 63 passing tests and exits with
  status 0 in the validation environment.

Still incomplete: cgroup controller configuration and membership are not yet
fully transactional as one unit; startup recovery and process-lock acquisition
are not wired into the CLI lifecycle; crash/fault injection across real OS
mutations and privileged delegated-cgroup tests remain required. Therefore ARC
must not yet be described as fully crash-safe.

## Operational recovery integration (current increment)

- Live `run`, `web`, and `dashboard` commands now acquire a per-user process
  lock before creating the resource executor.
- Startup recovery runs before contracts are executed. If any journal entry
  remains unresolved, ARC fails closed and refuses to start new policies.
- The recovery journal is passed into the live `SystemExecutor`, so supported
  actions use the same persistent journal used during startup recovery.
- The CLI supports an explicit `--state-dir`; otherwise it uses the platform's
  per-user application-state location.
- Added an abrupt-exit integration test: a separate executor process persists
  and applies a CPU-affinity change, exits without closing SQLite, and a fresh
  ARC startup restores the original affinity.
- Fixed a dashboard server startup/shutdown race by waiting until the server
  loop has entered its service cycle before returning from `serve()`.

Limitations remain: recovery is Linux-boot-ID dependent; unknown or unresolved
records block live policy startup; cgroup controller configuration rollback is
not complete; privileged cgroup integration and full OS-level power-loss tests
remain outstanding. The test suite currently has a combined-run hang in the
last dashboard lifecycle test in this environment; recovery tests and dashboard
tests pass when run separately. Do not interpret this increment as a release.

## macOS development-host compatibility increment

The current development environment may be macOS even though the first live
resource-enforcement target remains Linux. This increment improves the
platform-neutral foundations without claiming native macOS execution testing:

- Recovery boot identity now uses `psutil.boot_time()` on platforms without
  Linux's `/proc/sys/kernel/random/boot_id`, including macOS. Process creation
  time is still independently checked before recovery.
- Hardware profiling reads macOS CPU/model identifiers through bounded,
  shell-free `sysctl` subprocess calls. It avoids expensive `system_profiler`
  scans in the monitoring path.
- Added simulated macOS tests for boot identity and CPU model discovery.

Native macOS validation is still required on an actual Mac. CPU affinity and
cgroups remain unsupported there; resource actions must continue to be gated
by the platform capability registry. The current Mac work is compatibility
and read-only profiling, not a claim of full macOS resource enforcement.
