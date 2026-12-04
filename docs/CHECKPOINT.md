# Checkpoint — sysadmin-tools `v0.6.0` Release Preparation — 2026-12-03

**Status:** COMPLETE — `v0.6.0` features, parity, sampler templates, full docs/asset sync, and 206-test verification passing locally

## User Goal & Verbatim Decisions
- **Previous published baseline:** `v0.5.0` (`311ca06`), followed by `sys-cpu-triage` (`2a0b055`) and 8-CLI docs sync (`85aa9e9`).
- **Verbatim current request:** `"1. work on 2,3,4 in parallel subagents to the extent possible"` (referring to: 2. JSONL telemetry & diff parity, 3. CLI flag parity & test depth, 4. additional user systemd sampler templates, and then 1. cut & publish `v0.6.0`).

## Done (with evidence)
- **JSONL Telemetry & Diff Parity (Item 2):**
  - Added `--append-log PATH` to `sys-net-watch`, `sys-systemd-watch`, and `sys-cpu-triage` (now consistent across all 6 telemetry CLIs).
  - Extended `sys-investigate --diff-log` / `--diff-baseline` (`resolve_log_paths`, `_load_jsonl_paths`, `_detect_log_source_tool`) for multi-file globbing sorted chronologically and `sys-mem-watch` JSONL logs (`psi.some.avg10`, `swap_used_pct` / `mem_psi_some10` degradation signals, `mem_grower_comms`, `oom_risk_comms`).
- **CLI Flag Parity & Test Depth (Item 3):**
  - Added `VERSION = "0.6.0"` and `--version` across all 8 CLIs, plus `"version": "0.6.0"` in JSON payloads (`sys-mem-watch`, `sys-disk-hogs`, `sys-crash-triage`, `sys-io-guard` `--status`/`--dry-run`, `sys-net-watch`, `sys-systemd-watch`, `sys-cpu-triage`, `sys-investigate --diff-log`).
  - Expanded unit/smoke tests for `sys-cpu-triage` (`detect_launcher`, `inspect_group_evidence`, `read_cpu_temps`, `classify_overall_verdict`, `parse_proc_stat`, `--append-log`) and all other CLIs.
- **Additional User Systemd Sampler Templates (Item 4):**
  - Added `packaging/systemd/sys-cpu-triage-sampler.{service,timer}` and `packaging/systemd/sys-mem-watch-sampler.{service,timer}` alongside `sys-investigate-sampler.{service,timer}`, updated `packaging/systemd/README.md`, and extended `tests/unit/test_packaging_templates.py`.
- **Version Bump, Assets & Docs Sync (`v0.6.0`):**
  - Bumped `pyproject.toml` and `src/sysadmin_tools/__init__.py` to `0.6.0`, updated `CHANGELOG.md` (`## [v0.6.0] - 2026-12-03`), regenerated SVG/PNG assets via `scripts/render_assets.py` (`v0.6.0 · 206 TESTS PASS`), and synchronized root `README.md`, `docs/index.html`, `docs/*.md`, `docs/diagrams/*`, and all 9 `docs/user-guide/*.md` files.

## Working-Tree & Environment State
- **Repo path:** `~/src/sysadmin/sysadmin-tools`
- **Remote:** `origin` -> `https://github.com/bsommers/sysadmin-tools.git` (no branch protection on `main`)
- **Branch:** `main`
- **GitHub CLI wrapper:** `gh-bsommers` (isolated `GH_CONFIG_DIR`, never run `gh auth switch`)

## Verification Command
```bash
./scripts/verify.sh
./scripts/install.sh --dry-run
```
