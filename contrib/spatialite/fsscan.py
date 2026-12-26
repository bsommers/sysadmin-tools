"""Stdlib-only filesystem scanning core for spatialite (testable without textual)."""
from __future__ import annotations

import os
from dataclasses import dataclass

BLOCK = 512        # 512-byte block accounting, matching du(1)


def fmt(n: float) -> str:
    """Human readable byte count."""
    if n < 1024:
        return f"{int(n)} B"
    n = float(n)
    for unit in ("K", "M", "G", "T", "P"):
        n /= 1024
        if n < 1024 or unit == "P":
            return f"{n:.1f} {unit}"
    return f"{n:.1f} P"


def dir_size(path: str, one_fs: bool = False) -> int:
    """Directory tree size, du-style (does not follow symlinks).

    With ``one_fs`` the walk never descends into a directory on a different
    device than ``path`` (like ``du -x``), so stalled secondary mounts are
    never touched.
    """
    total = 0
    try:
        dev = os.lstat(path).st_dev
    except OSError:
        return 0
    for root, dirs, files in os.walk(path, onerror=lambda e: None):
        if one_fs:
            dirs[:] = [d for d in dirs if _same_dev(os.path.join(root, d), dev)]
        for name in files:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            total += st.st_blocks * BLOCK
    return total


def _same_dev(path: str, dev: int) -> bool:
    try:
        return os.lstat(path).st_dev == dev
    except OSError:
        return False


@dataclass
class Node:
    name: str
    size: int
    is_dir: bool
    path: str


def scan_dir(path: str, hide_hidden: bool, one_fs: bool = False) -> tuple[list[Node], int]:
    """One level of a directory: entries sorted big-first plus the level total."""
    nodes: list[Node] = []
    total = 0
    try:
        entries = list(os.scandir(path))
        dev = os.lstat(path).st_dev
    except OSError:
        return [], 0
    for entry in entries:
        name = entry.name
        if hide_hidden and name.startswith("."):
            continue
        is_dir = False
        try:
            if entry.is_dir(follow_symlinks=False):
                if one_fs and not _same_dev(entry.path, dev):
                    continue  # mount point: skipped like `du -x`
                is_dir = True
                size = dir_size(entry.path, one_fs)
            else:
                size = entry.stat(follow_symlinks=False).st_blocks * BLOCK
        except OSError:
            continue
        nodes.append(Node(name, size, is_dir, entry.path))
        total += size
    nodes.sort(key=lambda n: (-n.size, n.name.lower()))
    return nodes, total
