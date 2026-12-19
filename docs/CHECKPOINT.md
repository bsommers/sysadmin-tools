# Checkpoint — sysadmin-tools Cross-Tool `--diff-log` & JSONL Log Rotation — 2026-12-19

**Status:** COMPLETE (verified & ready to install/commit; `v0.6.0` remains latest published release)

## User Goal & Verbatim Decisions
- **Published baseline (`v0.6.0`):** `origin/main` at `245ef86`, tag `v0.6.0` at `245ef86`, GitHub Release at `https://github.com/bsommers/sysadmin-tools/releases/tag/v0.6.0`, live GitHub Pages at `https://bsommers.github.io/sysadmin-tools/`.
- **Local `main` commit (`ab2c75e`):** Committed & locally installed the `cutime`+`cstime` fork-storm detection feature (`sys-cpu-triage`, `sys-investigate`, tests, and docs).
- **Verbatim current decision:** `"1, then 2"` → completed #1 (verified, installed, committed `ab2c75e` on `main`), then implemented both #2 roadmap items: cross-tool `--diff-log` parity and size-capped JSONL log rotation.

## Done (with evidence)
- **Cross-Tool `sys-investigate --diff-log` Parity (`src/sysadmin_tools/sys_investigate.py`):**
  - Extended `_detect_log_source_tool()`, `_extract_snapshot_metrics()`, `_metrics_for_source()`, `_summarize_extracted_log()`, `_collect_recurring_offenders()`, `classify_log_trend()`, `diff_jsonl_logs()`, and `render_diff_text()` to support `sys-cpu-triage`, `sys-net-watch`, and `sys-systemd-watch` JSONL logs alongside `sys-investigate` and `sys-mem-watch`.
  - Surfaces tool-specific metrics, peaks, degradation signals, and recurring offenders (`cpu_workloads`, `net_ifaces`, `systemd_units`).
- **Size-Capped JSONL Log Rotation (`--log-max-mib` / `--log-keep`):**
  - Added `_rotated_log_path()` + `append_jsonl_log(..., max_bytes=0, keep=5)` rotating `<stem>.jsonl` -> `<stem>.1.jsonl`..`<stem>.N.jsonl` (matching `--diff-log` glob patterns) and `--log-max-mib` / `--log-keep` CLI flags across all 6 `--append-log` CLIs (`sys-investigate`, `sys-cpu-triage`, `sys-mem-watch`, `sys-crash-triage`, `sys-net-watch`, `sys-systemd-watch`).
  - Wired `--log-max-mib 10 --log-keep 5` into `packaging/systemd/sys-{investigate,cpu-triage,mem-watch}-sampler.service` and documented in `packaging/systemd/README.md`, `README.md`, `docs/how-to.md`, `docs/user-guide/06-automation-and-troubleshooting.md`, `docs/BUILDSPEC.md`, and `CHANGELOG.md`.
- **Verification:**
  - `./scripts/verify.sh` passed all stages (`syntax`, `188` unit tests, `36` smoke tests — **224 tests total**).

## Working-Tree & Environment State
- **Repo path:** `~/src/sysadmin/sysadmin-tools`
- **Remote:** `origin` -> `https://github.com/bsommers/sysadmin-tools.git` (`245ef86` on `origin/main`)
- **Branch:** `main` (`ab2c75e` committed locally; cross-tool `--diff-log` + JSONL rotation changes in working tree pending final `./scripts/install.sh` & optional commit/push/release).
- **Background/subagent state:** none active.
- **GitHub CLI wrapper:** `gh-bsommers` (isolated `GH_CONFIG_DIR`, never run `gh auth switch`).

## Suggested Next Steps
- Review `git diff`, commit the cross-tool `--diff-log` & JSONL rotation changes on `main`, and optionally push / cut `v0.7.0` when ready (updating badge counts in `docs/index.html` / `scripts/render_assets.py` from `206` to `224` if releasing).

## Verification Command
```bash
./scripts/verify.sh
./scripts/install.sh
```
