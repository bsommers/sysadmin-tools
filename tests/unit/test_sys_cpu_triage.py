#!/usr/bin/env python3
"""Unit tests for sys-cpu-triage."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from sysadmin_tools import sys_cpu_triage as sct  # noqa: E402


def _make_snap(
    pid: int,
    ppid: int,
    comm: str,
    argv: list[str],
    state: str = "R",
    utime: int = 1000,
    stime: int = 50,
    rss_mib: float = 100.0,
) -> sct.ProcSnap:
    return sct.ProcSnap(
        pid=pid,
        ppid=ppid,
        comm=comm,
        state=state,
        utime=utime,
        stime=stime,
        cpu_ticks=utime + stime,
        starttime=100,
        argv=argv,
        cmdline=" ".join(argv) if argv else f"[{comm}]",
        workload_key=sct.normalize_workload_key(argv, comm),
        read_bytes=0,
        write_bytes=0,
        wchar=0,
        rss_mib=rss_mib,
        oom_score=100,
        d_threads={},
        r_threads=1 if state == "R" else 0,
        total_threads=1,
        fd_sizes={},
    )


class TestWorkloadNormalizationAndLaunchers(unittest.TestCase):
    def test_short_script_label(self) -> None:
        self.assertEqual(sct.short_script_label("./experiments/learn_params_run.py"), "experiments/learn_params_run.py")
        self.assertEqual(
            sct.short_script_label("/home/bill/src/mobile/andagy/tracker/server.mjs"),
            "andagy/tracker/server.mjs",
        )
        self.assertEqual(sct.short_script_label("/opt/app/worker.py"), "opt/app/worker.py")

    def test_normalize_workload_key_interpreters_and_binaries(self) -> None:
        self.assertEqual(
            sct.normalize_workload_key(
                ["/home/bill/proj/.venv/bin/python3", "-W", "ignore", "experiments/learn_params_run.py", "--arm", "lp"],
                "python3",
            ),
            "experiments/learn_params_run.py",
        )
        self.assertEqual(
            sct.normalize_workload_key(
                ["node", "--require", "dotenv/config", "/home/bill/src/mobile/andagy/tracker/server.mjs"],
                "MainThread",
            ),
            "andagy/tracker/server.mjs",
        )
        self.assertEqual(
            sct.normalize_workload_key(["python3.12", "-m", "http.server", "8000"], "python3.12"),
            "python3 -m http.server",
        )
        self.assertEqual(
            sct.normalize_workload_key(["python3", "-c", "print('hello   world')"], "python3"),
            "python3 -c print('hello world')",
        )
        self.assertEqual(
            sct.normalize_workload_key(["/home/bill/.local/bin/cursor-agent", "--disable-sigusr1"], "MainThread"),
            "cursor-agent",
        )
        self.assertEqual(sct.normalize_workload_key([], "kworker/0:1"), "[kworker/0:1]")

    def test_detect_launcher_xargs_and_task_file(self) -> None:
        snaps = {
            100: _make_snap(
                100,
                1,
                "sh",
                ["sh", "-c", "cat /tmp/tasks.txt | xargs -P 28 -L1 sh -c run"],
            ),
            101: _make_snap(101, 100, "xargs", ["xargs", "-P", "28", "-L1", "sh", "-c", "run"]),
            102: _make_snap(102, 101, "sh", ["sh", "-c", "uv run python experiments/learn_params_run.py"]),
            103: _make_snap(103, 102, "uv", ["uv", "run", "python", "experiments/learn_params_run.py"]),
            104: _make_snap(
                104,
                103,
                "python3",
                ["/proj/.venv/bin/python3", "experiments/learn_params_run.py", "--arm", "lp"],
            ),
        }
        info = sct.detect_launcher(104, snaps)
        self.assertEqual(info["batch_key"], "xargs:101")
        self.assertEqual(info["batch_label"], "xargs -P 28")
        self.assertEqual(info["parallelism"], 28)
        self.assertEqual(info["xargs_task_file"], "/tmp/tasks.txt")


class TestMountSafetyAndTemps(unittest.TestCase):
    def test_is_safe_local_path(self) -> None:
        mounts_txt = "\n".join(
            [
                "/dev/nvme0n1p2 / ext4 rw,relatime 0 0",
                "sshfs#user@host:/data /mnt/remote fuse.sshfs rw 0 0",
                "nas:/export /mnt/nfs nfs4 rw 0 0",
                "proc /proc proc rw 0 0",
            ]
        )
        mounts = sct.read_local_mounts(mounts_txt=mounts_txt)
        self.assertTrue(sct.is_safe_local_path("/var/log/app.log", mounts))
        self.assertFalse(sct.is_safe_local_path("/mnt/remote/out.log", mounts))
        self.assertFalse(sct.is_safe_local_path("/mnt/nfs/out.log", mounts))
        self.assertFalse(sct.is_safe_local_path("/proc/1/fd/1", mounts))
        self.assertFalse(sct.is_safe_local_path("/tmp/foo.log (deleted)", mounts))
        self.assertFalse(sct.is_safe_local_path("socket:[12345]", mounts))

    def test_read_cpu_temps_hwmon_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hw_root = Path(td) / "hwmon"
            tz_root = Path(td) / "thermal"
            hw0 = hw_root / "hwmon0"
            hw0.mkdir(parents=True)
            (hw0 / "name").write_text("nvme\n", encoding="utf-8")
            (hw0 / "temp1_input").write_text("42000\n", encoding="utf-8")

            hw1 = hw_root / "hwmon1"
            hw1.mkdir(parents=True)
            (hw1 / "name").write_text("k10temp\n", encoding="utf-8")
            (hw1 / "temp1_label").write_text("Tctl\n", encoding="utf-8")
            (hw1 / "temp1_input").write_text("70500\n", encoding="utf-8")

            res = sct.read_cpu_temps(hwmon_root=str(hw_root), thermal_root=str(tz_root))
            self.assertEqual(res["source"], "k10temp")
            self.assertEqual(res["temp_c"], 70.5)

            # Fallback to thermal_zone when no CPU hwmon exists
            hw_empty = Path(td) / "hwmon_empty"
            hw_empty.mkdir()
            tz0 = tz_root / "thermal_zone0"
            tz0.mkdir(parents=True)
            (tz0 / "type").write_text("x86_pkg_temp\n", encoding="utf-8")
            (tz0 / "temp").write_text("64200\n", encoding="utf-8")

            res_fb = sct.read_cpu_temps(hwmon_root=str(hw_empty), thermal_root=str(tz_root))
            self.assertEqual(res_fb["source"], "x86_pkg_temp")
            self.assertEqual(res_fb["temp_c"], 64.2)


class TestProductivityClassifiers(unittest.TestCase):
    def _base_group(self, **overrides: object) -> dict[str, object]:
        ev = {
            "has_tty": False,
            "all_sockets_or_pipes": False,
            "regular_log_files": 0,
            "grew_in_window": 0,
            "recently_modified_60s": 0,
            "recently_modified_600s": 0,
            "newest_log_name": None,
            "newest_log_age_sec": None,
            "sample_log_tail": None,
            "log_dir_files": 0,
            "log_dir_recent_60s": 0,
            "xargs_task_total": None,
        }
        ev.update(overrides.pop("evidence_overrides", {}))  # type: ignore[arg-type]
        grp: dict[str, object] = {
            "workload": "worker.py",
            "count": 1,
            "pids": [1001],
            "cpu_pct_total": 80.0,
            "cores_equiv": 0.8,
            "cpu_pct_max": 80.0,
            "sys_ratio": 0.05,
            "rss_total_mib": 200.0,
            "rss_max_mib": 200.0,
            "rss_max_abs_delta_mib": 0.0,
            "rss_max_signed_delta_mib": 0.0,
            "oom_score_max": 100,
            "io_total_mbs": 0.0,
            "wchar_mbs": 0.0,
            "d_threads_total": 0,
            "d_wchans": {},
            "descendant_count_total": 0,
            "oldest_elapsed_sec": 120,
            "oldest_elapsed": "02m00s",
            "turnover": {"started": 0, "exited": 0},
            "evidence": ev,
        }
        grp.update(overrides)
        return grp

    def test_classify_all_five_statuses(self) -> None:
        sys_ok = {"max_disk_util": 5.0, "dirty_gib": 0.01}

        # 1. YES via turnover / log growth
        status, is_issue, ev = sct.classify_workload_group(
            self._base_group(
                workload="experiments/learn_params_run.py (xargs -P 28)",
                count=28,
                cpu_pct_total=2100.0,
                turnover={"started": 2, "exited": 3},
                evidence_overrides={"xargs_task_total": 221, "log_dir_files": 139, "recently_modified_60s": 12},
            ),
            sys_ok,
        )
        self.assertEqual(status, "YES")
        self.assertFalse(is_issue)
        self.assertIn("139/221", ev)

        # 2. LIKELY via interactive TTY with descendants
        status, is_issue, _ = sct.classify_workload_group(
            self._base_group(
                workload="cursor-agent",
                count=2,
                cpu_pct_total=90.0,
                cpu_pct_max=60.0,
                oldest_elapsed_sec=1800,
                oldest_elapsed="30m00s",
                descendant_count_total=4,
                evidence_overrides={"has_tty": True},
            ),
            sys_ok,
        )
        self.assertEqual(status, "LIKELY")
        self.assertFalse(is_issue)

        # 3a. SUSPICIOUS via memory bloat/churn + socket only
        status, is_issue, _ = sct.classify_workload_group(
            self._base_group(
                workload="andagy/tracker/server.mjs",
                count=1,
                cpu_pct_total=66.5,
                cpu_pct_max=66.5,
                rss_total_mib=2734.9,
                rss_max_mib=2734.9,
                rss_max_abs_delta_mib=120.0,
                rss_max_signed_delta_mib=120.0,
                oom_score_max=809,
                oldest_elapsed_sec=4985,
                oldest_elapsed="1h23m05s",
                evidence_overrides={"all_sockets_or_pipes": True},
            ),
            sys_ok,
        )
        self.assertEqual(status, "SUSPICIOUS")
        self.assertTrue(is_issue)

        # 3b. SUSPICIOUS via single-core spin loop
        status, is_issue, _ = sct.classify_workload_group(
            self._base_group(
                workload="spinner",
                count=1,
                cpu_pct_total=99.5,
                cpu_pct_max=99.5,
                oldest_elapsed_sec=900,
                oldest_elapsed="15m00s",
            ),
            sys_ok,
        )
        self.assertEqual(status, "SUSPICIOUS")
        self.assertTrue(is_issue)

        # 3c. SUSPICIOUS via kernel/syscall storm
        status, is_issue, _ = sct.classify_workload_group(
            self._base_group(
                workload="sys_storm",
                count=1,
                cpu_pct_total=75.0,
                cpu_pct_max=75.0,
                sys_ratio=0.82,
                oldest_elapsed_sec=1200,
                oldest_elapsed="20m00s",
            ),
            sys_ok,
        )
        self.assertEqual(status, "SUSPICIOUS")
        self.assertTrue(is_issue)

        # 4. THRASHING via D-state + dirty writeback saturation
        status, is_issue, _ = sct.classify_workload_group(
            self._base_group(
                workload="rust-lld",
                count=12,
                d_threads_total=64,
                d_wchans={"balance_dirty_pages": 64},
                io_total_mbs=18.0,
            ),
            {"max_disk_util": 99.2, "dirty_gib": 12.8},
        )
        self.assertEqual(status, "THRASHING")
        self.assertTrue(is_issue)

        # 5. STALLED via D-state + 0 I/O + 0 turnover
        status, is_issue, _ = sct.classify_workload_group(
            self._base_group(
                workload="hung_writer",
                count=4,
                d_threads_total=8,
                d_wchans={"nfs_wait_on_request": 8},
                io_total_mbs=0.0,
            ),
            sys_ok,
        )
        self.assertEqual(status, "STALLED")
        self.assertTrue(is_issue)

    def test_overall_verdict_invariant_and_rendering(self) -> None:
        groups = [
            {
                "workload": "experiments/learn_params_run.py (xargs -P 28)",
                "count": 28,
                "pids": [101, 102],
                "cpu_pct_total": 2050.0,
                "cores_equiv": 20.5,
                "rss_total_mib": 14300.0,
                "productivity": "YES",
                "is_issue": False,
                "evidence": "139/221 tasks logged (63%); turnover +2/-3",
            },
            {
                "workload": "andagy/tracker/server.mjs",
                "count": 1,
                "pids": [2299425],
                "cpu_pct_total": 66.5,
                "cores_equiv": 0.67,
                "rss_total_mib": 2734.9,
                "productivity": "SUSPICIOUS",
                "is_issue": True,
                "evidence": "up 1h23m05s, 0.00 MB/s disk I/O, RSS=2735 MiB, socket/pipe only",
            },
        ]
        verdict = sct.classify_overall_verdict(
            cpu_pct={"us": 93.6, "sy": 5.0, "wa": 0.0, "id": 0.1, "ni": 0.9, "hi": 0.0, "si": 0.0, "st": 0.0},
            load={"load1": 71.52, "load5": 68.08, "load15": 53.81, "cpus": 32},
            psi={"cpu": {"some": {"avg10": 49.3}}, "io": {"some": {"avg10": 0.0}}, "memory": {"some": {"avg10": 0.0}}},
            mem={"mem_avail_gib": 89.5, "mem_total_gib": 183.7, "dirty_mib": 10.9, "swap_used_gib": 2.38, "swap_total_gib": 8.0},
            disks=[{"device": "nvme0n1", "util_pct": 0.2}],
            r_threads=57,
            d_threads=2,
            groups=groups,
        )
        self.assertEqual(verdict["bottleneck"], "CPU_COMPUTE_BOUND")
        self.assertEqual(verdict["productivity"], "PRODUCTIVE_WITH_ISSUES")
        self.assertTrue(verdict["oversubscribed"])
        self.assertTrue(verdict["is_issue"])
        for step in verdict["next_steps"]:
            self.assertNotIn("No immediate intervention needed.", step)

        rep = {
            "version": sct.VERSION,
            "timestamp": "2026-11-25T21:00:00-05:00",
            "sample_sec": 2.0,
            "verdict": verdict,
            "cpu_pct": {"us": 93.6, "sy": 5.0, "wa": 0.0, "id": 0.1, "ni": 0.9, "hi": 0.0, "si": 0.0, "st": 0.0},
            "load": {"load1": 71.52, "load5": 68.08, "load15": 53.81, "cpus": 32, "r_threads": 57, "d_threads": 2},
            "turnover": {"started": 2, "exited": 3, "total_procs": 1430},
            "psi": {"cpu": {"some": {"avg10": 49.3}}, "io": {"some": {"avg10": 0.0}}, "memory": {"some": {"avg10": 0.0}}},
            "memory": {"mem_avail_gib": 89.5, "mem_total_gib": 183.7, "dirty_mib": 10.9, "swap_used_gib": 2.38, "swap_total_gib": 8.0},
            "disks": [{"device": "nvme0n1", "util_pct": 0.2}],
            "gpus": [{"card": "card1", "busy_pct": 7}],
            "cpu_temps": {"source": "k10temp", "temp_c": 70.5, "sensors": []},
            "nvme_max_temp_c": 42.9,
            "workloads": groups,
        }
        md = sct.render_markdown(rep)
        for header in (
            "### Verdict",
            "### System Snapshot (32 cores",
            "### What Is Using CPU",
            "| Workload | Count | Instant CPU | RSS | Productive? | Evidence |",
            "### Bottleneck / Next Steps",
        ):
            self.assertIn(header, md)
        txt = sct.render_text(rep)
        self.assertIn("=== System Snapshot ===", txt)
        self.assertIn("=== What Is Using CPU ===", txt)
        self.assertIn("=== Bottleneck / Next Steps ===", txt)


class TestCLIValidation(unittest.TestCase):
    def test_invalid_bounds_exit_1(self) -> None:
        for bad_args in (
            ["--interval", "0.05"],
            ["--top", "0"],
            ["--min-cpu", "0.1"],
            ["--watch", "-1"],
        ):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = sct.main(bad_args)
            self.assertEqual(rc, 1)
            self.assertIn("error:", err.getvalue())

    def test_exit_on_issue_code_3(self) -> None:
        fake_rep = {
            "version": sct.VERSION,
            "timestamp": "2026-11-25T21:00:00-05:00",
            "sample_sec": 0.3,
            "verdict": {
                "bottleneck": "CPU_COMPUTE_BOUND",
                "productivity": "SUSPICIOUS_ACTIVITY",
                "oversubscribed": False,
                "is_issue": True,
                "summary": "Suspicious activity.",
                "next_steps": ["Inspect PID 99."],
            },
            "cpu_pct": {"us": 90.0, "sy": 0.0, "wa": 0.0, "id": 10.0, "ni": 0.0, "hi": 0.0, "si": 0.0, "st": 0.0},
            "load": {"load1": 1.0, "load5": 1.0, "load15": 1.0, "cpus": 8, "r_threads": 1, "d_threads": 0},
            "turnover": {"started": 0, "exited": 0, "total_procs": 100},
            "psi": {},
            "memory": {"mem_avail_gib": 10.0, "mem_total_gib": 32.0, "dirty_mib": 1.0, "swap_used_gib": 0.0, "swap_total_gib": 8.0},
            "disks": [],
            "gpus": [],
            "cpu_temps": {"source": None, "temp_c": None, "sensors": []},
            "nvme_max_temp_c": None,
            "workloads": [],
        }
        out = io.StringIO()
        with mock.patch.object(sct, "triage_cpu", return_value=fake_rep), redirect_stdout(out):
            rc = sct.main(["--json", "--exit-on-issue"])
        self.assertEqual(rc, 3)


if __name__ == "__main__":
    unittest.main()
