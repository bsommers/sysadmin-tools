# spatialite (contrib)

`ncdu`-style space-usage drill-down TUI with a squarified treemap view and command palette.

Lives under `contrib/` rather than `src/sysadmin_tools/` because it depends on third-party packages (`textual`, `rich`), whereas the core `sysadmin-tools` CLIs remain strictly Python 3.10+ stdlib only (see `AGENTS.md`).

## Requirements

```bash
pip install textual rich
```

## Usage

```bash
python3 contrib/spatialite/spatialite.py [-x] [path]
```

`-x` / `--one-file-system` never descends into other filesystems (like `du -x`), so stalled secondary mounts are not touched. The stdlib-only scanning core lives in `fsscan.py` and is unit-tested (`tests/unit/test_spatialite_fsscan.py`); the TUI itself still needs `textual` and `rich`.

## Keys

- List view: `↑`/`↓` move, `→`/`Enter` open directory, `Esc`/`Backspace` parent
- Treemap view: arrow keys move block, `Enter` open directory, mouse hover/click
- Both views: `t`/`Home` top, `r` rescan, `h` toggle hidden, `v` toggle list/treemap, `/` or `F1` palette, `q` quit
