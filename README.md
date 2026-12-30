
<div align="center">

# ARC

### Adaptive Resource Contract Engine

**A resource management layer for modern computing systems.**

ARC observes system workloads, evaluates resource policies, and coordinates how computing resources are allocated across running processes.

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Cross--platform-64748b)](#)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Status](https://img.shields.io/badge/Status-Experimental-orange)](#)

<p align="center">
  <img src="./ARC_ Adaptive Resource Control Cycle.png" alt="ARC — Adaptive Resource Contract Engine" width="100%">
</p>

[Overview](#overview) · [Features](#features) · [Getting Started](#getting-started) · [Documentation](#documentation)

</div>

---

## Overview

Computing resources are limited. Applications compete for CPU time, memory, and other system resources, often without coordinating their demands.

ARC introduces a policy-driven layer between running workloads and operating-system resource controls.

It continuously evaluates system conditions against configurable resource contracts and applies appropriate actions when their conditions are met.

The goal is to make resource management more predictable, adaptive, and transparent.

## Features

| Capability | Description |
|---|---|
| System Monitoring | Observe system metrics and running processes. |
| Resource Contracts | Define resource policies using YAML. |
| Policy Evaluation | Evaluate conditions against live system state. |
| Process Management | Apply supported resource-management actions. |
| Automatic Restoration | Restore managed settings when contract conditions clear. |
| Resource Intelligence | Inspect hardware resources and estimate model memory requirements. |
| Monitoring Interfaces | Inspect system activity through terminal and web interfaces. |
| Simulation | Explore policy behaviour using deterministic scenarios. |

## How It Works

ARC follows a continuous policy-evaluation cycle:

```text
      System Resources
             |
             v
       Monitoring
             |
             v
      Condition Evaluation
             |
             v
      Contract Matching
             |
             v
      Resource Actions
             |
             v
       State Restoration
             |
             v
       Next Evaluation
```

Resource contracts define what should happen, when it should happen, and how managed changes should be restored.

## Technology

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![YAML](https://img.shields.io/badge/YAML-CB171E?style=flat-square&logo=yaml&logoColor=white)
![pytest](https://img.shields.io/badge/Testing-pytest-0A9EDC?style=flat-square&logo=pytest&logoColor=white)
![Git](https://img.shields.io/badge/Version_Control-Git-F05032?style=flat-square&logo=git&logoColor=white)

- Python
- Operating-system process management
- YAML-based policy configuration
- System resource monitoring
- Automated testing with pytest

## Getting Started

### Requirements

- Python 3.10 or newer
- Git

### Installation

```bash
git clone https://github.com/gagankishoreint-glitch/Arc2.0.git
cd Arc2.0

python3 -m venv .venv
source .venv/bin/activate

python -m pip install --upgrade pip
pip install -r requirements.txt
```

### First Run

Inspect the capabilities available on your system:

```bash
python -m arc status
```

Validate the example resource contracts:

```bash
python -m arc validate contracts/examples/full_suite.yaml
```

Run the terminal dashboard:

```bash
python -m arc dashboard --contracts contracts/examples/full_suite.yaml
```

Launch the web interface:

```bash
python -m arc web --contracts contracts/examples/full_suite.yaml
```

The web interface is intended for local use by default.

Run a workload under ARC supervision — no YAML needed. ARC records the
workload's identity and original state, applies its default
workload-priority policy as an owned, journaled transaction, monitors the
workload, restores what it changed (verified by read-back), and writes a
receipt to `logs/arc-run-*.json`:

```bash
python -m arc run -- make test
python -m arc run --protect-foreground -- <command>   # also deprioritise other heavy processes
```

ARC's own lines go to stderr (the workload keeps stdout) and are labelled
`[Applied]`, `[Skipped]`, `[Unsupported]`, `[Failed]`, `[Restored]`,
`[Restoration unverified]`, or `[Recovery required]` — success is only
claimed when verified. Exit code is the workload's, 124 on timeout
(`--duration`), 128+signal on interruption, or 3 when a restoration could
not be verified. `arc run --contracts FILE` remains the contract-engine mode.

Diagnose, browse history, explain, and recover when ARC itself is interrupted:

```bash
python -m arc doctor     # capabilities, journal and lock health
python -m arc history    # past sessions and workload receipts
python -m arc recover    # retry restoring any pending changes
```

Explain what ARC changed, why, and whether anything is still unresolved:

```bash
python -m arc explain            # latest log in ./logs + recovery-journal state
python -m arc recovery status    # unresolved recovery records (exit 1 while any exist)
python -m arc recovery retry     # re-attempt recovery of pending records
```

## Project Structure

```text
ARC/
├── arc/                  Core engine and platform integrations
├── contracts/            Example resource contracts
├── tests/                Automated tests
├── demo/                 Demonstration scenarios
├── experiments/          Experimental evaluations
├── docs/                 Project documentation
└── scripts/              Supporting utilities
```

## Documentation

- [How ARC Works](docs/HOW_ARC_WORKS.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Reliability Program](docs/RELIABILITY_PROGRAM.md)
- [Demo Guide](DEMO_GUIDE.md)
- [Roadmap](ROADMAP.md)
- [Gap Analysis](GAP_ANALYSIS.md)

## Project Status

ARC is an experimental systems project under active development.

Current work focuses on resource-policy correctness, platform compatibility, restoration reliability, and the evolution of its monitoring interface.

Platform capabilities and available resource actions may differ depending on the operating system.

## Contributing

Contributions, bug reports, and technical discussions are welcome.

Before submitting changes:

1. Run the relevant tests.
2. Keep platform-specific behaviour explicit.
3. Include tests for new resource-management behaviour.
4. Document changes that affect resource policies or restoration.

## License

This project is licensed under the [MIT License](LICENSE).

---

<div align="center">

**ARC — Making better use of the hardware we already have.**

</div>
