"""Unit tests for contrib/spatialite/fsscan.py (stdlib-only scanning core)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "contrib" / "spatialite"))
import fsscan  # noqa: E402


class FsScanTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self._td.cleanup)
        self.root = self._td.name
        os.makedirs(os.path.join(self.root, "a"))
        os.makedirs(os.path.join(self.root, "mnt"))
        Path(self.root, "a", "f").write_bytes(b"x" * 8192)
        Path(self.root, "mnt", "g").write_bytes(b"y" * 8192)

    def test_default_includes_everything(self):
        nodes, total = fsscan.scan_dir(self.root, False)
        self.assertEqual({n.name for n in nodes}, {"a", "mnt"})
        self.assertGreaterEqual(total, 16384)

    def test_one_fs_skips_other_device_dirs(self):
        mnt = os.path.join(self.root, "mnt")
        real = fsscan._same_dev
        with mock.patch.object(fsscan, "_same_dev",
                               side_effect=lambda p, d: False if p == mnt else real(p, d)):
            nodes, total = fsscan.scan_dir(self.root, False, one_fs=True)
        self.assertEqual({n.name for n in nodes}, {"a"})
        full, _ = fsscan.scan_dir(self.root, False)
        self.assertLess(total, sum(n.size for n in full))

    def test_dir_size_one_fs_prunes_walk(self):
        sub = os.path.join(self.root, "mnt")
        real = fsscan._same_dev
        with mock.patch.object(fsscan, "_same_dev",
                               side_effect=lambda p, d: False if p == sub else real(p, d)):
            pruned = fsscan.dir_size(self.root, one_fs=True)
        self.assertLess(pruned, fsscan.dir_size(self.root))

    def test_hidden_filter_and_missing_dir(self):
        Path(self.root, ".h").write_bytes(b"z" * 4096)
        names = {n.name for n in fsscan.scan_dir(self.root, True)[0]}
        self.assertNotIn(".h", names)
        self.assertEqual(fsscan.scan_dir(os.path.join(self.root, "nope"), False), ([], 0))


if __name__ == "__main__":
    unittest.main()
