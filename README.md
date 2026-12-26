
# ARC — Adaptive Resource Control

**Make more room for AI on the hardware you already own.**

ARC is a resource intelligence and management platform designed to help people understand, optimise and safely manage the computing resources available on their machines.

It monitors system activity, identifies resource bottlenecks, explains workload requirements and provides a foundation for applying reversible resource-management policies.

Our long-term objective is to make local AI workloads more accessible, particularly on computers with limited hardware resources.

> Understand your hardware. Reduce unnecessary resource contention. Make room for more useful computing.

---

## The problem

AI workloads are becoming part of everyday computing.

Running local language models, development environments, inference servers and autonomous agents can put considerable pressure on CPU, RAM and GPU memory.

However, not everyone has access to expensive hardware.

A computer with limited memory can still be useful for AI development, provided its available resources are understood and managed carefully.

The problem is not always that individual applications consume too much memory. It is often that multiple workloads compete for the same limited resources.

Existing operating-system tools expose resource information and controls, but users still have to understand the situation and coordinate those controls themselves.

ARC aims to provide that missing management layer.

## Our vision

**Help anyone, on any operating system, get more out of the computer they already own, so there is room to run AI.**

ARC is being developed as a system management layer between applications and operating-system resource controls.

It follows four principles:

| Principle | What ARC does |
|---|---|
| See | Understand available hardware and current resource consumption. |
| Explain | Identify bottlenecks and explain them in understandable language. |
| Act | Apply controlled resource-management changes with user permission. |
| Undo | Restore changes when workloads finish or after recoverable failures. |

ARC does not promise to magically reduce every application's memory requirements.

Instead, it aims to reduce unnecessary resource contention, improve workload allocation and help users make informed decisions about what their hardware can support.

An application that has been closed is not something ARC can automatically restore. Recovery applies to resource settings and operations that ARC has recorded and can safely reverse.

---

## Core capabilities

### 1. Resource intelligence

Understand the machine before attempting to optimise it.

ARC's resource intelligence layer is intended to identify:

- CPU model, architecture and available cores.
- Total and available system memory.
- Swap capacity and usage.
- GPU and VRAM information where supported.
- Process-level CPU and memory consumption.
- Operating-system capabilities.
- Resource pressure and workload contention.

The objective is to explain not only what is consuming resources, but also why a particular workload may struggle to run.

### 2. Resource optimisation

ARC aims to identify opportunities to improve resource allocation.

Potential actions include:

- Adjusting process scheduling priorities.
- Managing CPU affinity where supported.
- Applying resource limits.
- Managing selected background workloads.
- Identifying processes that contribute to memory pressure.
- Suggesting alternative workload configurations.

Resource changes must be bounded, explainable and reversible wherever possible.

ARC should never terminate applications or modify arbitrary processes without an explicit user-authorised policy.

### 3. AI workload enablement

One of ARC's central long-term goals is making local AI more accessible.

The planned AI workload advisor will help users understand whether their hardware can support a particular model or inference configuration.

It will consider:

- Model parameter count.
- Weight quantisation.
- Runtime overhead.
- Context length.
- KV-cache requirements.
- Available system memory.
- GPU memory and offloading requirements.
- Concurrent workload consumption.

The initial model memory estimator provides a first-order estimate. It is not a guarantee that a model will load or execute successfully.

Future integrations will investigate local inference systems such as Ollama and compatible inference APIs.

### 4. Safe resource management

Resource management is only useful if it does not compromise system stability.

ARC is being developed around:

- Original-state snapshots.
- Persistent recovery records.
- Process identity validation.
- Restoration verification.
- Failure retention and retry.
- Single-instance coordination.
- Startup recovery.
- Fault-injection testing.

The goal is to ensure that ARC can account for its resource modifications and recover safely when operations fail.

Full crash-safe enforcement and privileged integration testing remain development requirements.

---

## Architecture

ARC follows a shared-core, platform-adapter architecture.

```text
                 ARC USER INTERFACE
              CLI / Desktop / Local API
                         |
                         v
                 SHARED ARC CORE
                         |
          +--------------+--------------+
          |              |              |
          v              v              v
      Telemetry       Policy        AI Workload
       Engine         Engine          Advisor
          |              |              |
          +--------------+--------------+
                         |
                         v
                RESOURCE MANAGEMENT
                         |
          +--------------+--------------+
          |              |              |
          v              v              v
       Recovery      Policy          Capability
       Manager      Arbitration       Registry
          |              |              |
          +--------------+--------------+
                         |
                         v
              PLATFORM ABSTRACTION
                         |
          +--------------+--------------+
          |              |              |
          v              v              v
        Linux         Windows          macOS
       Adapter        Adapter         Adapter
```

The shared core determines what should happen.

Platform adapters determine how an operation can be performed safely on the current operating system.

Each adapter must explicitly report its supported capabilities. ARC must never pretend that an unsupported operation succeeded.

### Technology direction

| Component | Current or proposed technology |
|---|---|
| Initial resource engine | Python |
| Future performance-sensitive core | Rust, subject to benchmarking |
| Resource intelligence | Lightweight telemetry and OS interfaces |
| Recovery storage | SQLite |
| AI integrations | Local inference APIs |
| Future desktop interface | Tauri |
| Testing | pytest and platform-specific integration tests |

A complete rewrite is not a prerequisite. The existing Python engine remains the foundation while its correctness, performance and interfaces are established.

---

## Platform strategy

ARC is intended to support multiple operating systems, but development is deliberately staged.

**Linux is the first production target.**

Linux offers useful resource-management mechanisms, including cgroup v2, process scheduling controls and Pressure Stall Information (PSI).

macOS is also being used as a development and compatibility environment.

Windows support follows once the shared interfaces and Linux resource-management lifecycle are stable.

| Capability | Linux | macOS | Windows |
|---|---|---|---|
| CPU and memory monitoring | Supported | Initial support | Planned |
| Hardware profiling | Initial support | Initial support | Planned |
| Process monitoring | Supported | Supported | Planned |
| Process priority management | Supported, permission-dependent | Limited, permission-dependent | Planned |
| CPU affinity | Supported | Not currently supported | Planned |
| Suspend and resume | Supported, permission-dependent | Initial support | Planned |
| cgroup v2 | Linux-specific | Not applicable | Not applicable |
| Resource recovery | In development | Compatibility work | Planned |
| AI workload assessment | Initial estimator | Initial estimator | Planned |

Platform capabilities are not expected to be identical.

ARC will expose the operations available on each operating system instead of attempting to force a uniform implementation.

---

## Current development status

ARC is an actively evolving engineering project.

The following capabilities have been developed in successive implementation previews:

| Component | Development status |
|---|---|
| Resource monitoring | Implemented |
| Contract-based policy engine | Implemented |
| Process priority management | Implemented |
| CPU affinity management | Implemented on supported platforms |
| Suspend and restoration | Implemented with platform restrictions |
| Partial action failure handling | Improved |
| Process identity validation | Implemented |
| Persistent SQLite recovery journal | Implemented |
| Recovery coordinator | Implemented |
| Transactional priority and affinity operations | Implemented in development builds |
| macOS compatibility foundations | In development |
| Hardware profiling | Initial implementation |
| Adaptive sampling controller | Initial implementation |
| Bounded telemetry storage | Initial implementation |
| AI model memory estimator | Initial implementation |
| Complete crash-safe enforcement | Not yet established |
| Full cgroup rollback and privileged validation | Outstanding |
| Complete Windows adapter | Planned |
| Desktop application | Planned |

Implementation does not automatically mean production readiness. Privileged operations, failure scenarios and platform-specific behaviour must be independently validated.

---

## Installation

Requirements:

- Python 3.10 or newer.
- Git.
- A supported operating system.
- A Python virtual environment.

Clone the repository:

```bash
git clone https://github.com/gagankishoreint-glitch/Arc2.0.git

cd Arc2.0
```

Create a virtual environment:

```bash
python3 -m venv .venv

source .venv/bin/activate
```

On Windows:

```powershell
.venv\Scripts\activate
```

Install dependencies:

```bash
python -m pip install -r requirements.txt
python -m pip install pytest
```

A virtual environment is recommended on every platform and particularly important on macOS with Homebrew Python.

---

## Using ARC

### Inspect system capabilities

```bash
python -m arc status
```

### Profile hardware

```bash
python -m arc profile
```

### Estimate AI model memory requirements

```bash
python -m arc assess-model \
  --parameters 7 \
  --bits 4 \
  --context 4096
```

This provides a first-order memory estimate. Actual inference requirements depend on the model architecture, runtime, context configuration, KV cache, offloading and concurrent applications.

### Validate a resource contract

```bash
python -m arc validate contracts/examples/full_suite.yaml
```

### Run the terminal dashboard

```bash
python -m arc dashboard \
  --contracts contracts/examples/full_suite.yaml
```

### Run the local web dashboard

```bash
python -m arc web \
  --contracts contracts/examples/full_suite.yaml
```

The dashboard defaults to:

```text
http://127.0.0.1:8777
```

It is intended for local access. Exposing it to a network requires additional security controls.

### Run a demonstration

```bash
python -m arc demo
```

### Run deterministic simulation

```bash
python -m arc simulate --scenario <scenario-file>
```

### Run the built-in self-test

```bash
python -m arc selftest
```

### Run the test suite

```bash
python -m pytest tests/ -q
```

Do not assume that passing unit tests establishes privileged OS integration or crash safety. Those require dedicated integration and fault-injection tests.

---

## Resource contracts

ARC's original contract engine remains an important part of the architecture.

A contract describes:

1. A trigger condition.
2. One or more resource-management actions.
3. A restoration rule.

Example:

```yaml
contracts:
  - name: compile-boost

    description: Prioritise compilation while a compiler is running.

    trigger:
      type: process_appears
      match: "gcc|cc1plus|make"
      debounce_sec: 1.0

    actions:
      - type: set_nice
        target:
          match: "cc1plus"
        nice: -5

      - type: set_nice
        target:
          match: "chromium"
        nice: 10

    restore:
      mode: on_trigger_clear

    cooldown_sec: 5.0
```

The contract engine evaluates conditions against system state and coordinates the corresponding resource actions.

Actual permissions and supported actions depend on the operating system.

The complete contract schema is documented in:

[docs/HOW_ARC_WORKS.md](docs/HOW_ARC_WORKS.md)

---

## Performance and evaluation

ARC must remain lightweight.

The initial engineering targets are:

| Metric | Target |
|---|---:|
| Idle CPU usage | Below 0.5% average |
| Idle memory usage | Below 50 MB |
| Monitoring overhead | Minimise unnecessary scans |
| Recovery correctness | 100% across defined fault-injection cases |
| Unintended resource modifications | Zero in the safety test suite |

These are targets to measure, not established achievements.

Performance evaluation must consider:

- Number of monitored processes.
- Sampling frequency.
- Enabled telemetry sources.
- Dashboard activity.
- Operating-system environment.
- Hardware configuration.

A successful optimisation must improve the intended workload without causing unacceptable regressions elsewhere.

---

## Development roadmap

ARC is being developed incrementally.

### Stage 1 — Reliable Linux resource engine

- Correct resource action semantics.
- Safe process identification.
- Transactional resource modifications.
- Durable recovery.
- cgroup v2 integration.
- Failure and interruption testing.

### Stage 2 — Resource intelligence

- Accurate hardware profiling.
- CPU and memory pressure analysis.
- PSI integration on Linux.
- Adaptive sampling.
- Bounded telemetry.
- Workload bottleneck explanations.

### Stage 3 — AI workload advisor

- Model memory estimation.
- Quantisation and context-length analysis.
- Runtime integrations.
- Resource-aware workload recommendations.
- Concurrent inference workload analysis.

### Stage 4 — Cross-platform support

- Stabilise the shared resource interface.
- Complete Windows adapters.
- Improve macOS support.
- Establish platform-specific capability reporting.
- Validate restoration semantics separately on each OS.

### Stage 5 — Desktop application

- Accessible resource overview.
- Clear workload explanations.
- User-authorised optimisation.
- Resource history.
- Recovery visibility.
- Simple configuration.

### Stage 6 — Open resource platform

- Public APIs.
- Policy extensions.
- Integration interfaces.
- Community contributions.
- Reproducible benchmarks.
- Published engineering evaluations.

---

## Engineering principles

ARC follows these principles:

**Safety before optimisation**

No performance improvement justifies an unsafe resource modification.

**Measure before claiming**

Performance improvements must be supported by reproducible measurements.

**Explain before acting**

Users should understand what ARC wants to change and why.

**Recover wherever possible**

Every supported resource modification should have an explicit restoration strategy.

**Platform honesty**

Unsupported operations must be reported clearly rather than silently approximated.

**Low overhead**

A resource-management application should not become a significant resource consumer itself.

**Local-first**

Hardware profiling and resource-management decisions should work locally. Remote AI services should not be required for basic functionality.

---

## Contributing

Contributions are welcome as ARC develops.

Areas of interest include:

- Linux resource management.
- Cross-platform systems programming.
- Process and workload monitoring.
- Memory-pressure analysis.
- Local AI inference.
- Recovery and fault tolerance.
- Performance measurement.
- Testing and documentation.

Before contributing:

1. Read the project documentation.
2. Run the existing test suite.
3. Understand the platform-specific limitations.
4. Add regression tests for behavioural changes.
5. Avoid making privileged resource modifications without a clear recovery strategy.

Please include reproducible evidence for performance or reliability claims.

---

## Project information

**Project:** ARC — Adaptive Resource Control

**Repository:** [gagankishoreint-glitch/Arc2.0](https://github.com/gagankishoreint-glitch/Arc2.0)

**License:** MIT

ARC originated as an Operating Systems project and is evolving into a broader resource intelligence and management platform.

The long-term objective is to make computing resources more accessible by helping people understand their hardware, manage competing workloads and run useful AI applications on the computers they already own.

**More room to compute. More room for AI.**
