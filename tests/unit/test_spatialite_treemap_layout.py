"""Unit tests for contrib/spatialite/treemap_layout.py."""
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "contrib" / "spatialite"))
from treemap_layout import squarify  # noqa: E402


class SquarifyTests(unittest.TestCase):
    CASES = [
        ([50, 30, 20, 10, 5, 5, 1], 80, 24),
        ([1] * 10, 80, 24),
        ([100, 0, 0], 40, 10),
        ([9, 1], 10, 40),
    ]

    def test_rects_tile_the_whole_area_inside_bounds(self):
        rnd = random.Random(1)
        cases = list(self.CASES) + [(sorted((rnd.random() ** 3 for _ in range(40)), reverse=True), 120, 30)]
        for vals, W, H in cases:
            rects = squarify([float(v) for v in vals], W, H)
            self.assertEqual(len(rects), len(vals))
            self.assertAlmostEqual(sum(w * h for _, _, w, h in rects), 1.0, places=6)
            for x, y, w, h in rects:
                self.assertGreaterEqual(x, -1e-9)
                self.assertGreaterEqual(y, -1e-9)
                self.assertLessEqual(x + w, 1 + 1e-9)
                self.assertLessEqual(y + h, 1 + 1e-9)

    def test_areas_are_proportional(self):
        rects = squarify([60.0, 30.0, 10.0], 100, 50)
        areas = [w * h for _, _, w, h in rects]
        self.assertAlmostEqual(areas[0] / areas[1], 2.0, places=3)

    def test_aspect_ratios_reasonable(self):
        rects = squarify([float(v) for v in (50, 30, 20, 10, 5, 5, 1)], 80, 24)
        worst = max(max(w * 80 / (h * 24), h * 24 / (w * 80)) for _, _, w, h in rects)
        self.assertLess(worst, 12)

    def test_empty_and_degenerate(self):
        self.assertEqual(squarify([], 10, 10), [])
        self.assertEqual(squarify([1.0], 0, 10), [])


if __name__ == "__main__":
    unittest.main()
