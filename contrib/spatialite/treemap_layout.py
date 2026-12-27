"""Stdlib-only squarified treemap layout (testable without textual)."""
from __future__ import annotations

from math import inf


def squarify(values: list[float], W: float, H: float) -> list[tuple[float, float, float, float]]:
    """Classic squarified treemap.

    `values` (biggest first, any units) are tiled to completely cover a
    W × H area.  Returns (x, y, w, h) rectangles in the same area space,
    in input order.
    """
    n = len(values)
    if n == 0 or W <= 0 or H <= 0:
        return []

    # normalise to a unit square so the maths is area-based
    raw_total = sum(values) or 1.0
    floor = raw_total * 0.0005  # zero-sized entries still get a sliver
    vals = [max(v, floor) for v in values]
    total = sum(vals)
    vals = [v * (W * H) / total for v in vals]  # areas in W×H space

    x = y = 0.0
    w, h = float(W), float(H)
    row: list[float] = []
    rects: list[tuple[float, float, float, float]] = []

    def worst(row: list[float], side: float) -> float:
        s = sum(row)
        if s <= 0 or side <= 0:
            return inf
        hi, lo = max(row), min(row)
        if lo <= 0:
            return inf
        return max((side * side * hi) / (s * s), (s * s) / (side * side * lo))

    def commit() -> None:
        nonlocal x, y, w, h, row
        s = sum(row)
        if s <= 0 or not row:
            row = []
            return
        if w >= h:
            # wide remainder: column on the left, laid along the short side (h)
            ww = s / h if h > 0 else 0
            off = 0.0
            for v in row:
                hh = v / ww if ww > 0 else 0
                rects.append((x, y + off, ww, hh))
                off += hh
            x += ww
            w -= ww
        else:
            # tall remainder: strip on top, laid along the short side (w)
            hh = s / w if w > 0 else 0
            off = 0.0
            for v in row:
                ww = v / hh if hh > 0 else 0
                rects.append((x + off, y, ww, hh))
                off += ww
            y += hh
            h -= hh
        row = []

    i = 0
    while i < n:
        side = min(w, h)
        if side <= 0:
            break
        if not row or worst(row + [vals[i]], side) <= worst(row, side):
            row.append(vals[i])
            i += 1
        else:
            commit()
    if row:
        commit()
    return [(rx / W, ry / H, rw / W, rh / H) for rx, ry, rw, rh in rects]
