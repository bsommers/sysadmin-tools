#!/usr/bin/env python3
"""Live smoke tests executing sys-cpu-triage against real Linux /proc and /sys."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "src" / "sysadmin_tools" / "sys_cpu_triage.py"


class TestCpuTriageSmoke(unittest.TestCase):
    def test_live_json_output(self) -> None:
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "--interval", "0.3", "--top", "5", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        data = json.loads(r.stdout)
        for key in (
            "version",
            "timestamp",
            "sample_sec",
            "verdict",
            "cpu_pct",
            "load",
            "turnover",
            "psi",
            "memory",
            "disks",
            "gpus",
            "cpu_temps",
            "reaped_child_cpu_pct",
            "unaccounted_cpu_pct",
            "workloads",
        ):
            self.assertIn(key, data)
        self.assertGreaterEqual(data["reaped_child_cpu_pct"], 0.0)
        self.assertGreaterEqual(data["unaccounted_cpu_pct"], 0.0)
        self.assertIn(
            data["verdict"]["bottleneck"],
            {"IO_WAIT_SATURATION", "MEMORY_PRESSURE", "CPU_COMPUTE_BOUND", "HEALTHY_IDLE"},
        )
        self.assertIn(
            data["verdict"]["productivity"],
            {
                "PRODUCTIVE_COMPUTE",
                "PRODUCTIVE_WITH_ISSUES",
                "THRASHING",
                "STALLED",
                "SUSPICIOUS_ACTIVITY",
                "HEALTHY_IDLE",
            },
        )
        for w in data["workloads"]:
            self.assertIn(w["productivity"], {"YES", "LIKELY", "SUSPICIOUS", "THRASHING", "STALLED"})
            self.assertIn("self_cpu_pct_total", w)
            self.assertIn("child_cpu_pct_total", w)
            self.assertIn("orphan_count", w)

    def test_live_markdown_output(self) -> None:
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "--interval", "0.3", "--top", "5", "--markdown"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        for heading in (
            "### Verdict",
            "### System Snapshot (",
            "### What Is Using CPU",
            "### Bottleneck / Next Steps",
        ):
            self.assertIn(heading, r.stdout)

    def test_live_text_watch_and_no_file_stat(self) -> None:
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "--interval", "0.2", "--watch", "1", "--no-file-stat"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        self.assertIn("CPU Triage @", r.stdout)
        self.assertIn("=== System Snapshot ===", r.stdout)
        self.assertIn("=== What Is Using CPU ===", r.stdout)
        self.assertIn("=== Bottleneck / Next Steps ===", r.stdout)

    def test_version_flag(self) -> None:
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        self.assertIn("sys-cpu-triage 0.6.0", r.stdout)

    def test_live_append_log_nested_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "nested" / "cpu.jsonl"
            r = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--interval",
                    "0.2",
                    "--watch",
                    "1",
                    "--no-file-stat",
                    "--append-log",
                    str(log_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertTrue(log_path.is_file())
            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            entry = json.loads(lines[0])
            self.assertEqual(lines[0], json.dumps(entry, sort_keys=True, separators=(",", ":")))
            self.assertEqual(entry["version"], "0.6.0")
            self.assertIn("verdict", entry)
            self.assertIn("workloads", entry)


if __name__ == "__main__":
    unittest.main()
