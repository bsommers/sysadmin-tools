"""Headless smoke test for contrib/spatialite (skipped unless textual is installed)."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import textual  # noqa: F401
    HAVE_TEXTUAL = True
except ImportError:
    HAVE_TEXTUAL = False

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "contrib" / "spatialite"))


@unittest.skipUnless(HAVE_TEXTUAL, "textual not installed")
class SpatialiteTuiSmoke(unittest.TestCase):
    def test_list_treemap_palette_and_navigation(self):
        import spatialite as sp

        async def run(root):
            app = sp.SpatialiteApp(root)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause(0.5)
                await pilot.press("v")
                await pilot.pause(0.5)
                tm = app.main_screen.query_one("#treemap")
                self.assertEqual(tm.size.width, 100)
                self.assertTrue(all(c >= 0 for r in tm._owner for c in r))
                first = tm.selected
                await pilot.press("right", "down")
                await pilot.pause(0.2)
                self.assertNotEqual(tm.selected, first)
                self.assertEqual(app.current, root)
                await pilot.press("slash", *"hidden", "enter")
                await pilot.pause(0.3)
                self.assertTrue(app.hide_hidden)
                await pilot.press("enter")
                await pilot.pause(0.3)
                self.assertNotEqual(app.current, root)
                await pilot.press("escape", "q")

        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
            for i in range(12):  # more entries than palette colours
                os.makedirs(os.path.join(td, f"d{i}"))
                Path(td, f"d{i}", "f").write_bytes(b"x" * 4096 * (i + 1))
            asyncio.run(run(td))


if __name__ == "__main__":
    unittest.main()
