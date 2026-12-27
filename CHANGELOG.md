# Changelog

All notable changes to `sysadmin-tools` are documented in this file.

The format adheres to [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- **`contrib/spatialite`**: the TUI was unusable as first committed. `MainScreen` was yielded from `compose()` (zero-size, blank UI) instead of pushed as a screen; the squarified treemap normalised areas to 1 instead of `W×H` (blocks covered ~0.1% of the view) and laid rows along the long side; Rich style strings used commas (render crash); the 8-colour palette overflowed for >9 entries; the command palette's `layers=` kwarg and `_render()` override crashed Textual; and in treemap view ←/→ opened/closed directories instead of moving the highlight. Layout is now in a stdlib `treemap_layout.py` with unit tests, plus a headless Textual smoke test that skips when `textual` is absent.

### Added
- **`contrib/spatialite`**: optional `ncdu`-style disk-usage drill-down TUI with a squarified treemap view and command palette. Lives under `contrib/` because it needs third-party `textual` and `rich`; the core CLIs remain stdlib-only and `verify.sh` does not cover the TUI. Includes a `-x` / `--one-file-system` option (like `du -x`) and a stdlib-only, unit-tested scanning core (`fsscan.py`).

## [v0.8.0] - 2026-12-19

### Added
- **`sys-investigate --diff-log` support for `sys-crash-triage` JSONL boot-history logs**: auto-detects crash records (`transition` + `hardware_reset` + `unclean_evidence`), tracks unclean-reboot / hardware-reset / kernel-change shares, fatal and context signature category counts, downtime, and EDAC CE/UE; classifies `DEGRADING` / `PERSISTENT_ISSUE` trends with crash-specific reasons and recommendations; and reports recurring fatal signature categories and reset classes (`Fatal-Sig`, `Resets`) in text/Markdown/JSON output.
- **Version & Showcase Sync (`v0.8.0`)**: bumped package and CLI `--version` / JSON `"version"` metadata to `0.8.0`, updated docs/badges/SVG hero banner, and expanded verified test coverage to **227 tests** (`191` unit, `36` smoke via `./scripts/verify.sh`).

## [v0.7.0] - 2026-12-19

### Added
- **Reaped-Child (`cutime` + `cstime`) Fork/Exec Storm Detection** (`sys-cpu-triage`, `sys-investigate`):
  - Added `parse_proc_stat_full()` (keeping `parse_proc_stat()` 6-tuple intact) and `utime`/`stime`/`cutime`/`cstime` tracking on `ProcSnap` with exited-child baseline subtraction, PID 1 / `systemd` / `init` exclusion, and `cpus * CLK_TCK * dt_sec` core-budget clamping.
  - `sys-cpu-triage`: collapses randomized inline `-c`/`-e` IDs/hex tokens and long spaced `argv[0]` binaries in `normalize_workload_key()`, applies `--min-cpu` at the group level so hundreds of low-CPU shell loops aggregate cleanly, classifies high-`cstime` zero-output fork/exec storms as `SUSPICIOUS` (`is_issue=True`), reports `reaped_child_cpu_pct` + `unaccounted_cpu_pct`, and recommends `sys-systemd-watch` on large unaccounted CPU gaps.
  - `sys-investigate`: adds `compute_fork_storm_families()`, `child_cpu_pct` on `proc_metrics`, `top_child_cpu` in JSON/text/Markdown output, and `SUSPECTED_SPIN_OR_RUNAWAY` verdict escalation when fork/exec storms are active.
  - Documented the `2026-12-04` `bt-quit-*` incident and anti-false-positive math in `docs/NOTES.md`.
- **Cross-Tool `--diff-log` Parity & Size-Capped JSONL Log Rotation**:
  - Extended `sys-investigate --diff-log` / `--diff-baseline` (`_detect_log_source_tool()`, `_metrics_for_source()`, `classify_log_trend()`, `render_diff_text()`, `_collect_recurring_offenders()`) to analyze `sys-cpu-triage` (reaped-child/unaccounted CPU, CPU PSI, recurring `cpu_workloads`), `sys-net-watch` (RX/TX kbps, link errors, NIC drops, TCP retransmits/queues/CLOSE_WAIT, UDP rcvbuf errors, softnet drops/squeeze, recurring `net_ifaces`), and `sys-systemd-watch` (memory/CPU/I/O pressure units, crash-loop counts, unit CPU/throttling/mem/IO peaks, journal growth, recurring `systemd_units`) JSONL logs alongside `sys-investigate` and `sys-mem-watch`.
  - Added `--log-max-mib MIB` and `--log-keep N` (plus `append_jsonl_log(..., max_bytes=..., keep=...)` rotating to `<stem>.1.jsonl`..`<stem>.N.jsonl`, compatible with `--diff-log` glob sorting) across all 6 `--append-log` CLIs (`sys-investigate`, `sys-cpu-triage`, `sys-mem-watch`, `sys-crash-triage`, `sys-net-watch`, `sys-systemd-watch`), and wired `--log-max-mib 10 --log-keep 5` into all 3 `packaging/systemd/*-sampler.service` templates.
- **Version & Showcase Sync (`v0.7.0`)**: bumped package and CLI `--version` / JSON `"version"` metadata to `0.7.0`, updated docs/badges/SVG hero banner, and expanded verified test coverage to **224 tests** (`188` unit, `36` smoke via `./scripts/verify.sh`).

## [v0.6.0] - 2026-12-03

### Added
- **`sys-cpu-triage` CLI** (`src/sysadmin_tools/sys_cpu_triage.py`): zero-dependency, zero-subprocess `/proc` and `/sys` CPU workload triage CLI that normalizes interpreter/script invocations, groups sibling batch workers (`xargs -P`, `parallel -j`, `make`, `ninja`, `cargo`, `pytest`, `cursor-agent`, `claude`), inspects mount-safe output log growth and process turnover (`--no-file-stat` opt-out), reads CPU package (`k10temp`/`coretemp`/`thermal_zone*`) and NVMe temperatures + AMD GPU busy percentages, and classifies each group (`YES`, `LIKELY`, `SUSPICIOUS`, `THRASHING`, `STALLED`) alongside the host verdict (`bottleneck`, `productivity`, `oversubscribed`).
- **JSONL Telemetry & Offline Diff Parity**:
  - Added `--append-log PATH` to `sys-net-watch`, `sys-systemd-watch`, and `sys-cpu-triage` (now supported across all 6 telemetry CLIs: `sys-investigate`, `sys-mem-watch`, `sys-crash-triage`, `sys-net-watch`, `sys-systemd-watch`, `sys-cpu-triage`).
  - Extended `sys-investigate --diff-log` / `--diff-baseline` to support multi-file glob patterns (chronologically sorted across rotated logs) and `sys-mem-watch` JSONL logs (`psi.some.avg10`, `swap_used_pct` / `mem_psi_some10` degradation signals, `source_tool` detection, and recurring `mem_grower_comms` / `oom_risk_comms`).
- **Universal `--version` & JSON Version Parity**: added `--version` across all 8 CLIs and top-level `"version": "0.6.0"` in JSON outputs (`sys-cpu-triage`, `sys-mem-watch`, `sys-disk-hogs`, `sys-crash-triage`, `sys-net-watch`, `sys-systemd-watch`, `sys-io-guard` `--status`/`--dry-run` payloads, and `sys-investigate --diff-log`).
- **Additional User Systemd Sampler Templates** (`packaging/systemd/`): added `sys-cpu-triage-sampler.{service,timer}` and `sys-mem-watch-sampler.{service,timer}` alongside `sys-investigate-sampler.{service,timer}` and updated `packaging/systemd/README.md`.
- **Expanded Test Coverage**: added unit and live smoke tests across all 8 CLIs and packaging templates, bringing total verified coverage to **206 tests** (`171` unit, `35` smoke via `./scripts/verify.sh`).
- **Documentation, Icon & Showcase Sync**:
  - Added Chapter 8 ([`08-cpu-workload-triage.md`](docs/user-guide/08-cpu-workload-triage.md)) to the User's Guide and synchronized root `README.md`, `docs/{README,purpose,architecture,running,how-to,BUILDSPEC}.md`, `docs/user-guide/*`, and `docs/diagrams/*`.
  - Added `icon-cpu-triage.svg` (`64x64`), expanded `architecture-overview.svg` (`1120x570`), and updated hero banner, workflow graphic, and GitHub Pages showcase (`docs/index.html`) for all 8 standalone CLIs (`206` tests).

### Changed
- Updated `pyproject.toml`, `src/sysadmin_tools/__init__.py`, `scripts/install.sh`, `scripts/render_assets.py`, and `tests/unit/test_packaging_templates.py` to package, install, and validate all 8 standalone CLIs at `v0.6.0`.

## [v0.5.0] - 2026-11-24

### Added
- **`sys-net-watch` CLI** (`src/sysadmin_tools/sys_net_watch.py`): zero-dependency, zero-subprocess `/proc/net/*` investigator for NIC errors/drops (`/proc/net/dev`), IPv4/IPv6 TCP & UDP socket state and queue pressure (`/proc/net/{tcp,tcp6,udp,udp6}`), SNMP retransmit/reset/checksum deltas (`/proc/net/snmp`), and per-CPU softnet packet drop & `time_squeeze` deltas (`/proc/net/softnet_stat`) with deterministic 5-status classification (`LINK_ERRORS`, `PACKET_DROPS`, `ELEVATED_RETRANSMITS`, `SOCKET_PRESSURE`, `HEALTHY`).
- **`sys-systemd-watch` CLI** (`src/sysadmin_tools/sys_systemd_watch.py`): zero-subprocess `/sys/fs/cgroup` v2, `/proc`, and journal-directory investigator tracking per-unit memory pressure & OOM events, CFS CPU throttling, I/O PSI, rapid PID-churn service crash-loops, and journal directory byte-growth bursts with deterministic classification (`MEMORY_PRESSURE`, `CRASH_LOOP_SUSPECTED`, `IO_PRESSURE`, `CPU_THROTTLING`, `JOURNAL_BURST`, `HEALTHY`).
- **Offline JSONL Trend Differ in `sys-investigate`**: `--diff-log PATH`, `--diff-baseline PATH`, and `--diff-window N` summarize and compare `--append-log` JSONL files (`STABLE_HEALTHY`, `RECOVERING`, `INTERMITTENT_ISSUES`, `PERSISTENT_ISSUE`, `DEGRADING`, `SINGLE_SNAPSHOT_HEALTHY`, `SINGLE_SNAPSHOT_ISSUE`), detect corrupt JSONL lines gracefully, and rank recurring offenders; also added `--version`.
- **User systemd Sampler Templates** (`packaging/systemd/`): ready-to-install `sys-investigate-sampler.service`, `sys-investigate-sampler.timer`, and `packaging/systemd/README.md` (`Nice=10`, `IOSchedulingClass=best-effort`, `MemoryMax=128M`, `--no-statvfs`).
- **Hardened CI & GitHub Pages Showcase**:
  - SHA-pinned GitHub Actions CI (`.github/workflows/ci.yml`) running `./scripts/verify.sh` and `./scripts/install.sh --dry-run` with `paths-ignore` to conserve CI minutes.
  - Interactive GitHub Pages showcase site (`docs/index.html`, `docs/.nojekyll`) and SHA-pinned deployment workflow (`.github/workflows/pages.yml`).
- **v0.5.0 Brand Icons & Synchronized Docs**:
  - Added `icon-net-watch.svg` and `icon-systemd-watch.svg` (`64x64`), expanded `architecture-overview.svg` (`1120x520`) for all 7 CLIs and `--diff-log`, updated `logo.svg`/`logo.png` and `incident-triage-workflow.svg` via `scripts/render_assets.py`.
  - Added Chapter 7 ([`07-network-and-systemd-watch.md`](docs/user-guide/07-network-and-systemd-watch.md)) and synchronized all docs, buildspec, and diagrams to `v0.5.0`.

### Changed
- Updated `pyproject.toml`, `src/sysadmin_tools/__init__.py`, and `scripts/install.sh` to package and install all 7 standalone CLIs (`v0.5.0`).
- Expanded verification baseline to **166 passing tests** (`unit` 143 tests, `smoke` 23 tests via `./scripts/verify.sh`).

## [v0.4.0] - 2026-11-22

### Added
- **`sys-crash-triage` CLI** (`src/sysadmin_tools/sys_crash_triage.py`): standalone zero-dependency Linux post-crash and unexpected-reboot forensic investigator:
  - Boot timeline, kernel version change, and downtime-gap analysis (`--boot`, `--boots-history`, `--tail-lines`).
  - Hardware reset-reason decoder for AMD FCH `S5_RESET_STATUS` (`0xCF9` warm/full reset, `sync_flood`, `thermal_trip`, `watchdog_timeout`, `ac_power_loss`, `sleep_state_power_loss`, ACPI transitions).
  - Unclean-shutdown detection (journal corruption, filesystem recovery, NUL log gaps).
  - Crash signature scanner covering kernel panic/oops, MCE/EDAC/AER hardware errors, thermal trips, OOM killer, watchdog/hung-task lockups, GPU faults, and NVMe/filesystem storage faults, with high-volume audit/Bluetooth noise filtering.
  - Crash-capture readiness audit (`efi_pstore`, `/var/lib/systemd/pstore`, `kdump-tools` `USE_KDUMP` vs `crashkernel=`, `/var/crash`, EDAC ECC counters, `unattended-upgrades` correlation).
  - Offline/degraded `--no-journalctl` mode, bounded `--journal-timeout`, `--show-steps` manual runbook, deterministic `--json` / `--markdown`, `--append-log` JSONL, and `--exit-on-issue` (exit `3`).
  - 14 unit tests (`tests/unit/test_sys_crash_triage.py`) and 3 live smoke tests (`tests/smoke/test_crash_triage_smoke.py`).
- **Complete Documentation Suite & Multi-Chapter User's Guide**:
  - Core docs: `docs/README.md`, `docs/purpose.md`, `docs/architecture.md`, `docs/running.md`, `docs/how-to.md`.
  - 6-chapter User's Guide under `docs/user-guide/` (`README.md`, `01-getting-started.md` through `06-automation-and-troubleshooting.md`).
  - Multi-format diagram catalog under `docs/diagrams/` (ASCII `ascii_architecture.txt`, Mermaid `*.mmd`, native draw.io XML `*.drawio`).
- **Brand, Icon & Visual Showcase Kit** (`scripts/render_assets.py`):
  - Futuristic obsidian-black + light-blue neon grid hero banner (`docs/assets/logo.svg`, `docs/assets/logo.png`), square app/repo icon (`assets/logo.svg`, `assets/logo.png`, `docs/assets/icon.svg`), 5 cohesive `64x64` CLI icons (`docs/assets/icons/icon-*.svg`), and 2 architecture/workflow showcase graphics (`docs/assets/examples/*.svg`), linked from root `README.md` and `docs/`.

### Changed
- Updated `pyproject.toml`, `src/sysadmin_tools/__init__.py`, and `scripts/install.sh` to package and install all 5 standalone CLIs (`v0.4.0`).
- Expanded verification baseline to **106 passing tests** (`syntax` 0s, `unit` 91 tests, `smoke` 15 tests via `./scripts/verify.sh`).

## [v0.3.0] - 2026-11-21

### Added
- **`sys-io-guard`** (`src/sysadmin_tools/sys_io_guard.py`): per-disk `fcntl.flock` build serializer using `/proc/mounts` + `/sys/block/dm-*/slaves`, tmpfs/root lock dir, atomic `.meta` holder inspection (`--status`), `--dry-run`, `--timeout` (exit `4`), `CARGO_BUILD_JOBS` cap, `--nice`, and `--env`.
- **`sys-mem-watch`** (`src/sysadmin_tools/sys_mem_watch.py`): pure `/proc` two-snapshot RSS/swap growth, reclaim/PSI, and OOM-risk investigator with 5-status verdict classifier, `--watch`, `--append-log`, and `--exit-on-issue`.
- **`sys-disk-hogs`** (`src/sysadmin_tools/sys_disk_hogs.py`): iterative `os.scandir` workspace/target/cache disk usage analyzer with hardlink deduplication, single-filesystem default (`--one-file-system`), safe `statvfs` / `--no-statvfs`, regenerable build/cache hog classification, and non-reclaimable `.git` tracking.
- **`sys-investigate` v0.3.0 telemetry**: `--diagnose-pid PID` process/subtree drill-down, pure `/sys` NVMe thermal telemetry + thermal alerting in `classify_verdict()`, and bounded `/proc/<pid>/cgroup` attribution (`docker:`, `podman:`, `containerd:`, `systemd:`).

### Changed
- Updated `scripts/install.sh` and `scripts/verify.sh` to install and syntax-check all standalone CLIs automatically.

## [v0.2.0] - 2026-11-21

### Added
- **Mount-safety hardening**: `is_safe_statvfs_fstype()` skips non-local/FUSE/network/automount filesystems before `os.statvfs()`, plus `--no-statvfs` flag.
- **Process-to-mount attribution**: bounded `/proc/<pid>/{cwd,fd}` `os.readlink()` resolution for `top_io` and `d_state_top` offenders.
- **Two-window stall verification (`--progress-check`)**: compares consecutive sampling windows to distinguish transient spikes from confirmed stalls.
- **JSONL telemetry logging (`--append-log PATH`)**: appends deterministic compact JSON lines per report.

### Fixed
- Single-process `THRASHING_LOW_EFFICIENCY` and `WEDGED_OR_STALLED` verdicts now always emit actionable recommendations instead of falling through to `"No immediate intervention needed."`.
- Deep-queue high-latency writes (`w_await >= 250ms` and `aqu_sz >= 16`) now classify as `THRASHING_LOW_EFFICIENCY` even when `util_pct < 90%`.

## [v0.1.0] - 2026-11-21

### Added
- Initial `sysadmin-tools` repository scaffold (`pyproject.toml`, `AGENTS.md`, `scripts/install.sh`, `scripts/verify.sh`, `docs/{CHECKPOINT,NOTES,BUILDSPEC}.md`).
- **`sys-investigate` v0.1.0**: pure `/proc` + `/sys` two-snapshot CPU/load/PSI/memory/disk/GPU investigator, thread-level `D`-state + `wchan` aggregation, overlapping workload detector, and deterministic productivity verdict engine.
- Standalone root-NVMe installation (`install -m 0755`) avoiding symlinks to secondary disks.

### Fixed
- `total_disk_mbs` falls back to all physical disks (`sat_disks or disks`) when rolling PSI triggers `IO_WAIT_SATURATION` without an instantaneously saturated disk.
