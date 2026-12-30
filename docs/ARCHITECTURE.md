# ARC Cross-Platform Architecture

Target layering:

```text
ARC CLI / Public API
        |
    ARC Core            (engine, contracts, events — no OS APIs)
        |
 Workload Manager       (workload sources feeding samples)
        |
   Policy Engine        (trigger evaluation, lifecycle state machine)
        |
Capability Registry     (structured platform capabilities)
        |
 Platform Adapters      (Windows / Linux / macOS — OS calls live here)
        |
 Transaction Manager    (ownership, lifecycle, receipts)
        |
 Recovery Journal       (durable SQLite store)
        |
 Verification Engine    (read-back checks, restore safety)
        |
 Evidence and Receipts  (JSONL log, journal records, arc explain)
```

This document is the assessment + interface contract for that architecture,
and the migration record from the pre-existing code. It describes what is
implemented now; remaining migration steps are listed explicitly at the end.

## 1. Architecture assessment (before this increment)

| Target layer | Existing code | Gap found |
|---|---|---|
| CLI / Public API | `arc/cli.py`, `ArcEngine`, module APIs | Sound; no change needed beyond surfacing capabilities/transactions |
| ARC Core | `arc/engine.py`, `arc/contracts.py`, `arc/events.py` | Engine already depended only on executor/monitor interfaces — good. But it passed no *ownership* to executors, and an executor exception could orphan mutations (fixed in the reliability increment) |
| Workload Manager | `arc/monitors.py` (`RealMonitor`, `SyntheticMonitor`) + engine sampler thread | No distinct layer, and no supervised-workload mode (`arc run -- cmd`) yet. The monitor interface (`sample() -> SystemSample`) already acts as the workload-source contract; building an empty manager class now would be speculative |
| Policy Engine | `trigger_holds`, `_update_state` lifecycle | Sound. No arbitration between overlapping contracts (known open gap) |
| Capability Registry | `arc/platform_compat.py` probe functions called ad-hoc from `arc/actions.py` | No structured model; "unsupported" and "permission denied" were indistinguishable in results (string status + message only) |
| Platform Adapters | *(did not exist)* — `SystemExecutor` called `psutil`/`os.kill`/cgroup files directly, interleaved with clamping policy, journaling and verification | Core-adjacent code depended directly on OS APIs; untestable per-platform without the OS |
| Transaction Manager | *(did not exist)* — executor called `RecoveryJournal.prepare/mark_*` directly | No ownership field on records; no grouping; prepare-failure cleanup undefined |
| Recovery Journal | `arc/recovery.py` (SQLite WAL, FULL sync, boot id, guarded transitions) | Solid foundation. Missing owner column; startup recovery blindly overwrote current state; no receipt lookup by id |
| Verification Engine | Inline read-backs in `_set_nice`/`_set_affinity` only | Restoration did not verify current state before overwriting; `restore_process_state` did not verify after restoring |
| Evidence and Receipts | `arc/logger.py` JSONL + `arc explain` + journal | Good start; receipts were pending-list only |

**Smallest-change conclusion:** keep the engine/contracts/journal intact.
Add four focused pieces — a capability registry (`arc/capability.py`), an
error model (`arc/errors.py`), platform adapters (`arc/adapters.py`), and a
transaction/verification layer (`arc/transactions.py`, `arc/verification.py`)
— and rewire `SystemExecutor` to use them. No thread model, lifecycle, or
journal format changes beyond an additive `owner` column.

## 2. Adapter interface definitions (`arc/adapters.py`)

```python
@runtime_checkable
class PlatformAdapter(Protocol):
    def capabilities(self) -> CapabilityRegistry: ...
    def read_process_state(self, pid: int) -> AdapterResult: ...
    def set_nice(self, pid: int, value: int) -> AdapterResult: ...
    def set_affinity(self, pid: int, cpus: list) -> AdapterResult: ...
    def suspend(self, pid: int) -> AdapterResult: ...
    def resume(self, pid: int) -> AdapterResult: ...
```

Contract rules for implementers:

1. **Outcome, not exception.** Every method returns `AdapterResult`
   (`ok`, structured `code`, `message`, `observed` state). Capability
   absence, permission failures and missing processes are *values*, never
   raised. (Unexpected programming errors may still raise — the engine
   contains them.)
2. **Unsupported is explicit.** An operation the platform cannot perform
   returns `code="unsupported"` before touching any pid — no partial work,
   no fake success.
3. **Mutations verify by read-back.** `set_*` succeeds only if a subsequent
   read observes the requested state; disagreement is
   `code="verification_failed"` with the observed state attached.
4. **Reads are best-effort per field.** `read_process_state` returns the
   fields it could read (`create_time` always attempted; `nice`, `status`,
   `cpus` when permitted/available). Callers check the keys they need.
5. **No policy, no journaling.** Adapters know pids and OS calls only.
   Which processes, clamping, ownership and restoration rules live in the
   executor/core.

Implementations: `PosixPlatformAdapter` (Linux), `WindowsPlatformAdapter`
(priority classes via psutil; suspend/resume unsupported),
`MacOSPlatformAdapter` (signals; affinity unsupported), chosen by
`detect_adapter()`. Each reports `CapabilityRegistry(os_name)` for its own
family, so Windows/macOS contracts are testable on any host.

Known boundary: **cgroup membership is not behind the adapter yet.** It is
Linux-only filesystem work in `SystemExecutor._cgroup_limit`, gated by the
capability registry. Extracting it is migration step 5 below.

## 3. Capability model (`arc/capability.py`)

```python
class Capability(str, Enum):
    NICE, RAISE_PRIORITY, AFFINITY, SUSPEND, RESUME,
    CGROUP_LIMIT, BATTERY, PROCESS_SNAPSHOT

class CapabilityState(str, Enum):
    AVAILABLE = "available"      # platform exposes it
    LIMITED   = "limited"        # reduced form only (e.g. cannot raise priority back)
    UNSUPPORTED = "unsupported"  # platform has no such operation

@dataclass(frozen=True)
class CapabilityInfo:
    capability: Capability
    state: CapabilityState
    reason: str = ""
    requires_privilege: bool = False
```

`CapabilityRegistry(os_name=None)` probes the host via `platform_compat`;
with an explicit `"windows"`/`"macos"`/`"linux"` it describes that family
deterministically. `snapshot()` returns a JSON-serializable dict used by
`arc status` and the web dashboard (`/api/state.capabilities`):

| Capability | Linux | Windows | macOS |
|---|---|---|---|
| nice | available | available (priority class) | available |
| raise_priority | available if CAP_SYS_NICE/root, else **limited** | available (per-process permission at call time) | limited without root |
| affinity | available | available | **unsupported** |
| suspend / resume | available | **unsupported** | available |
| cgroup_limit | available if `/sys/fs/cgroup` present (privileged) | **unsupported** | **unsupported** |
| battery | if sensor | if sensor | if sensor (WSL: interop bridge) |
| process_snapshot | available | available | available |

`requires_privilege` is advisory metadata (the operation *may* need
elevation); the authoritative permission outcome is per-call
(`permission_denied`), because privilege varies by target process.

## 4. Transaction lifecycle (`arc/transactions.py` + `arc/recovery.py`)

One transaction = one prepared OS modification, owned by exactly one source.

```text
begin(owner, action, pid, prev, requested)     [durable BEFORE the OS call]
        |
        v
   prepared ──mutation verifiably did not happen──▶ abandoned (reason recorded)
        |
        │ mutation applied + read-back verified
        v
     applied ──restore verified──▶ restored
        │   └──restore impossible/conflicting──▶ stays applied (pending)
        └──process dies / platform reboot / third state──▶ stays pending
                for operator: `arc recovery retry|abandon`
```

Rules:

- **Ownership.** Every record carries `owner` (contract name from the
  engine; `""` for direct executor use). `arc recovery status` shows it;
  `TransactionManager.pending(owner=...)` filters by it. The engine passes
  `owner=` to executors that accept it and stamps `AppliedChange.owner`
  for legacy executors.
- **Verify-before-mutate** (target identity: pid + create_time) and
  **verify-after-mutate** (adapter read-back) bracket every OS call.
  Journal `prepare` failure ⇒ no mutation attempted.
- **No blind restoration.** Before restoring, current state must match
  ARC's applied (`requested`) or originally-found (`previous`) state —
  both are safe/idempotent. A *third* state means an external actor owns
  the knob: restoration returns a conflict, the record stays pending, and
  `arc recovery` is the operator's path. Same rule in startup recovery.
- **Idempotence.** Journal transitions are guarded by status; restoring a
  process already in its previous state is a verified no-op success;
  re-running `arc recovery retry` is safe.
- **Receipts.** `TransactionManager.get(id)` returns the full journal row
  (owner, states, status, boot id, timestamps, error/reason).
  `arc explain` renders decisions from the JSONL log plus pending receipts.

## 5. Error model (`arc/errors.py`)

| Code | Meaning | Typical source |
|---|---|---|
| `unsupported` | platform has no such operation | adapter capability gate |
| `permission_denied` | operation exists; caller lacks privilege for this target | psutil `AccessDenied`/`PermissionError` at call time |
| `no_targets` | selector matched nothing | executor resolve |
| `stale_target` | pid gone or reused (create_time mismatch) | identity check |
| `invalid_argument` | request malformed for this platform (cpu list, nice value…) | validation/executor |
| `verification_failed` | mutation attempted; read-back disagrees | adapter/executor |
| `external_conflict` | current state is a third state; restoration refused | verification engine |
| `failed` | anything else | catch-all |

Two result types carry codes, keeping old `status` strings compatible:

- `AdapterResult(ok, code, message, observed)` — single OS primitive.
- `ActionResult(status, changes, message, code="")` — executor outcome;
  `code` is `""` on applied, else the structured reason. `status` remains
  `applied|skipped|failed` for existing consumers (engine, dashboards,
  experiments). Note the deliberate split: *capability* absence is a
  `skipped`/`unsupported` result at the executor layer, while a
  *permission* failure on an attempted mutation is `failed`/
  `permission_denied` with any partial changes preserved.

Typed exceptions (`UnsupportedCapabilityError`, `PermissionDeniedError`,
`VerificationFailedError`, `ExternalChangeConflictError`,
`StaleProcessError`) exist for internal signaling, and
`code_for_exception()` maps OS/psutil exceptions onto codes at boundaries.

## 6. Test strategy (`tests/test_architecture.py` + existing suites)

| Layer | How tested | Evidence here |
|---|---|---|
| Capability model | Registry snapshots (host-probed + explicit windows/macos/linux), JSON serializability | `TestCapabilityRegistry` |
| Error model | `code_for_exception` mapping for permission/stale/invalid/failed; typed-error codes | `TestErrorModel` |
| Adapter contracts | Simulated Windows/macOS adapters return structured `unsupported` without touching pids; missing-pid reads are `stale_target`; real child-process nice round-trip with read-back; unprivileged raise ⇒ `permission_denied`, not `unsupported` | `TestAdapters` |
| Verification | Pure-function tests: prev-or-new acceptance, third-state rejection, affinity set-order, suspend stopped/prev | `TestVerification` |
| Transactions | Owner-scoped pending, receipt fields, applied→restored, abandon reason persisted, unknown id → `None` | `TestTransactions` |
| Executor integration | Structured unsupported code via injected macOS adapter; owner in change + journal; restore refuses external change and leaves it untouched; engine stamps owner on legacy executors | `TestExecutorArchitecture` |
| Recovery | Third-state records stay pending under `recover_pending`; matching records restore (privilege-gated) | `TestRecoveryConflict` + `tests/test_recovery.py` |
| Regressions | Full pre-existing suite (engine lifecycle, journal crash test, dashboards, battery/platform gaps) | 108-test suite, see below |

Not yet verified (stated, not implied): native macOS/Windows execution of
adapters (only simulated-family contracts run here), privileged cgroup
membership, and cross-boot recovery on macOS/Windows boot ids. CI remains
Linux-only until Stage 9 of the reliability program.

## 7. Migration plan

Done in this increment (smallest viable slicing):

1. **Capability registry + error model** added alongside `platform_compat`
   (kept as the probe implementation). `arc status`/web expose snapshots.
2. **Adapter contract + three adapters**; `SystemExecutor` takes an
   injected adapter (default `detect_adapter()`) and uses it for all
   process primitives plus target-identity reads. Cgroup stays executor-side.
3. **TransactionManager facade** over `RecoveryJournal`; additive `owner`
   column migration; executor journals via the facade; prepared records
   whose mutation verifiably did not happen are abandoned with a reason.
4. **Verification engine**: restore-time third-state conflict checks in
   both the executor and startup recovery; `restore_process_state`
   verifies after restoring; unknown action types no longer report
   successful restoration.

Remaining steps, in order:

5. Extract cgroup membership + controller config into the adapter contract
   (Linux implementation) so `SystemExecutor` contains no OS calls at all;
   make controller config part of the same transaction.
6. Replace remaining direct `cap.*` policy probes in the executor
   (clamp check) with registry lookups (`RAISE_PRIORITY` limited state).
7. Move `AppliedChange.target_still_valid()` onto the adapter and drop
   psutil from `actions.py` entirely. Supervised workloads now exist
   (`arc run -- cmd`, `arc/workload.py`); monitors still await a formal
   `WorkloadSource` protocol unifying them with the runner.
8. Contract arbitration/ownership leases (reliability program Stage 8) —
   builds on transaction ownership added here.
9. Native macOS/Windows CI jobs + privileged Linux cgroup integration
   test; packaging (`pyproject.toml`) so the public API is installable.

Test count after this increment: **130 passed, 1 skipped** (131 collected;
the skip is the privilege-gated recovery-restore case in an unprivileged
container). Re-run `python -m pytest -q` before relying on the number.
