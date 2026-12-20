# Checkpoint — sysadmin-tools — 2026-12-19

**Status:** `v0.7.0` released (tag `v0.7.0` at `04b9f81`; GitHub Pages verified serving v0.7.0). Post-release work is accumulating under `## [Unreleased]` in `CHANGELOG.md`.

## Done since v0.7.0
- `sys-investigate --diff-log` now supports `sys-crash-triage` JSONL boot-history logs (`src/sysadmin_tools/sys_investigate.py`):
  - Detection via `transition` + `hardware_reset` + `unclean_evidence` keys (`_detect_log_source_tool`).
  - `_CRASH_DIFF_METRICS`: `unclean_pct`, `hw_reset_pct`, `fatal_categories`, `context_categories`, `kernel_change_pct`, `downtime_sec`, `edac_ce`, `edac_ue`.
  - Crash-specific degradation signals/recommendations in `classify_log_trend`; `Fatal-Sig` / `Resets` recurring offenders in `render_diff_text`.
  - 3 new unit tests in `tests/unit/test_sys_investigate.py`; docs (`CHANGELOG.md`, `docs/how-to.md`, `docs/running.md`, `docs/BUILDSPEC.md` §6) updated.
- Verified: `./scripts/verify.sh` all stages PASS; end-to-end run against real `sys-crash-triage --append-log` output.

## Notes
- Degradation thresholds for crash logs are heuristic (modelled on net/systemd ones); revisit with real multi-boot logs.
- `hw_reset_pct` treats every `reset_class` except `NONE`, `SOFTWARE_SHUTDOWN`, `ACPI_TRANSITION` as a hardware reset.
- BUILDSPEC §6 now lists no planned candidates; pick the next feature with the user.

## Verification Command
```bash
./scripts/verify.sh
./scripts/install.sh --dry-run
```
