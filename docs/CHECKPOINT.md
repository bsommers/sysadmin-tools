# Checkpoint — sysadmin-tools Release v0.7.0 — 2026-12-19

**Status:** LOCAL RELEASE READY (`v0.7.0` tagged locally & installed; awaiting confirmation to push `main` + `v0.7.0` and create GitHub Release)

## User Goal & Verbatim Decisions
- **Published baseline (`v0.6.0`):** `origin/main` at `245ef86`, tag `v0.6.0` at `245ef86`, GitHub Release at `https://github.com/bsommers/sysadmin-tools/releases/tag/v0.6.0`, live GitHub Pages at `https://bsommers.github.io/sysadmin-tools/`.
- **Local `main` commits ahead of `origin/main`:**
  - `ab2c75e`: `feat(cpu-triage,investigate): detect reaped-child fork/exec storms`
  - `7c6f209`: `feat(investigate,logging): add cross-tool --diff-log parity and JSONL rotation`
- **Verbatim current decision:** `/release` → bumped version to `0.7.0`, updated `CHANGELOG.md`, docs, assets (`scripts/render_assets.py`), and tests, verified `./scripts/verify.sh` + `./scripts/install.sh`, and prepared local release commit + annotated `v0.7.0` tag.

## Done (with evidence)
- **Version Bump (`0.6.0` -> `0.7.0`):**
  - Updated `pyproject.toml`, `src/sysadmin_tools/__init__.py`, all 8 CLIs in `src/sysadmin_tools/`, and version assertions across unit/smoke tests.
- **Docs & Visual Asset Sync:**
  - Promoted `CHANGELOG.md` `## [Unreleased]` to `## [v0.7.0] - 2026-12-19`.
  - Updated `README.md`, `docs/index.html`, `docs/README.md`, `docs/how-to.md`, `docs/running.md`, `docs/BUILDSPEC.md`, `docs/diagrams/{ascii_architecture.txt,README.md}`, and `docs/user-guide/*.md` (`v0.7.0`, `224` tests: `188` unit, `36` smoke).
  - Regenerated `docs/assets/logo.svg` & `docs/assets/logo.png` via `python3 scripts/render_assets.py`.

## Working-Tree & Environment State
- **Repo path:** `~/src/sysadmin/sysadmin-tools`
- **Remote:** `origin` -> `https://github.com/bsommers/sysadmin-tools.git` (`245ef86` on `origin/main`)
- **Branch:** `main`
- **Background/subagent state:** none active.
- **GitHub CLI wrapper:** `gh-bsommers` (isolated `GH_CONFIG_DIR`, never run `gh auth switch`).

## Suggested Next Steps
- Push `main` and `v0.7.0` tag to `origin` and publish the GitHub Release via `gh-bsommers` once user confirms:
  ```bash
  git push origin main --tags
  ```

## Verification Command
```bash
./scripts/verify.sh
./scripts/install.sh --dry-run
```
