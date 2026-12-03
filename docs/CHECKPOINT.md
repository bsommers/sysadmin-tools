# Checkpoint — sysadmin-tools `sys-cpu-triage` & 8-CLI Docs Sync — 2026-12-02

**Status:** COMPLETE — `v0.5.0` published + 8th CLI (`sys-cpu-triage`) and full 8-CLI system/user documentation verified locally

## User Goal & Verbatim Decisions
- **Published baseline (`v0.5.0`):** `origin/main` at `a873f73`, tag `v0.5.0` at `311ca06`, GitHub Release and live GitHub Pages showcase at `https://bsommers.github.io/sysadmin-tools/`.
- **Verbatim current request:** `"what next? make full documentation for system and user if we don't already have it. then commit and push if needed doing a PR as and if needed"`

## Done (with evidence)
- **`sys-cpu-triage` CLI & packaging:**
  - `src/sysadmin_tools/sys_cpu_triage.py`, `tests/unit/test_sys_cpu_triage.py` (9 unit tests), `tests/smoke/test_cpu_triage_smoke.py` (4 smoke tests), wired in `pyproject.toml` and `scripts/install.sh`, installed to `~/.local/bin/sys-cpu-triage`.
- **Full 8-CLI User & System Documentation + Diagrams + Showcase:**
  - User's Guide: created `docs/user-guide/08-cpu-workload-triage.md` and updated `docs/user-guide/{README,01-getting-started,06-automation-and-troubleshooting,07-network-and-systemd-watch}.md`.
  - System docs: updated `docs/{README,purpose,architecture,running,how-to,BUILDSPEC}.md`, root `README.md`, and `CHANGELOG.md` (`## [Unreleased]`).
  - Diagrams & showcase assets: updated `scripts/render_assets.py` (added `icon-cpu-triage.svg`, expanded `architecture-overview.svg` to `1120x570` for 8 CLIs, updated hero pills to `8 STANDALONE CLIs` / `179 TESTS PASS`), regenerated `assets/*` and `docs/assets/*`, updated `docs/diagrams/*`, `docs/index.html`, and `tests/unit/test_packaging_templates.py`.

## Working-Tree & Environment State
- **Repo path:** `~/src/sysadmin/sysadmin-tools`
- **Remote:** `origin` -> `https://github.com/bsommers/sysadmin-tools.git` (no branch protection on `main`)
- **Branch:** `main`
- **GitHub CLI wrapper:** `gh-bsommers` (isolated `GH_CONFIG_DIR`, never run `gh auth switch`)

## Verification Command
```bash
./scripts/verify.sh
```
