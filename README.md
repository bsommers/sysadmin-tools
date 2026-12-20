<div align="center">

<a href="docs/README.md">
  <img src="docs/assets/logo.svg" alt="sysadmin-tools — Zero-Dependency Linux Telemetry, Guard, Network &amp; Forensics" width="100%" />
</a>

<br />

![Version](https://img.shields.io/badge/version-v0.7.0-00e5ff?style=for-the-badge&labelColor=050811)
![Python](https://img.shields.io/badge/python-3.10%2B-38bdf8?style=for-the-badge&labelColor=050811)
![Dependencies](https://img.shields.io/badge/runtime%20deps-0%20stdlib%20only-00ff9d?style=for-the-badge&labelColor=050811)
![CLIs](https://img.shields.io/badge/standalone%20CLIs-8-0284c7?style=for-the-badge&labelColor=050811)
![Tests](https://img.shields.io/badge/tests-224%20passing-00ff9d?style=for-the-badge&labelColor=050811)

**Zero-dependency Linux sysadmin investigation, CPU workload triage, I/O serialization, memory/disk/network/systemd auditing, and post-crash forensics CLIs — engineered to stay responsive when disks are 99%+ saturated.**

[Live Showcase](https://bsommers.github.io/sysadmin-tools/) · [Documentation Hub](docs/README.md) · [User's Guide](docs/user-guide/README.md) · [Architecture](docs/architecture.md) · [Running & CLI Reference](docs/running.md) · [How-To Recipes](docs/how-to.md) · [Diagrams](docs/diagrams/README.md) · [Changelog](CHANGELOG.md)

</div>

---

## Tool Suite

All eight CLIs are **100% self-contained Python 3.10+ standard-library scripts** installed as direct file copies into `~/.local/bin` on your root NVMe (never symlinks to secondary mounts), reading `/proc` and `/sys` directly without shelling out on hot diagnostic paths.

| Icon | CLI | Purpose | User's Guide |
| :---: | :--- | :--- | :--- |
| <img src="docs/assets/icons/icon-investigate.svg" width="32" height="32" alt="sys-investigate icon" /> | **`sys-investigate`** | Live two-snapshot CPU/load/PSI/disk/NVMe-thermal investigator, productivity classifier, mount & cgroup attribution, `--progress-check`, `--diagnose-pid`, and offline `--diff-log` JSONL trend differ (glob & cross-tool aware) | [Ch. 2: Live System Investigation](docs/user-guide/02-live-system-investigation.md) |
| <img src="docs/assets/icons/icon-cpu-triage.svg" width="32" height="32" alt="sys-cpu-triage icon" /> | **`sys-cpu-triage`** | Groups active CPU consumers by normalized workload & batch launcher (`xargs`/`parallel`/`make`/`cargo`), inspects mount-safe log/file growth & turnover, reads CPU/NVMe thermals, and classifies workload productivity | [Ch. 8: CPU Workload Triage](docs/user-guide/08-cpu-workload-triage.md) |
| <img src="docs/assets/icons/icon-io-guard.svg" width="32" height="32" alt="sys-io-guard icon" /> | **`sys-io-guard`** | Per-disk `fcntl.flock` build serializer (locks stored on tmpfs/root) with `CARGO_BUILD_JOBS` cap and `nice` throttling to prevent SSD writeback collapse | [Ch. 3: Preventing I/O Storms](docs/user-guide/03-preventing-io-storms.md) |
| <img src="docs/assets/icons/icon-mem-watch.svg" width="32" height="32" alt="sys-mem-watch icon" /> | **`sys-mem-watch`** | Pure `/proc` two-snapshot RSS/swap growth, reclaim/PSI, and OOM-risk investigator with fastest-grower tracking and 5-status classifier | [Ch. 4: Memory & Disk Auditing](docs/user-guide/04-memory-and-disk-auditing.md) |
| <img src="docs/assets/icons/icon-disk-hogs.svg" width="32" height="32" alt="sys-disk-hogs icon" /> | **`sys-disk-hogs`** | Pure-stdlib `os.scandir` workspace/target/cache analyzer with hardlink dedup, single-filesystem safety, and regenerable hog vs `.git` classification | [Ch. 4: Memory & Disk Auditing](docs/user-guide/04-memory-and-disk-auditing.md) |
| <img src="docs/assets/icons/icon-crash-triage.svg" width="32" height="32" alt="sys-crash-triage icon" /> | **`sys-crash-triage`** | Post-crash & unexpected-reboot forensic investigator: boot timeline, AMD FCH `S5_RESET_STATUS` bit decoder, panic/MCE/OOM/GPU/storage signatures, and `pstore`/`kdump` audit | [Ch. 5: Post-Crash Forensics](docs/user-guide/05-post-crash-forensics.md) |
| <img src="docs/assets/icons/icon-net-watch.svg" width="32" height="32" alt="sys-net-watch icon" /> | **`sys-net-watch`** | Pure `/proc/net/*` multi-snapshot investigator for NIC link/drop deltas, TCP/UDP socket state & queue pressure, SNMP retransmit/checksum deltas, and per-CPU `softnet_stat` drops | [Ch. 7: Network & Systemd Watch](docs/user-guide/07-network-and-systemd-watch.md) |
| <img src="docs/assets/icons/icon-systemd-watch.svg" width="32" height="32" alt="sys-systemd-watch icon" /> | **`sys-systemd-watch`** | Zero-subprocess `/sys/fs/cgroup` v2 & `/proc` investigator for unit memory/OOM events, CFS CPU throttling, I/O PSI, rapid PID churn crash-loops, and journal bursts | [Ch. 7: Network & Systemd Watch](docs/user-guide/07-network-and-systemd-watch.md) |

---

## Visual Architecture & Workflow Showcase

### System Architecture & Kernel Boundary
![sysadmin-tools Architecture Overview](docs/assets/examples/architecture-overview.svg)

### End-to-End Incident Triage Workflow
![sysadmin-tools Incident Triage Workflow](docs/assets/examples/incident-triage-workflow.svg)

> Additional **ASCII**, **Mermaid (`.mmd`)**, and **native draw.io XML (`.drawio`)** diagrams live in [docs/diagrams/README.md](docs/diagrams/README.md).

---

## Quick Start

### Prerequisites
- Linux kernel with `/proc` and `/sys`
- Python `>= 3.10` (standard library only — zero `pip` runtime dependencies)

### Install & Verify

```bash
# 1. Verify syntax, unit tests (188), and live smoke tests (36)
./scripts/verify.sh

# 2. Install standalone executable copies into ~/.local/bin (root NVMe safe)
./scripts/install.sh

# 3. Preview installation without modifying ~/.local/bin
./scripts/install.sh --dry-run
```

### Everyday Commands

```bash
# Diagnose CPU/load/I/O saturation right now (and confirm stall across 2 windows)
sys-investigate --interval 2 --top 15
sys-investigate --progress-check --interval 2
sys-investigate --diagnose-pid 12345 --interval 2

# Group active CPU workloads & classify whether CPU load is productive or suspicious
sys-cpu-triage --interval 2 --markdown
sys-cpu-triage --watch 3 --interval 2 --no-file-stat --exit-on-issue

# Diff trends across recorded --append-log JSONL telemetry offline (supports globs & all 5 sampler/watch tools)
sys-investigate --diff-log ~/.local/state/sysadmin-tools/investigate.jsonl --diff-window 5
sys-investigate --diff-log "~/.local/state/sysadmin-tools/mem-watch*.jsonl" --diff-window 5
sys-investigate --diff-log ~/.local/state/sysadmin-tools/cpu-triage.jsonl --diff-window 5
sys-investigate --diff-log after.jsonl --diff-baseline before.jsonl --json

# Serialize concurrent Rust/C++ builds per physical SSD
sys-io-guard --path /datanapps/cargo-target -- cargo test
sys-io-guard --status

# Hunt RSS leaks, swap pressure, and OOM candidates
sys-mem-watch --interval 2 --top 15

# Find reclaimable build/cache disk hogs safely on one filesystem
sys-disk-hogs ~/src /datanapps --top 20 --depth 2

# Run post-crash / unexpected-reboot forensics with manual follow-up commands
sys-crash-triage --show-steps
sys-crash-triage --boot -1 --no-journalctl --json | jq '.verdict'

# Check NIC drops, TCP retransmits, socket leaks, and softnet pressure
sys-net-watch --interval 1 --samples 2 --top 8

# Check systemd cgroup v2 memory/CPU/IO pressure, crash-loops, and journal bursts
sys-systemd-watch --interval 1 --samples 2 --top 10
```

---

## CLI Reference Summary

| CLI | Key Flags | Exit Codes |
| :--- | :--- | :--- |
| `sys-investigate` | `--interval`, `--top`, `--json \| --markdown`, `--watch [COUNT]`, `--progress-check`, `--diagnose-pid PID`, `--no-statvfs`, `--append-log PATH`, `--diff-log PATH`, `--diff-baseline PATH`, `--diff-window N`, `--exit-on-issue`, `--verbose`, `--version` | `0` ok, `1` error, `2` usage, `3` issue |
| `sys-cpu-triage` | `--interval`, `--top`, `--min-cpu`, `--json \| --markdown`, `--watch [COUNT]`, `--no-file-stat`, `--append-log PATH`, `--exit-on-issue`, `--verbose`, `--version` | `0` ok, `1` error, `2` usage, `3` issue, `130` Ctrl-C |
| `sys-io-guard` | `--path DIR`, `--lock-key NAME`, `--lock-dir DIR`, `--timeout SEC`, `--cargo-jobs N`, `--nice N`, `--env KEY=VAL`, `--status \| --dry-run`, `--json`, `--verbose`, `--version`, `-- CMD...` | child rc, `0` ok, `1` error, `2` usage, `4` lock busy |
| `sys-mem-watch` | `--interval`, `--top`, `--json \| --markdown`, `--watch [COUNT]`, `--append-log PATH`, `--exit-on-issue`, `--verbose`, `--version` | `0` ok, `1` error, `2` usage, `3` issue |
| `sys-disk-hogs` | `[paths ...]`, `--top`, `--depth`, `--min-mib`, `--min-file-mib`, `--one-file-system \| --cross-mounts`, `--no-statvfs`, `--json \| --markdown`, `--verbose`, `--version` | `0` ok, `1` error, `2` usage |
| `sys-crash-triage` | `--boot N`, `--boots-history N`, `--tail-lines N`, `--no-journalctl`, `--journal-timeout SEC`, `--show-steps`, `--json \| --markdown`, `--append-log PATH`, `--exit-on-issue`, `--verbose`, `--version` | `0` ok, `1` error, `2` usage, `3` issue |
| `sys-net-watch` | `--interval`, `--samples N`, `--iface IFACE`, `--top`, `--json \| --markdown`, `--append-log PATH`, `--exit-on-issue`, `--verbose`, `--version` | `0` ok, `1` error, `2` usage, `3` issue |
| `sys-systemd-watch` | `--interval`, `--samples N`, `--top`, `--unit PATTERN`, `--cgroup-root PATH`, `--json \| --markdown`, `--append-log PATH`, `--exit-on-issue`, `--verbose`, `--version` | `0` ok, `1` error, `2` usage, `3` issue |

Ready-to-install user systemd sampler templates (`sys-investigate-sampler`, `sys-cpu-triage-sampler`, `sys-mem-watch-sampler`) live in [`packaging/systemd/`](packaging/systemd/README.md) and automated local verification runs in [`.github/workflows/ci.yml`](.github/workflows/ci.yml). See [docs/running.md](docs/running.md) for full option tables, environment variable precedence, and output schemas.

---

## Documentation & User's Guide

| Document | Description |
| :--- | :--- |
| [**Live Showcase**](https://bsommers.github.io/sysadmin-tools/) | Interactive GitHub Pages overview of all 8 CLIs, architecture, and incident triage playbooks |
| [**User's Guide**](docs/user-guide/README.md) | 8-chapter operational manual covering getting started, live investigation, I/O storm prevention, memory/disk auditing, post-crash forensics, automation/troubleshooting, network/systemd watch, and CPU workload triage |
| [**Documentation Hub**](docs/README.md) | Complete documentation index and reading paths by role |
| [**Purpose & Threat Model**](docs/purpose.md) | Origin incident archaeology, core design tenets, and trust boundaries |
| [**Architecture**](docs/architecture.md) | Subsystems, two-snapshot lifecycle, storage isolation, and verdict engines |
| [**Running & Configuration**](docs/running.md) | Installation targets, full CLI flag tables, env vars, and exit codes |
| [**How-To Recipes**](docs/how-to.md) | Copy-pasteable operational recipes, systemd timers, CI verification, and troubleshooting matrix |
| [**Diagrams Catalog**](docs/diagrams/README.md) | Multi-format ASCII, Mermaid (`.mmd`), and native draw.io (`.drawio`) schematics |
| [**As-Built Buildspec**](docs/BUILDSPEC.md) | Authoritative module contracts, invariants, and verified test baselines |
| [**Engineering Notes**](docs/NOTES.md) | Incident archaeology and kernel/procfs gotchas discovered during live testing |
| [**Changelog**](CHANGELOG.md) | Release history from `v0.1.0` through `v0.7.0` |

---

<div align="center">
  <img src="assets/logo.svg" width="48" height="48" alt="sysadmin-tools square icon" />
  <br />
  <sub>Brand &amp; icon kit generated reproducibly via <code>scripts/render_assets.py</code> — see <code>docs/assets/</code> and <code>assets/</code>.</sub>
</div>
