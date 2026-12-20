# Checkpoint — sysadmin-tools Release v0.7.0 — 2026-12-19

**Status:** RELEASED (`v0.7.0` pushed; `origin/main` and tag `v0.7.0` at `04b9f81`; GitHub Release published at `https://github.com/bsommers/sysadmin-tools/releases/tag/v0.7.0`)

## User Goal & Verbatim Decisions
- **Published baseline (`v0.7.0`):** `origin/main` at `04b9f81`, tag `v0.7.0` at `04b9f81`, GitHub Release at `https://github.com/bsommers/sysadmin-tools/releases/tag/v0.7.0`, GitHub Pages at `https://bsommers.github.io/sysadmin-tools/` (not re-verified after release). Previous release: `v0.6.0` at `245ef86`.
- **Commits included in `v0.7.0` (since `v0.6.0`):**
  - `ab2c75e`: `feat(cpu-triage,investigate): detect reaped-child fork/exec storms`
  - `7c6f209`: `feat(investigate,logging): add cross-tool --diff-log parity and JSONL rotation`
- **Verbatim current decision:** `/release` → bumped version to `0.7.0`, updated `CHANGELOG.md`, docs, assets (`scripts/render_assets.py`), and tests, verified `./scripts/verify.sh` + `./scripts/install.sh`, and prepared release commit `04b9f81` + annotated `v0.7.0` tag; later pushed and published (verified against remote via `git ls-remote` and `gh-bsommers release view`).

## Done (with evidence)
- **Version Bump (`0.6.0` -> `0.7.0`):**
  - Updated `pyproject.toml`, `src/sysadmin_tools/__init__.py`, all 8 CLIs in `src/sysadmin_tools/`, and version assertions across unit/smoke tests.
- **Docs & Visual Asset Sync:**
  - Promoted `CHANGELOG.md` `## [Unreleased]` to `## [v0.7.0] - 2026-12-19`.
  - Updated `README.md`, `docs/index.html`, `docs/README.md`, `docs/how-to.md`, `docs/running.md`, `docs/BUILDSPEC.md`, `docs/diagrams/{ascii_architecture.txt,README.md}`, and `docs/user-guide/*.md` (`v0.7.0`, `224` tests: `188` unit, `36` smoke).
  - Regenerated `docs/assets/logo.svg` & `docs/assets/logo.png` via `python3 scripts/render_assets.py`.

## Working-Tree & Environment State
- **Repo path:** `~/src/sysadmin/sysadmin-tools`
- **Remote:** `origin` -> `https://github.com/bsommers/sysadmin-tools.git` (`04b9f81` on `origin/main`, 0 commits ahead/behind)
- **Branch:** `main`
- **Background/subagent state:** none active.
- **GitHub CLI wrapper:** `gh-bsommers` (isolated `GH_CONFIG_DIR`, never run `gh auth switch`).

## Suggested Next Steps
- None pending for `v0.7.0`. Start the next feature under `## [Unreleased]` in `CHANGELOG.md`.
- Optionally confirm the live GitHub Pages site reflects `v0.7.0`.

## Verification Command
```bash
./scripts/verify.sh
./scripts/install.sh --dry-run
```
