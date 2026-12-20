# Checkpoint — sysadmin-tools Release v0.8.0 — 2026-12-19

**Status:** RELEASED (`v0.8.0` pushed; `origin/main` and tag `v0.8.0` at `cf819e5`; GitHub Release: https://github.com/bsommers/sysadmin-tools/releases/tag/v0.8.0; GitHub Pages verified serving v0.8.0 with 227 tests; `ci` and `pages` runs succeeded). Previous release `v0.7.0` at `04b9f81`.

## Included in v0.8.0
- `80a28ec` feat(investigate): `sys-investigate --diff-log` support for `sys-crash-triage` JSONL boot-history logs (unclean/hardware-reset/kernel-change shares, signature categories, downtime, EDAC; `Fatal-Sig` / `Resets` offenders).
- Version bump `0.7.0` -> `0.8.0` across `pyproject.toml`, package + 8 CLIs, tests, docs, regenerated `docs/assets/logo.{svg,png}`; `CHANGELOG.md` promoted to `[v0.8.0]`.
- Verified: `./scripts/verify.sh` PASS (227 tests: 191 unit, 36 smoke); `./scripts/install.sh --dry-run` OK.

## Next Steps
- None pending for `v0.8.0`. BUILDSPEC §6 lists no planned candidates; choose the next feature with the user and start it under `## [Unreleased]` in `CHANGELOG.md`.

## Verification Command
```bash
./scripts/verify.sh
./scripts/install.sh --dry-run
```
