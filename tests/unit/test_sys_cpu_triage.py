#!/usr/bin/env python3
"""Unit tests for sys-cpu-triage."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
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

    def test_normalize_workload_key_inline_ids_hex_and_chrome_argv0(self) -> None:
        key_a = sct.normalize_workload_key(
            ["sh", "-c", 'trap "touch /tmp/bt-3899375-1796381234/ok" EXIT; sleep 1'],
            "sh",
        )
        key_b = sct.normalize_workload_key(
            ["sh", "-c", 'trap "touch /tmp/bt-4120987-1796999888/ok" EXIT; sleep 1'],
            "sh",
        )
        self.assertEqual(key_a, key_b)
        self.assertIn("<id>-<id>", key_a)
        self.assertLessEqual(len(key_a), len("sh -c ") + 40)

        hex_key_a = sct.normalize_workload_key(
            ["node", "-e", "run('/tmp/job-a1b2c3d4e5f67890abcdef/lock')"],
            "node",
        )
        hex_key_b = sct.normalize_workload_key(
            ["node", "-e", "run('/tmp/job-00112233445566778899aabb/lock')"],
            "node",
        )
        self.assertEqual(hex_key_a, hex_key_b)
        self.assertIn("<hex>", hex_key_a)

        chrome_renderer = sct.normalize_workload_key(
            ["/opt/google/chrome/chrome --type=renderer --crashpad-handler-pid=12345 --enable-crashpad"],
            "chrome",
        )
        self.assertEqual(chrome_renderer, "chrome (--type=renderer)")

        chrome_gpu_with_path = sct.normalize_workload_key(
            ["/opt/google/chrome/chrome --type=gpu-process --user-data-dir=/home/bill/.config/google-chrome --lang=en-US"],
            "chrome",
        )
        self.assertEqual(chrome_gpu_with_path, "chrome (--type=gpu-process)")

        long_spaced = sct.normalize_workload_key(
            ["my-custom-worker --job-label=alpha-beta-gamma-delta-epsilon-zeta"],
            "my-custom-worker",
        )
        self.assertEqual(long_spaced, "my-custom-worker --job-label=alpha-beta-gamma...")
        self.assertEqual(len(long_spaced), 48)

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

    def test_parse_proc_stat_nested_parens_and_spaces(self) -> None:
        fields = " ".join(
            [
                "S",     # 0 state
                "2",     # 1 ppid
                "0", "0", "0", "-1", "4194560", "0", "0", "0", "0",
                "15",    # 11 utime
                "25",    # 12 stime
                "0", "0", "20", "0", "1", "0",
                "98765", # 19 starttime
                "0", "0",
            ]
        )
        stat_txt = f"1234 (kworker/u129:15 (flush)) {fields}\n"
        parsed = sct.parse_proc_stat(stat_txt)
        self.assertEqual(parsed, ("kworker/u129:15 (flush)", "S", 2, 15, 25, 98765))
        self.assertIsNone(sct.parse_proc_stat("1234 (broken S 2 0"))
        self.assertIsNone(sct.parse_proc_stat("1234 (short) S 2 0"))

    def test_parse_proc_stat_full_extracts_cutime_and_cstime(self) -> None:
        fields = " ".join(
            [
                "S",     # 0 state
                "1",     # 1 ppid
                "0", "0", "0", "-1", "4194560", "0", "0", "0", "0",
                "15",    # 11 utime
                "25",    # 12 stime
                "310",   # 13 cutime
                "940",   # 14 cstime
                "20", "0", "1", "0",
                "98765", # 19 starttime
                "0", "0",
            ]
        )
        stat_txt = f"4321 (sh (sub) worker) {fields}\n"
        self.assertEqual(
            sct.parse_proc_stat_full(stat_txt),
            ("sh (sub) worker", "S", 1, 15, 25, 310, 940, 98765),
        )
        self.assertEqual(
            sct.parse_proc_stat(stat_txt),
            ("sh (sub) worker", "S", 1, 15, 25, 98765),
        )
        self.assertIsNone(sct.parse_proc_stat_full("1234 (short) S 1 0"))
        # ProcSnap backwards compatibility: cutime/cstime default to 0
        snap = _make_snap(10, 1, "sh", ["sh"])
        self.assertEqual((snap.cutime, snap.cstime), (0, 0))

    def test_detect_launcher_parallel_build_agents_and_cycles(self) -> None:
        # GNU parallel -j N and cursor-agent ancestor
        snaps_parallel = {
            10: _make_snap(10, 1, "cursor-agent", ["/home/bill/.local/bin/cursor-agent", "--headless"]),
            11: _make_snap(11, 10, "parallel", ["parallel", "-j", "12", "python3", "work.py"]),
            12: _make_snap(12, 11, "python3", ["python3", "work.py", "42"]),
        }
        info_p = sct.detect_launcher(12, snaps_parallel)
        self.assertEqual(info_p["batch_key"], "parallel:11")
        self.assertEqual(info_p["batch_label"], "parallel -j 12")
        self.assertEqual(info_p["parallelism"], 12)
        self.assertEqual(info_p["parent_agent"], "cursor-agent:10")

        # make -j N, ninja, cargo, pytest + claude ancestor
        for idx, (base, argv, exp_label, exp_par) in enumerate(
            [
                ("make", ["make", "-j", "16", "all"], "make -j 16", 16),
                ("ninja", ["ninja", "-C", "build"], "ninja", None),
                ("cargo", ["cargo", "build", "--release"], "cargo", None),
                ("pytest", ["pytest", "-n", "auto"], "pytest", None),
            ],
            start=20,
        ):
            snaps_b = {
                100: _make_snap(100, 1, "claude", ["claude", "--print"]),
                idx: _make_snap(idx, 100, base, argv),
                idx + 200: _make_snap(idx + 200, idx, "cc1", ["cc1", "-O2"]),
            }
            info_b = sct.detect_launcher(idx + 200, snaps_b)
            self.assertEqual(info_b["batch_key"], f"{base}:{idx}")
            self.assertEqual(info_b["batch_label"], exp_label)
            self.assertEqual(info_b["parallelism"], exp_par)
            self.assertEqual(info_b["parent_agent"], "claude:100")

        # Self-cycle (ppid == pid) and missing parent PID
        snaps_cycle = {
            500: _make_snap(500, 500, "selfloop", ["selfloop"]),
            600: _make_snap(600, 99999, "orphan", ["orphan"]),
        }
        for pid in (500, 600, 77777):
            info_c = sct.detect_launcher(pid, snaps_cycle)
            self.assertIsNone(info_c["batch_key"])
            self.assertIsNone(info_c["parent_agent"])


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

    def test_read_cpu_temps_missing_unreadable_and_vendors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing_hw = Path(td) / "no_hwmon"
            missing_tz = Path(td) / "no_thermal"
            self.assertEqual(
                sct.read_cpu_temps(hwmon_root=str(missing_hw), thermal_root=str(missing_tz)),
                {"source": None, "temp_c": None, "sensors": []},
            )

            # Unreadable existing directories (iterdir raises PermissionError)
            existing_hw = Path(td) / "hw_unreadable"
            existing_tz = Path(td) / "tz_unreadable"
            existing_hw.mkdir()
            existing_tz.mkdir()
            with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
                self.assertEqual(
                    sct.read_cpu_temps(hwmon_root=str(existing_hw), thermal_root=str(existing_tz)),
                    {"source": None, "temp_c": None, "sensors": []},
                )

            # coretemp recognition (prefers Package id 0 over hotter core)
            hw_core = Path(td) / "hw_core"
            hw0 = hw_core / "hwmon0"
            hw0.mkdir(parents=True)
            (hw0 / "name").write_text("coretemp\n", encoding="utf-8")
            (hw0 / "temp1_label").write_text("Package id 0\n", encoding="utf-8")
            (hw0 / "temp1_input").write_text("68000\n", encoding="utf-8")
            (hw0 / "temp2_label").write_text("Core 0\n", encoding="utf-8")
            (hw0 / "temp2_input").write_text("72000\n", encoding="utf-8")
            res_core = sct.read_cpu_temps(hwmon_root=str(hw_core), thermal_root=str(missing_tz))
            self.assertEqual(res_core["source"], "coretemp")
            self.assertEqual(res_core["temp_c"], 68.0)
            self.assertEqual(len(res_core["sensors"]), 2)

            # zenpower recognition
            hw_zen = Path(td) / "hw_zen"
            hwz = hw_zen / "hwmon0"
            hwz.mkdir(parents=True)
            (hwz / "name").write_text("zenpower\n", encoding="utf-8")
            (hwz / "temp1_label").write_text("Tdie\n", encoding="utf-8")
            (hwz / "temp1_input").write_text("74500\n", encoding="utf-8")
            res_zen = sct.read_cpu_temps(hwmon_root=str(hw_zen), thermal_root=str(missing_tz))
            self.assertEqual(res_zen["source"], "zenpower")
            self.assertEqual(res_zen["temp_c"], 74.5)

    def test_inspect_group_evidence_guards_and_local_logs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc_root = root / "proc"
            log_dir = root / "logs"
            log_dir.mkdir()
            log1 = log_dir / "worker1.log"
            log2 = log_dir / "worker2.log"
            log1.write_text("init\nstep 42 done\n", encoding="utf-8")
            log2.write_text("other worker\n", encoding="utf-8")
            task_file = root / "tasks.txt"
            task_file.write_text("task_a\n\ntask_b\ntask_c\n", encoding="utf-8")

            # Synthetic /proc/1001/fd with local log symlink
            fd_dir_1001 = proc_root / "1001" / "fd"
            fd_dir_1001.mkdir(parents=True)
            os.symlink(str(log1), fd_dir_1001 / "1")
            os.symlink("pipe:[111]", fd_dir_1001 / "0")

            mounts = {"/": "ext4", "/mnt/remote": "fuse.sshfs", "/mnt/nfs": "nfs4"}
            now_epoch = time.time() + 1.0

            # 1. allow_file_stat=False skips os.stat() completely
            with mock.patch("os.stat", side_effect=AssertionError("os.stat must not be called")):
                ev_no_stat = sct.inspect_group_evidence(
                    members=[{"pid": 1001, "fd_sizes_t0": {str(log1): 1}}],
                    launcher={"xargs_task_file": str(task_file)},
                    mount_fstypes=mounts,
                    allow_file_stat=False,
                    now_epoch=now_epoch,
                    proc_root=str(proc_root),
                )
            self.assertEqual(ev_no_stat["regular_log_files"], 0)
            self.assertEqual(ev_no_stat["grew_in_window"], 0)
            self.assertEqual(ev_no_stat["log_dir_files"], 0)
            self.assertIsNone(ev_no_stat["xargs_task_total"])
            self.assertTrue(ev_no_stat["all_sockets_or_pipes"])

            # 2. Mount-stall guard skips FUSE/NFS FD targets and task files
            fd_dir_1002 = proc_root / "1002" / "fd"
            fd_dir_1002.mkdir(parents=True)
            os.symlink("/mnt/remote/fuse_out.log", fd_dir_1002 / "1")
            os.symlink("/mnt/nfs/nfs_err.log", fd_dir_1002 / "2")
            with mock.patch("os.stat", side_effect=AssertionError("os.stat must not be called for remote FS")):
                ev_remote = sct.inspect_group_evidence(
                    members=[{"pid": 1002, "fd_sizes_t0": {}}],
                    launcher={"xargs_task_file": "/mnt/nfs/tasks.txt"},
                    mount_fstypes=mounts,
                    allow_file_stat=True,
                    now_epoch=now_epoch,
                    proc_root=str(proc_root),
                )
            self.assertEqual(ev_remote["regular_log_files"], 0)
            self.assertIsNone(ev_remote["xargs_task_total"])

            # 3. Local regular log growth, tail reading, log_dir_files, and xargs_task_total
            ev_local = sct.inspect_group_evidence(
                members=[{"pid": 1001, "fd_sizes_t0": {str(log1): 5}}],
                launcher={"xargs_task_file": str(task_file)},
                mount_fstypes=mounts,
                allow_file_stat=True,
                now_epoch=now_epoch,
                proc_root=str(proc_root),
            )
            self.assertEqual(ev_local["regular_log_files"], 1)
            self.assertEqual(ev_local["grew_in_window"], 1)
            self.assertEqual(ev_local["sample_log_tail"], "step 42 done")
            self.assertEqual(ev_local["newest_log_name"], "worker1.log")
            self.assertEqual(ev_local["log_dir_files"], 2)
            self.assertEqual(ev_local["log_dir_recent_60s"], 2)
            self.assertEqual(ev_local["recently_modified_60s"], 1)
            self.assertEqual(ev_local["xargs_task_total"], 3)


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

        # 6. SUSPICIOUS fork/exec storm (even with turnover > 0)
        status, is_issue, ev_storm = sct.classify_workload_group(
            self._base_group(
                workload="sh -c trap \"touch /tmp/bt-quit-ctl-<id>-<id>...",
                count=12,
                cpu_pct_total=900.0,
                self_cpu_pct_total=45.0,
                child_cpu_pct_total=855.0,
                orphan_count=12,
                sys_ratio=0.82,
                oldest_elapsed_sec=45,
                oldest_elapsed="00m45s",
                turnover={"started": 1, "exited": 1},
            ),
            sys_ok,
        )
        self.assertEqual(status, "SUSPICIOUS")
        self.assertTrue(is_issue)
        self.assertIn("fork/exec storm:", ev_storm)
        self.assertIn("12/12 orphaned", ev_storm)

        # Fork/exec storm must NOT trigger if productive logs/disk I/O exist
        status_ok, is_issue_ok, _ = sct.classify_workload_group(
            self._base_group(
                workload="sh -c build_loop",
                count=4,
                cpu_pct_total=200.0,
                self_cpu_pct_total=10.0,
                child_cpu_pct_total=190.0,
                orphan_count=4,
                sys_ratio=0.80,
                io_total_mbs=1.5,
                oldest_elapsed_sec=400,
                oldest_elapsed="06m40s",
            ),
            sys_ok,
        )
        self.assertEqual(status_ok, "YES")
        self.assertFalse(is_issue_ok)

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

    def test_classify_overall_verdict_bottlenecks_and_issue_invariant(self) -> None:
        base_cpu = {"us": 5.0, "sy": 2.0, "wa": 0.0, "id": 93.0, "ni": 0.0, "hi": 0.0, "si": 0.0, "st": 0.0}
        base_load = {"load1": 1.0, "load5": 1.0, "load15": 1.0, "cpus": 16}
        base_psi = {"cpu": {"some": {"avg10": 0.0}}, "io": {"some": {"avg10": 0.0}}, "memory": {"some": {"avg10": 0.0}}}
        base_mem = {"mem_avail_gib": 32.0, "mem_total_gib": 64.0, "dirty_mib": 1.0, "swap_used_gib": 0.0, "swap_total_gib": 8.0}
        base_disks = [{"device": "nvme0n1", "util_pct": 1.0}]

        # HEALTHY_IDLE
        v_idle = sct.classify_overall_verdict(base_cpu, base_load, base_psi, base_mem, base_disks, 1, 0, [])
        self.assertEqual(v_idle["bottleneck"], "HEALTHY_IDLE")
        self.assertEqual(v_idle["productivity"], "HEALTHY_IDLE")
        self.assertFalse(v_idle["is_issue"])
        self.assertEqual(v_idle["next_steps"], ["No immediate intervention needed."])

        # IO_WAIT_SATURATION (with empty groups still flags is_issue=True)
        v_io = sct.classify_overall_verdict(
            {**base_cpu, "wa": 25.0, "id": 68.0},
            base_load,
            base_psi,
            base_mem,
            [{"device": "nvme0n1", "util_pct": 92.0}],
            2,
            4,
            [],
        )
        self.assertEqual(v_io["bottleneck"], "IO_WAIT_SATURATION")
        self.assertTrue(v_io["is_issue"])
        for step in v_io["next_steps"]:
            self.assertNotIn("No immediate intervention needed.", step)

        # MEMORY_PRESSURE (low mem_avail_gib)
        v_mem = sct.classify_overall_verdict(
            base_cpu,
            base_load,
            {**base_psi, "memory": {"some": {"avg10": 24.0}}},
            {**base_mem, "mem_avail_gib": 0.4},
            base_disks,
            2,
            0,
            [],
        )
        self.assertEqual(v_mem["bottleneck"], "MEMORY_PRESSURE")
        self.assertTrue(v_mem["is_issue"])
        for step in v_mem["next_steps"]:
            self.assertNotIn("No immediate intervention needed.", step)

        # STALLED
        stalled_grp = {
            "workload": "hung_writer",
            "count": 4,
            "pids": [201, 202],
            "cpu_pct_total": 0.5,
            "cores_equiv": 0.01,
            "rss_total_mib": 120.0,
            "productivity": "STALLED",
            "is_issue": True,
            "evidence": "8 D-state threads in nfs_wait_on_request with 0.00 MB/s I/O and 0 turnover",
        }
        v_stalled = sct.classify_overall_verdict(base_cpu, base_load, base_psi, base_mem, base_disks, 0, 8, [stalled_grp])
        self.assertEqual(v_stalled["productivity"], "STALLED")
        self.assertTrue(v_stalled["is_issue"])
        for step in v_stalled["next_steps"]:
            self.assertNotIn("No immediate intervention needed.", step)

        # THRASHING (takes precedence over STALLED)
        thrash_grp = {
            "workload": "rust-lld",
            "count": 12,
            "pids": [301, 302],
            "cpu_pct_total": 12.0,
            "cores_equiv": 0.12,
            "rss_total_mib": 4096.0,
            "productivity": "THRASHING",
            "is_issue": True,
            "evidence": "64 D-state threads (dirty=12.80 GiB, disk_util=99.2%)",
        }
        v_thrash = sct.classify_overall_verdict(
            {**base_cpu, "wa": 45.0},
            base_load,
            base_psi,
            base_mem,
            [{"device": "nvme0n1", "util_pct": 99.2}],
            4,
            64,
            [stalled_grp, thrash_grp],
        )
        self.assertEqual(v_thrash["bottleneck"], "IO_WAIT_SATURATION")
        self.assertEqual(v_thrash["productivity"], "THRASHING")
        self.assertTrue(v_thrash["is_issue"])
        for step in v_thrash["next_steps"]:
            self.assertNotIn("No immediate intervention needed.", step)

        # Unaccounted CPU gap triggers sys-systemd-watch guidance
        v_gap = sct.classify_overall_verdict(
            {**base_cpu, "us": 10.0, "sy": 40.0, "id": 50.0},
            {"load1": 8.0, "load5": 7.0, "load15": 6.0, "cpus": 16},
            base_psi,
            base_mem,
            base_disks,
            8,
            0,
            [],
            unaccounted_cpu_pct=750.0,
        )
        self.assertTrue(any("sys-systemd-watch" in s and "~7.5 cores" in s for s in v_gap["next_steps"]))

        # Small unaccounted CPU (< 50% of host_busy or < 200%) does NOT trigger guidance
        v_no_gap = sct.classify_overall_verdict(
            {**base_cpu, "us": 10.0, "sy": 40.0, "id": 50.0},
            {"load1": 8.0, "load5": 7.0, "load15": 6.0, "cpus": 16},
            base_psi,
            base_mem,
            base_disks,
            8,
            0,
            [],
            unaccounted_cpu_pct=150.0,
        )
        self.assertFalse(any("sys-systemd-watch" in s for s in v_no_gap["next_steps"]))


class TestCLIValidation(unittest.TestCase):
    def _fake_report(self, timestamp: str = "2026-11-25T21:00:00-05:00", is_issue: bool = False) -> dict[str, object]:
        return {
            "version": sct.VERSION,
            "timestamp": timestamp,
            "sample_sec": 0.3,
            "verdict": {
                "bottleneck": "CPU_COMPUTE_BOUND" if is_issue else "HEALTHY_IDLE",
                "productivity": "SUSPICIOUS_ACTIVITY" if is_issue else "HEALTHY_IDLE",
                "oversubscribed": False,
                "is_issue": is_issue,
                "summary": "Suspicious activity." if is_issue else "Idle.",
                "next_steps": ["Inspect PID 99."] if is_issue else ["No immediate intervention needed."],
            },
            "cpu_pct": {"us": 90.0 if is_issue else 1.0, "sy": 0.0, "wa": 0.0, "id": 10.0 if is_issue else 99.0, "ni": 0.0, "hi": 0.0, "si": 0.0, "st": 0.0},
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
        fake_rep = self._fake_report(is_issue=True)
        out = io.StringIO()
        with mock.patch.object(sct, "triage_cpu", return_value=fake_rep), redirect_stdout(out):
            rc = sct.main(["--json", "--exit-on-issue"])
        self.assertEqual(rc, 3)

    def test_append_jsonl_log_and_cli_watch_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            direct_path = Path(td) / "sub" / "direct.jsonl"
            sct.append_jsonl_log(direct_path, {"b": 2, "a": 1})
            sct.append_jsonl_log(direct_path, {"b": 3, "a": 4})
            raw_lines = direct_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(raw_lines, ['{"a":1,"b":2}', '{"a":4,"b":3}'])

            cli_log = Path(td) / "nested" / "cli.jsonl"
            rep1 = self._fake_report(timestamp="2026-12-03T18:00:00-05:00")
            rep2 = self._fake_report(timestamp="2026-12-03T18:00:01-05:00")

            out = io.StringIO()
            err = io.StringIO()
            with (
                mock.patch.object(sct, "triage_cpu", side_effect=[rep1, rep2]),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = sct.main(["--json", "--watch", "2", "--verbose", "--append-log", str(cli_log)])
            self.assertEqual(rc, 0)
            self.assertIn(f"append_log={cli_log}", err.getvalue())
            logged_lines = cli_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(logged_lines), 2)
            self.assertEqual(json.loads(logged_lines[0])["timestamp"], rep1["timestamp"])
            self.assertEqual(json.loads(logged_lines[1])["timestamp"], rep2["timestamp"])

    def test_append_log_oserror_returns_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            blocker = Path(td) / "not_a_dir"
            blocker.write_text("file", encoding="utf-8")
            bad_log = blocker / "cpu.jsonl"
            fake_rep = self._fake_report()
            out = io.StringIO()
            err = io.StringIO()
            with (
                mock.patch.object(sct, "triage_cpu", return_value=fake_rep),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = sct.main(["--json", "--append-log", str(bad_log)])
            self.assertEqual(rc, 1)
            self.assertIn("error:", err.getvalue())


class TestReapedChildAccountingAndForkStorm(unittest.TestCase):
    @staticmethod
    def _write_proc_sys(
        proc_root: Path,
        cpu_stat_line: str,
        procs: list[dict[str, object]],
    ) -> None:
        proc_root.mkdir(parents=True, exist_ok=True)
        (proc_root / "stat").write_text(cpu_stat_line + "\n", encoding="utf-8")
        (proc_root / "loadavg").write_text("4.00 3.00 2.00 2/100 9000999\n", encoding="utf-8")
        (proc_root / "uptime").write_text("10000.00 50000.00\n", encoding="utf-8")
        (proc_root / "mounts").write_text("/dev/nvme0n1p1 / ext4 rw 0 0\n", encoding="utf-8")
        (proc_root / "diskstats").write_text("", encoding="utf-8")
        (proc_root / "meminfo").write_text(
            "MemTotal: 67108864 kB\nMemAvailable: 33554432 kB\nMemFree: 16777216 kB\n"
            "Dirty: 1024 kB\nWriteback: 0 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
            encoding="utf-8",
        )
        # Clear any old proc dirs so exited processes disappear cleanly
        for existing in list(proc_root.iterdir()):
            if existing.is_dir() and existing.name.isdigit():
                for sub in existing.rglob("*"):
                    if sub.is_symlink() or sub.is_file():
                        sub.unlink()
                for sub in sorted(existing.rglob("*"), reverse=True):
                    if sub.is_dir():
                        sub.rmdir()
                existing.rmdir()

        for p in procs:
            pid = int(p["pid"])  # type: ignore[arg-type]
            pdir = proc_root / str(pid)
            pdir.mkdir(parents=True, exist_ok=True)
            comm = str(p["comm"])
            state = str(p.get("state", "S"))
            ppid = int(p.get("ppid", 1))  # type: ignore[arg-type]
            utime = int(p.get("utime", 0))  # type: ignore[arg-type]
            stime = int(p.get("stime", 0))  # type: ignore[arg-type]
            cutime = int(p.get("cutime", 0))  # type: ignore[arg-type]
            cstime = int(p.get("cstime", 0))  # type: ignore[arg-type]
            starttime = int(p.get("starttime", 900000))  # type: ignore[arg-type]
            fields = (
                f"{state} {ppid} 0 0 0 -1 0 0 0 0 0 "
                f"{utime} {stime} {cutime} {cstime} 20 0 1 0 {starttime} 0 0"
            )
            (pdir / "stat").write_text(f"{pid} ({comm}) {fields}\n", encoding="utf-8")
            argv = p.get("argv", [comm])
            raw_cmd = "\x00".join(str(a) for a in argv) + "\x00"  # type: ignore[attr-defined]
            (pdir / "cmdline").write_bytes(raw_cmd.encode("utf-8"))
            (pdir / "statm").write_text("1000 500 100 1 0 100 0\n", encoding="utf-8")
            (pdir / "oom_score").write_text("50\n", encoding="utf-8")
            (pdir / "io").write_text("read_bytes: 0\nwrite_bytes: 0\nwchar: 0\n", encoding="utf-8")
            fddir = pdir / "fd"
            fddir.mkdir(exist_ok=True)
            for fd in ("0", "1", "2"):
                os.symlink(f"pipe:[{pid}{fd}]", fddir / fd)

    def _run_synthetic_triage(
        self,
        t0_cpu: str,
        t1_cpu: str,
        t0_procs: list[dict[str, object]],
        t1_procs: list[dict[str, object]],
        cpus: int = 16,
        min_cpu: float = 5.0,
    ) -> dict[str, object]:
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td) / "proc"
            self._write_proc_sys(proc_root, t0_cpu, t0_procs)

            def fake_sleep(_sec: float) -> None:
                self._write_proc_sys(proc_root, t1_cpu, t1_procs)

            with (
                mock.patch.object(sct, "CPU_COUNT", cpus),
                mock.patch.object(sct, "CLK_TCK", 100),
                mock.patch.object(sct.time, "monotonic", side_effect=[100.0, 102.0]),
                mock.patch.object(sct.time, "sleep", side_effect=fake_sleep),
                mock.patch.object(sct, "read_gpu_busy", return_value=[]),
                mock.patch.object(sct, "read_cpu_temps", return_value={"source": None, "temp_c": None, "sensors": []}),
                mock.patch.object(sct, "read_nvme_max_temp", return_value=None),
            ):
                return sct.triage_cpu(interval=2.0, top_n=10, min_cpu=min_cpu, allow_file_stat=False, proc_root=str(proc_root))

    def test_reaped_long_lived_child_and_systemd_not_blamed(self) -> None:
        # Parent 9000100 had long-lived child 9000101 (5000 pre-window ticks) that exited in [t0, t1]
        # after only 2 ticks in-window. PID 1 and systemd --user also reap unrelated orphans.
        t0_procs: list[dict[str, object]] = [
            {"pid": 1, "ppid": 0, "comm": "systemd", "argv": ["/sbin/init"], "utime": 100, "stime": 100, "cutime": 10, "cstime": 10, "starttime": 1},
            {"pid": 9000050, "ppid": 1, "comm": "systemd", "argv": ["/lib/systemd/systemd", "--user"], "utime": 10, "stime": 10, "cutime": 0, "cstime": 0, "starttime": 100},
            {"pid": 9000100, "ppid": 1, "comm": "bash", "argv": ["bash", "driver.sh"], "utime": 20, "stime": 5, "cutime": 0, "cstime": 0, "starttime": 500},
            {"pid": 9000101, "ppid": 9000100, "comm": "worker", "argv": ["worker"], "utime": 4000, "stime": 1000, "cutime": 0, "cstime": 0, "starttime": 600},
        ]
        t1_procs: list[dict[str, object]] = [
            {"pid": 1, "ppid": 0, "comm": "systemd", "argv": ["/sbin/init"], "utime": 100, "stime": 100, "cutime": 99999, "cstime": 99999, "starttime": 1},
            {"pid": 9000050, "ppid": 1, "comm": "systemd", "argv": ["/lib/systemd/systemd", "--user"], "utime": 10, "stime": 10, "cutime": 50000, "cstime": 50000, "starttime": 100},
            # bash reaped 9000101: cutime jumped by 4002 (4000 pre + 2 in-window), cstime by 1000
            {"pid": 9000100, "ppid": 1, "comm": "bash", "argv": ["bash", "driver.sh"], "utime": 20, "stime": 5, "cutime": 4002, "cstime": 1000, "starttime": 500},
        ]
        rep = self._run_synthetic_triage(
            t0_cpu="cpu  0 0 0 0 0 0 0 0 0 0",
            t1_cpu="cpu  10 0 10 3180 0 0 0 0 0 0",
            t0_procs=t0_procs,
            t1_procs=t1_procs,
        )
        # Neither PID 1, systemd --user, nor bash (only 1% in-window) should appear as high-CPU groups
        self.assertEqual(rep["workloads"], [])
        self.assertEqual(rep["reaped_child_cpu_pct"], 0.0)

    def test_short_lived_fork_storm_aggregates_past_min_cpu_and_flags_suspicious(self) -> None:
        # 12 orphaned sh -c loops each using only ~1.0% self + ~29.0% reaped short-lived child CPU (30% total? wait: test < 5% per-PID too!)
        # Give each PID 0.5% self (1 tick) + 2.5% reaped child (5 ticks: 1 cu, 4 cs) = 3.0% per PID (< min_cpu=5.0),
        # so 12 PIDs aggregate to 36.0% total (child=30.0% >= 25.0%, sys_ratio=48/72=0.80 >= 0.60).
        t0_procs: list[dict[str, object]] = [
            {"pid": 1, "ppid": 0, "comm": "systemd", "argv": ["/sbin/init"], "starttime": 1},
        ]
        t1_procs: list[dict[str, object]] = [
            {"pid": 1, "ppid": 0, "comm": "systemd", "argv": ["/sbin/init"], "starttime": 1},
        ]
        for idx in range(12):
            pid = 9001000 + idx
            argv = ["sh", "-c", f'trap "touch /tmp/bt-quit-ctl-{3899375 + idx}-{1796381200 + idx}/signaled" EXIT; while true; do sleep 0; done']
            t0_procs.append({"pid": pid, "ppid": 1, "comm": "sh", "argv": argv, "utime": 10, "stime": 20, "cutime": 100, "cstime": 400, "starttime": 1000})
            # In 2s window (200 ticks/core): +1 stime (self=0.5%), +1 cutime +4 cstime (child=2.5%) => 3.0% effective (<5% min_cpu!)
            t1_procs.append({"pid": pid, "ppid": 1, "comm": "sh", "argv": argv, "utime": 10, "stime": 21, "cutime": 101, "cstime": 404, "starttime": 1000})

        # Add a single unrelated low-CPU shell at 1.0% (2 ticks) to verify group-level min_cpu drops singletons
        t0_procs.append({"pid": 9002000, "ppid": 1, "comm": "sh", "argv": ["sh", "-c", "echo lonely_worker"], "utime": 0, "stime": 0, "starttime": 1000})
        t1_procs.append({"pid": 9002000, "ppid": 1, "comm": "sh", "argv": ["sh", "-c", "echo lonely_worker"], "utime": 2, "stime": 0, "starttime": 1000})

        # Host busy: 40% sy + 10% us across 16 cores => 800.0% host busy => unaccounted = 764.0% (>= 200 and >= 0.5*800)
        rep = self._run_synthetic_triage(
            t0_cpu="cpu  0 0 0 0 0 0 0 0 0 0",
            t1_cpu="cpu  320 0 1280 1600 0 0 0 0 0 0",
            t0_procs=t0_procs,
            t1_procs=t1_procs,
            cpus=16,
            min_cpu=5.0,
        )
        workloads = rep["workloads"]  # type: ignore[assignment]
        self.assertEqual(len(workloads), 1)
        g = workloads[0]
        self.assertEqual(g["count"], 12)
        self.assertEqual(g["orphan_count"], 12)
        self.assertAlmostEqual(g["self_cpu_pct_total"], 6.0, places=1)
        self.assertAlmostEqual(g["child_cpu_pct_total"], 30.0, places=1)
        self.assertAlmostEqual(g["cpu_pct_total"], 36.0, places=1)
        self.assertEqual(g["productivity"], "SUSPICIOUS")
        self.assertTrue(g["is_issue"])
        self.assertIn("fork/exec storm:", g["evidence"])
        self.assertAlmostEqual(rep["reaped_child_cpu_pct"], 30.0, places=1)  # type: ignore[arg-type]
        self.assertAlmostEqual(rep["unaccounted_cpu_pct"], 764.0, places=1)  # type: ignore[arg-type]
        self.assertTrue(any("sys-systemd-watch" in s for s in rep["verdict"]["next_steps"]))  # type: ignore[index]

    def test_defensive_clamp_caps_reaped_child_ticks_at_max_ticks(self) -> None:
        # 2 cores * 100 Hz * 2.0s => max_ticks = 400. Simulate runaway cutime/cstime jump of 2000 ticks.
        t0_procs = [
            {"pid": 9003000, "ppid": 1, "comm": "sh", "argv": ["sh", "-c", "loop"], "utime": 0, "stime": 0, "cutime": 0, "cstime": 0, "starttime": 1000},
        ]
        t1_procs = [
            {"pid": 9003000, "ppid": 1, "comm": "sh", "argv": ["sh", "-c", "loop"], "utime": 0, "stime": 0, "cutime": 500, "cstime": 1500, "starttime": 1000},
        ]
        rep = self._run_synthetic_triage(
            t0_cpu="cpu  0 0 0 0 0 0 0 0 0 0",
            t1_cpu="cpu  100 0 300 0 0 0 0 0 0 0",
            t0_procs=t0_procs,
            t1_procs=t1_procs,
            cpus=2,
            min_cpu=5.0,
        )
        g = rep["workloads"][0]  # type: ignore[index]
        # 400 clamped ticks / 100 / 2.0s * 100% = 200.0%
        self.assertAlmostEqual(g["child_cpu_pct_total"], 200.0, places=1)
        self.assertAlmostEqual(g["sys_ratio"], 0.75, places=2)

    def test_append_jsonl_log_rotation_and_cli_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cpu.jsonl"
            for i in range(3):
                sct.append_jsonl_log(p, {"i": i, "pad": "x" * 40}, max_bytes=70, keep=2)
            self.assertTrue(p.is_file())
            self.assertTrue((Path(td) / "cpu.1.jsonl").is_file())
            self.assertTrue((Path(td) / "cpu.2.jsonl").is_file())
        self.assertEqual(sct.main(["--log-max-mib", "1"]), 1)
        self.assertEqual(sct.main(["--log-keep", "-1"]), 1)


if __name__ == "__main__":
    unittest.main()
