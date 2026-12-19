# Checkpoint — sysadmin-tools Unreleased Fork-Storm (`cutime`+`cstime`) Detection — 2026-12-04

**Status:** COMPLETE (local uncommitted changes verified & installed; `v0.6.0` remains latest published release)

## User Goal & Verbatim Decisions
- **Published baseline (`v0.6.0`):** `origin/main` at `245ef86`, tag `v0.6.0` at `245ef86`, GitHub Release at `https://github.com/bsommers/sysadmin-tools/releases/tag/v0.6.0`, live GitHub Pages at `https://bsommers.github.io/sysadmin-tools/`.
- **Verbatim current request:** `"whats chewing up CPU? I hear the fans"` → diagnosed 147 leaked `bt-quit-*` `sh` loops (~9.2 cores, ~2,940 forks/sec in `cutime`+`cstime`) → `"yes. run the kill. then: add these bonus future ideas to the plan and build them"`.

## Done (with evidence)
- **Live Host Recovery:**
  - `SIGKILL` terminated `146` leaked `bt-quit-*` `sleep 0.05` loop processes (`0` remaining).
  - Host `sy` CPU immediately dropped from `21.9–28.2%` to `5.0%` (`id` rose to `74.6%`).
- **Reaped-Child (`cutime` + `cstime`) Fork/Exec Storm Detection (`sys-cpu-triage` & `sys-investigate`):**
  - Added `parse_proc_stat_full()` (8-tuple, delegating `parse_proc_stat()` 6-tuple) and `ProcSnap` `cutime`/`cstime` fields with `= 0` defaults.
  - Implemented exited-child pre-window subtraction (`procs0 - procs1`), PID 1 / `systemd` / `init` exclusion, and `cpus * CLK_TCK * dt_sec` defensive clamping across both CLIs.
  - `sys-cpu-triage`: added inline `-c`/`-e` ID/hex normalization (`<id>`/`<hex>`) and long spaced `argv[0]` shortening in `normalize_workload_key()`, group-level `--min-cpu` filtering, fork/exec storm `SUSPICIOUS` classification, `reaped_child_cpu_pct` & `unaccounted_cpu_pct` telemetry, and `sys-systemd-watch` guidance on large unaccounted gaps.
  - `sys-investigate`: added `compute_fork_storm_families()`, `child_cpu_pct` on `proc_metrics`, `top_child_cpu` section in JSON/text/Markdown, and `SUSPECTED_SPIN_OR_RUNAWAY` verdict escalation.
- **Docs & Journal Sync:**
  - Added `2026-12-04` `bt-quit-*` incident & anti-false-positive math writeup to `docs/NOTES.md`, updated `docs/BUILDSPEC.md` (§3.1, §3.8, §4, §5) and `CHANGELOG.md` (`## [Unreleased]`).

## Working-Tree & Environment State
- **Repo path:** `~/src/sysadmin/sysadmin-tools`
- **Remote:** `origin` -> `https://github.com/bsommers/sysadmin-tools.git` (`245ef86` on `origin/main`)
- **Branch:** `main` with uncommitted local feature/test/doc changes (`src/sysadmin_tools/sys_{cpu_triage,investigate}.py`, `tests/unit/test_sys_{cpu_triage,investigate}.py`, `tests/smoke/test_{cli,cpu_triage}_smoke.py`, `docs/{NOTES,BUILDSPEC,CHECKPOINT}.md`, `CHANGELOG.md`) — intentionally uncommitted/unpushed unless user requests commit/release.
- **Background/subagent state:** none active; all subagents terminated.
- **GitHub CLI wrapper:** `gh-bsommers` (isolated `GH_CONFIG_DIR`, never run `gh auth switch`).

## Suggested Next Steps
- Review `git diff`, commit, and optionally cut `v0.6.1` or `v0.7.0` when ready (along with updating `docs/index.html` / `README.md` / `scripts/render_assets.py` badge count from `206` to `217` if releasing).

## Verification Command
```bash
./scripts/verify.sh
./scripts/install.sh
~/.local/bin/sys-cpu-triage --interval 1 --no-file-stat
```
