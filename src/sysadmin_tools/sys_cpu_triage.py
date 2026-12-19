#!/usr/bin/env python3
"""sys-cpu-triage: group active CPU consumers by workload and classify productivity.

Reads Linux /proc and /sys directly (no external ps/top/find subprocesses),
groups sibling workers (including xargs/parallel batches), inspects mount-safe
log/file growth, and formats a grouped triage report in text, Markdown, or JSON.

Examples:
  sys-cpu-triage
  sys-cpu-triage --markdown
  sys-cpu-triage --interval 3 --top 12 --min-cpu 2.0
  sys-cpu-triage --json | jq '.verdict'
  sys-cpu-triage --watch 3 --interval 2 --no-file-stat
  sys-cpu-triage --exit-on-issue --markdown
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import re
import signal
import stat
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

VERSION = "0.6.0"

SECTOR_BYTES = 512
CLK_TCK = os.sysconf(os.sysconf_names["SC_CLK_TCK"]) if hasattr(os, "sysconf") else 100
CPU_COUNT = os.cpu_count() or 1
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096

NON_LOCAL_FSTYPES = frozenset(
    {
        "fuse",
        "fuseblk",
        "fusectl",
        "nfs",
        "nfs4",
        "cifs",
        "smb3",
        "smbfs",
        "sshfs",
        "autofs",
        "davfs",
        "glusterfs",
        "ceph",
        "lustre",
        "9p",
        "virtiofs",
        "afs",
        "coda",
        "ncpfs",
        "gfs",
        "gfs2",
        "ocfs2",
    }
)

PSEUDO_PATH_PREFIXES = ("/proc", "/sys", "/dev", "/run", "socket:", "pipe:", "anon_inode:")

INTERPRETER_NAMES = frozenset(
    {"python", "python3", "node", "bun", "deno", "ruby", "perl", "php", "bash", "sh", "zsh"}
)

VALUE_FLAGS_WITH_ARG = frozenset(
    {
        "-W",
        "-X",
        "-r",
        "-I",
        "-O",
        "--require",
        "--import",
        "--loader",
        "--conditions",
        "--max-old-space-size",
        "--env-file",
        "--experimental-loader",
        "--check-leaks",
    }
)

CPU_HWMON_NAMES = ("k10temp", "coretemp", "zenpower", "cpu_thermal", "acpitz")

SKIP_PATH_DIRS = frozenset({".venv", "venv", "node_modules", ".bin", "bin", "dist", "src"})

XARGS_P_RE = re.compile(r"(?:^|\s)-P\s*(\d+)")
PARALLEL_J_RE = re.compile(r"(?:^|\s)(?:-j|--jobs)\s*(\d+)")
TASK_FILE_RE = re.compile(r"(?:cat\s+|<\s*)([^\s|;&\"']+)")
INLINE_ID_RE = re.compile(r"(?<=[-_/\s=])\d{4,}(?=[-_./\s\"';:]|$)")
INLINE_HEX_RE = re.compile(r"\b[0-9a-f]{12,}\b")


def read_text(path: str | Path) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def read_bytes(path: str | Path) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _read_sysfs_int(path: str | Path) -> int | None:
    txt = read_text(path)
    if txt is None:
        return None
    s = txt.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _natural_suffix_key(name: str, prefix: str) -> tuple[int, int | str, str]:
    suffix = name[len(prefix) :] if name.startswith(prefix) else name
    if suffix.isdigit():
        return (0, int(suffix), name)
    return (1, suffix, name)


def read_cpu_times(proc_root: str = "/proc") -> list[int]:
    txt = read_text(f"{proc_root}/stat")
    if not txt:
        return [0] * 10
    for line in txt.splitlines():
        if line.startswith("cpu "):
            parts = [int(x) for x in line.split()[1:11]]
            return parts + [0] * max(0, 10 - len(parts))
    return [0] * 10


def compute_cpu_pct(t0: list[int], t1: list[int]) -> dict[str, float]:
    deltas = [max(0, b - a) for a, b in zip(t0, t1)]
    total = sum(deltas)
    names = ("us", "ni", "sy", "id", "wa", "hi", "si", "st")
    if total <= 0:
        return {k: 0.0 for k in names}
    return {name: round(100.0 * deltas[i] / total, 1) for i, name in enumerate(names)}


def read_loadavg(proc_root: str = "/proc") -> dict[str, Any]:
    txt = read_text(f"{proc_root}/loadavg") or "0 0 0 0/0 0"
    parts = txt.split()
    run_tot = parts[3].split("/") if len(parts) > 3 and "/" in parts[3] else ["0", "0"]
    try:
        l1, l5, l15 = float(parts[0]), float(parts[1]), float(parts[2])
    except (IndexError, ValueError):
        l1 = l5 = l15 = 0.0
    try:
        rk, et = int(run_tot[0]), int(run_tot[1])
    except (IndexError, ValueError):
        rk = et = 0
    return {
        "load1": l1,
        "load5": l5,
        "load15": l15,
        "runnable_kernel": rk,
        "entities_total": et,
        "cpus": CPU_COUNT,
    }


def read_uptime_sec(proc_root: str = "/proc") -> float:
    txt = read_text(f"{proc_root}/uptime")
    if not txt:
        return 0.0
    try:
        return float(txt.split()[0])
    except ValueError:
        return 0.0


def read_psi(proc_root: str = "/proc") -> dict[str, dict[str, dict[str, float]]]:
    out: dict[str, dict[str, dict[str, float]]] = {}
    for kind in ("cpu", "io", "memory"):
        txt = read_text(f"{proc_root}/pressure/{kind}")
        if not txt:
            continue
        entry: dict[str, dict[str, float]] = {}
        for line in txt.splitlines():
            parts = line.split()
            if not parts:
                continue
            scope = parts[0]
            vals: dict[str, float] = {}
            for tok in parts[1:]:
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    try:
                        vals[k] = float(v)
                    except ValueError:
                        pass
            entry[scope] = vals
        out[kind] = entry
    return out


def read_meminfo(proc_root: str = "/proc") -> dict[str, float]:
    txt = read_text(f"{proc_root}/meminfo") or ""
    raw: dict[str, int] = {}
    for line in txt.splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        toks = rest.strip().split()
        if toks and toks[0].isdigit():
            raw[k] = int(toks[0])

    def kb(key: str) -> int:
        return raw.get(key, 0)

    def mib(key: str) -> float:
        return round(kb(key) / 1024.0, 1)

    def gib(key: str) -> float:
        return round(kb(key) / (1024.0 * 1024.0), 2)

    swap_total = kb("SwapTotal")
    swap_free = kb("SwapFree")
    return {
        "mem_total_gib": gib("MemTotal"),
        "mem_avail_gib": gib("MemAvailable"),
        "mem_free_gib": gib("MemFree"),
        "dirty_gib": gib("Dirty"),
        "dirty_mib": mib("Dirty"),
        "writeback_mib": mib("Writeback"),
        "swap_total_gib": round(swap_total / (1024.0 * 1024.0), 2),
        "swap_used_gib": round((swap_total - swap_free) / (1024.0 * 1024.0), 2),
        "swap_used_pct": round(100.0 * (swap_total - swap_free) / swap_total, 1) if swap_total > 0 else 0.0,
    }


def read_vmstat_swap(proc_root: str = "/proc") -> tuple[int, int]:
    txt = read_text(f"{proc_root}/vmstat") or ""
    pswpin = pswo = 0
    for line in txt.splitlines():
        if line.startswith("pswpin "):
            pswpin = int(line.split()[1])
        elif line.startswith("pswpout "):
            pswo = int(line.split()[1])
    return pswpin, pswo


def is_whole_physical_disk(name: str) -> bool:
    if name.startswith(("loop", "ram", "zram", "dm-", "sr", "fd")):
        return False
    if name.startswith("nvme"):
        return "p" not in name.split("n", 2)[-1]
    if name.startswith(("sd", "vd", "hd", "xvd")):
        return not name[-1].isdigit()
    if name.startswith("mmcblk"):
        return "p" not in name
    return False


def read_diskstats(proc_root: str = "/proc") -> dict[str, dict[str, int]]:
    txt = read_text(f"{proc_root}/diskstats") or ""
    stats: dict[str, dict[str, int]] = {}
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) < 14:
            continue
        name = parts[2]
        if not is_whole_physical_disk(name):
            continue
        stats[name] = {
            "r_ios": int(parts[3]),
            "r_sec": int(parts[5]),
            "r_ms": int(parts[6]),
            "w_ios": int(parts[7]),
            "w_sec": int(parts[9]),
            "w_ms": int(parts[10]),
            "in_flight": int(parts[11]),
            "io_ms": int(parts[12]),
            "weighted_ms": int(parts[13]),
        }
    return stats


def compute_disk_deltas(
    d0: dict[str, dict[str, int]],
    d1: dict[str, dict[str, int]],
    dt_sec: float,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if dt_sec <= 0:
        return rows
    for dev, s1 in sorted(d1.items()):
        s0 = d0.get(dev)
        if not s0:
            continue
        r_ios = max(0, s1["r_ios"] - s0["r_ios"])
        w_ios = max(0, s1["w_ios"] - s0["w_ios"])
        r_sec = max(0, s1["r_sec"] - s0["r_sec"])
        w_sec = max(0, s1["w_sec"] - s0["w_sec"])
        r_ms = max(0, s1["r_ms"] - s0["r_ms"])
        w_ms = max(0, s1["w_ms"] - s0["w_ms"])
        io_ms = max(0, s1["io_ms"] - s0["io_ms"])
        w_q_ms = max(0, s1["weighted_ms"] - s0["weighted_ms"])

        util_pct = min(100.0, round(100.0 * io_ms / (dt_sec * 1000.0), 1))
        aqu_sz = round(w_q_ms / (dt_sec * 1000.0), 2)
        r_mbs = round((r_sec * SECTOR_BYTES) / (1e6 * dt_sec), 2)
        w_mbs = round((w_sec * SECTOR_BYTES) / (1e6 * dt_sec), 2)
        r_await = round(r_ms / r_ios, 1) if r_ios > 0 else 0.0
        w_await = round(w_ms / w_ios, 1) if w_ios > 0 else 0.0

        rows.append(
            {
                "device": dev,
                "r_mbs": r_mbs,
                "w_mbs": w_mbs,
                "r_await_ms": r_await,
                "w_await_ms": w_await,
                "aqu_sz": aqu_sz,
                "in_flight": s1["in_flight"],
                "util_pct": util_pct,
            }
        )
    rows.sort(key=lambda r: (r["util_pct"], r["aqu_sz"], r["w_mbs"] + r["r_mbs"]), reverse=True)
    return rows


def read_gpu_busy(drm_root: str = "/sys/class/drm") -> list[dict[str, Any]]:
    gpus: list[dict[str, Any]] = []
    drm = Path(drm_root)
    if not drm.exists():
        return gpus
    for card in sorted(drm.glob("card[0-9]*"), key=lambda p: _natural_suffix_key(p.name, "card")):
        if "-" in card.name:
            continue
        busy_txt = read_text(card / "device" / "gpu_busy_percent")
        if busy_txt is None:
            continue
        try:
            busy = int(busy_txt.strip())
        except ValueError:
            continue
        gpus.append({"card": card.name, "busy_pct": busy})
    return gpus


def read_nvme_max_temp(sys_nvme_root: str = "/sys/class/nvme") -> float | None:
    root = Path(sys_nvme_root)
    if not root.exists():
        return None
    max_temp: float | None = None
    try:
        ctrls = [p for p in root.iterdir() if p.name.startswith("nvme") and "n" not in p.name[4:] and p.is_dir()]
    except OSError:
        return None
    for ctrl in ctrls:
        try:
            hwmons = [p for p in ctrl.iterdir() if p.name.startswith("hwmon") and p.is_dir()]
        except OSError:
            continue
        for hw in hwmons:
            raw = _read_sysfs_int(hw / "temp1_input")
            if raw is None:
                continue
            tc = round(raw / 1000.0, 1)
            if max_temp is None or tc > max_temp:
                max_temp = tc
    return max_temp


def read_cpu_temps(
    hwmon_root: str = "/sys/class/hwmon",
    thermal_root: str = "/sys/class/thermal",
) -> dict[str, Any]:
    """Read CPU package/die temperatures from /sys/class/hwmon, falling back to thermal_zone*."""
    root = Path(hwmon_root)
    sensors: list[dict[str, Any]] = []
    if root.exists():
        try:
            hw_dirs = sorted(
                (p for p in root.iterdir() if p.name.startswith("hwmon") and p.is_dir()),
                key=lambda p: _natural_suffix_key(p.name, "hwmon"),
            )
        except OSError:
            hw_dirs = []
        for hw in hw_dirs:
            name = (read_text(hw / "name") or "").strip()
            if name not in CPU_HWMON_NAMES:
                continue
            try:
                files = [p.name for p in hw.iterdir()]
            except OSError:
                continue
            indices: list[int] = []
            for fname in files:
                if fname.startswith("temp") and fname.endswith("_input"):
                    mid = fname[4:-6]
                    if mid.isdigit():
                        indices.append(int(mid))
            for idx in sorted(set(indices)):
                raw = _read_sysfs_int(hw / f"temp{idx}_input")
                if raw is None:
                    continue
                label = (read_text(hw / f"temp{idx}_label") or "").strip() or f"temp{idx}"
                sensors.append(
                    {
                        "source": name,
                        "label": label,
                        "temp_c": round(raw / 1000.0, 1),
                    }
                )

    if sensors:
        preferred = next(
            (
                s
                for s in sensors
                if s["label"].lower() in ("tctl", "tdie", "package id 0", "cpu")
            ),
            None,
        )
        primary = preferred or max(sensors, key=lambda s: s["temp_c"])
        return {
            "source": primary["source"],
            "temp_c": primary["temp_c"],
            "sensors": sensors[:8],
        }

    troot = Path(thermal_root)
    if troot.exists():
        try:
            zones = sorted(
                (p for p in troot.iterdir() if p.name.startswith("thermal_zone") and p.is_dir()),
                key=lambda p: _natural_suffix_key(p.name, "thermal_zone"),
            )
        except OSError:
            zones = []
        tz_rows: list[dict[str, Any]] = []
        for z in zones:
            raw = _read_sysfs_int(z / "temp")
            if raw is None:
                continue
            ztype = (read_text(z / "type") or "").strip() or z.name
            tz_rows.append({"source": ztype, "label": z.name, "temp_c": round(raw / 1000.0, 1)})
        if tz_rows:
            pref = next(
                (r for r in tz_rows if any(k in r["source"].lower() for k in ("x86_pkg", "k10temp", "cpu", "acpitz"))),
                tz_rows[0],
            )
            return {
                "source": pref["source"],
                "temp_c": pref["temp_c"],
                "sensors": tz_rows[:8],
            }

    return {"source": None, "temp_c": None, "sensors": []}


def is_safe_statvfs_fstype(fstype: str) -> bool:
    ft = fstype.lower()
    if ft in NON_LOCAL_FSTYPES or ft.startswith("fuse."):
        return False
    return True


def read_local_mounts(mounts_txt: str | None = None, proc_root: str = "/proc") -> dict[str, str]:
    """Return mapping of mountpoint -> fstype from /proc/mounts."""
    txt = (read_text(f"{proc_root}/mounts") or "") if mounts_txt is None else mounts_txt
    mounts: dict[str, str] = {}
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mnt = parts[1].replace("\\040", " ")
        mounts[mnt] = parts[2]
    return mounts


def resolve_mount_for_path(path: str, mount_points: list[str]) -> str | None:
    if not path.startswith("/"):
        return None
    if path.endswith(" (deleted)"):
        return None
    for prefix in PSEUDO_PATH_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return None
    best: str | None = None
    best_len = -1
    for mnt in mount_points:
        if mnt == "/":
            matched = True
        else:
            norm = mnt.rstrip("/")
            matched = path == norm or path.startswith(norm + "/")
        if matched and len(mnt) > best_len:
            best = mnt
            best_len = len(mnt)
    return best


def is_safe_local_path(path: str, mount_fstypes: dict[str, str]) -> bool:
    """Return True only when path resolves to a local filesystem (never FUSE/NFS/CIFS/pseudo)."""
    if not path or not path.startswith("/") or path.endswith(" (deleted)"):
        return False
    for prefix in PSEUDO_PATH_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return False
    if not mount_fstypes:
        return True
    mnt = resolve_mount_for_path(path, list(mount_fstypes.keys()))
    if mnt is None:
        return False
    fstype = mount_fstypes.get(mnt, "")
    return is_safe_statvfs_fstype(fstype)


def parse_proc_stat_full(stat_txt: str) -> tuple[str, str, int, int, int, int, int, int] | None:
    """Return (comm, state, ppid, utime, stime, cutime, cstime, starttime) from /proc/<pid>/stat."""
    lp = stat_txt.find("(")
    rp = stat_txt.rfind(")")
    if lp == -1 or rp == -1 or rp <= lp:
        return None
    comm = stat_txt[lp + 1 : rp]
    fields = stat_txt[rp + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        state = fields[0]
        ppid = int(fields[1])
        utime = int(fields[11])
        stime = int(fields[12])
        cutime = int(fields[13])
        cstime = int(fields[14])
        starttime = int(fields[19])
        return comm, state, ppid, utime, stime, cutime, cstime, starttime
    except ValueError:
        return None


def parse_proc_stat(stat_txt: str) -> tuple[str, str, int, int, int, int] | None:
    """Return (comm, state, ppid, utime, stime, starttime) from /proc/<pid>/stat."""
    parsed = parse_proc_stat_full(stat_txt)
    if parsed is None:
        return None
    comm, state, ppid, utime, stime, _cutime, _cstime, starttime = parsed
    return comm, state, ppid, utime, stime, starttime


def _is_interpreter_name(name: str) -> bool:
    base = name.lower()
    if base in INTERPRETER_NAMES:
        return True
    if base.startswith("python3.") or base.startswith("python2."):
        return True
    return False


def short_script_label(path: str) -> str:
    """Trim absolute/deep script paths into a concise 2-3 component label."""
    s = path.strip()
    if not s:
        return s
    if not s.startswith("/"):
        while s.startswith("./"):
            s = s[2:]
        return s
    parts = [p for p in s.split("/") if p]
    if len(parts) <= 3:
        return "/".join(parts)
    filtered = [p for p in parts if p not in SKIP_PATH_DIRS]
    tail = filtered[-3:] if len(filtered) >= 3 else parts[-3:]
    return "/".join(tail)


def normalize_workload_key(argv: list[str], comm: str) -> str:
    """Normalize a process argv + comm into a stable workload group key."""
    if not argv:
        return f"[{comm}]" if comm else "[unknown]"
    prog_base = os.path.basename(argv[0]) or comm
    if _is_interpreter_name(prog_base):
        interp = "python3" if prog_base.startswith("python") else prog_base
        i = 1
        while i < len(argv):
            tok = argv[i]
            if not tok:
                i += 1
                continue
            if tok == "--":
                i += 1
                if i < len(argv):
                    return short_script_label(argv[i])
                break
            if tok == "-m" and i + 1 < len(argv):
                return f"{interp} -m {argv[i + 1]}"
            if tok in ("-c", "-e") and i + 1 < len(argv):
                snippet = " ".join(argv[i + 1].split())
                snippet = INLINE_ID_RE.sub("<id>", snippet)
                snippet = INLINE_HEX_RE.sub("<hex>", snippet)
                if len(snippet) > 40:
                    snippet = snippet[:37] + "..."
                return f"{interp} {tok} {snippet}"
            if tok in VALUE_FLAGS_WITH_ARG:
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            return short_script_label(tok)
        return interp
    if " " in argv[0] and len(argv[0]) > 48:
        toks = argv[0].split()
        type_flag = next((t for t in toks if t.startswith("--type=")), None)
        if type_flag:
            exe_base = os.path.basename(toks[0]) or comm
            return f"{exe_base} ({type_flag})"
    if " " in prog_base and len(prog_base) > 48:
        toks = prog_base.split()
        type_flag = next((t for t in toks if t.startswith("--type=")), None)
        if type_flag:
            return f"{toks[0]} ({type_flag})"
        return prog_base[:45] + "..."
    return prog_base


@dataclasses.dataclass
class ProcSnap:
    pid: int
    ppid: int
    comm: str
    state: str
    utime: int
    stime: int
    cpu_ticks: int
    starttime: int
    argv: list[str]
    cmdline: str
    workload_key: str
    read_bytes: int | None
    write_bytes: int | None
    wchar: int | None
    rss_mib: float
    oom_score: int | None
    d_threads: dict[str, int]
    r_threads: int
    total_threads: int
    fd_sizes: dict[str, int]
    cutime: int = 0
    cstime: int = 0


def _read_fd_output_sizes(
    pdir: str,
    mount_fstypes: dict[str, str],
) -> dict[str, int]:
    out: dict[str, int] = {}
    for fd_num in ("1", "2"):
        try:
            target = os.readlink(f"{pdir}/fd/{fd_num}")
        except OSError:
            continue
        if target in out or not is_safe_local_path(target, mount_fstypes):
            continue
        try:
            st = os.stat(target)
            if stat.S_ISREG(st.st_mode):
                out[target] = st.st_size
        except OSError:
            continue
    return out


def snapshot_procs(
    inspect_threads: bool = True,
    include_self: bool = False,
    allow_file_stat: bool = True,
    record_r_fd_sizes: bool = False,
    mount_fstypes: dict[str, str] | None = None,
    proc_root: str = "/proc",
) -> dict[int, ProcSnap]:
    snaps: dict[int, ProcSnap] = {}
    my_pid = os.getpid()
    mnt_map = mount_fstypes if mount_fstypes is not None else {}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return snaps

    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if not include_self and pid == my_pid:
            continue
        pdir = f"{proc_root}/{pid}"
        st_txt = read_text(f"{pdir}/stat")
        if not st_txt:
            continue
        parsed = parse_proc_stat_full(st_txt)
        if not parsed:
            continue
        comm, state, ppid, utime, stime, cutime, cstime, starttime = parsed

        raw_cmd = read_bytes(f"{pdir}/cmdline")
        if raw_cmd:
            argv = [part.decode("utf-8", errors="replace") for part in raw_cmd.split(b"\x00") if part]
            cmdline = " ".join(argv).strip()
        else:
            argv = []
            cmdline = f"[{comm}]"

        wkey = normalize_workload_key(argv, comm)

        rss_mib = 0.0
        statm = read_text(f"{pdir}/statm")
        if statm:
            parts = statm.split()
            if len(parts) >= 2 and parts[1].isdigit():
                rss_mib = round(int(parts[1]) * PAGE_SIZE / (1024.0 * 1024.0), 1)

        oom_score = _read_sysfs_int(f"{pdir}/oom_score")

        rb = wb = wc = None
        io_txt = read_text(f"{pdir}/io")
        if io_txt:
            vals: dict[str, int] = {}
            for line in io_txt.splitlines():
                if ": " in line:
                    k, v = line.split(": ", 1)
                    if v.isdigit():
                        vals[k] = int(v)
            rb = vals.get("read_bytes")
            wb = vals.get("write_bytes")
            wc = vals.get("wchar")

        d_threads: dict[str, int] = {}
        r_threads = 0
        total_threads = 0
        if inspect_threads:
            try:
                tids = os.listdir(f"{pdir}/task")
            except OSError:
                tids = []
            for tid in tids:
                tst = read_text(f"{pdir}/task/{tid}/stat")
                if not tst:
                    continue
                rp = tst.rfind(")")
                if rp == -1 or rp + 2 >= len(tst):
                    continue
                total_threads += 1
                tstate = tst[rp + 2]
                if tstate == "D":
                    wchan = (read_text(f"{pdir}/task/{tid}/wchan") or "-").strip() or "-"
                    d_threads[wchan] = d_threads.get(wchan, 0) + 1
                elif tstate == "R":
                    r_threads += 1

        fd_sizes: dict[str, int] = {}
        if allow_file_stat and record_r_fd_sizes and state == "R":
            fd_sizes = _read_fd_output_sizes(pdir, mnt_map)

        snaps[pid] = ProcSnap(
            pid=pid,
            ppid=ppid,
            comm=comm,
            state=state,
            utime=utime,
            stime=stime,
            cpu_ticks=utime + stime,
            starttime=starttime,
            argv=argv,
            cmdline=cmdline,
            workload_key=wkey,
            read_bytes=rb,
            write_bytes=wb,
            wchar=wc,
            rss_mib=rss_mib,
            oom_score=oom_score,
            d_threads=d_threads,
            r_threads=r_threads,
            total_threads=total_threads or 1,
            fd_sizes=fd_sizes,
            cutime=cutime,
            cstime=cstime,
        )
    return snaps


def format_elapsed(seconds: float) -> str:
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hrs, rem = divmod(rem, 3600)
    mins, s = divmod(rem, 60)
    if days > 0:
        return f"{days}d{hrs:02d}h{mins:02d}m"
    if hrs > 0:
        return f"{hrs}h{mins:02d}m{s:02d}s"
    return f"{mins:02d}m{s:02d}s"


def detect_launcher(pid: int, snaps: dict[int, ProcSnap], max_hops: int = 6) -> dict[str, Any]:
    """Walk ppid up to max_hops to detect batch/agent launchers and xargs task files."""
    cur = snaps[pid].ppid if pid in snaps else 0
    seen: set[int] = {pid}
    batch_key: str | None = None
    batch_label: str | None = None
    parent_agent: str | None = None
    xargs_task_file: str | None = None
    parallelism: int | None = None

    hops = 0
    while cur in snaps and cur not in seen and hops < max_hops:
        seen.add(cur)
        hops += 1
        p = snaps[cur]
        base = os.path.basename(p.argv[0]) if p.argv else p.comm
        cmd = p.cmdline

        if base == "xargs" and batch_key is None:
            m = XARGS_P_RE.search(cmd)
            p_num = int(m.group(1)) if m else None
            parallelism = p_num
            batch_label = f"xargs -P {p_num}" if p_num is not None else "xargs"
            batch_key = f"xargs:{p.pid}"
        elif base == "parallel" and batch_key is None:
            m = PARALLEL_J_RE.search(cmd)
            p_num = int(m.group(1)) if m else None
            parallelism = p_num
            batch_label = f"parallel -j {p_num}" if p_num is not None else "parallel"
            batch_key = f"parallel:{p.pid}"
        elif base in ("make", "ninja", "cargo", "pytest") and batch_key is None:
            m = PARALLEL_J_RE.search(cmd) if base == "make" else None
            p_num = int(m.group(1)) if m else None
            if p_num is not None:
                parallelism = p_num
                batch_label = f"{base} -j {p_num}"
            else:
                batch_label = base
            batch_key = f"{base}:{p.pid}"

        if batch_key is not None and xargs_task_file is None and "xargs" in cmd:
            tm = TASK_FILE_RE.search(cmd)
            if tm:
                xargs_task_file = tm.group(1)

        if parent_agent is None and (base in ("cursor-agent", "claude") or "cursor-agent" in cmd):
            parent_agent = f"{base}:{p.pid}"

        if p.ppid <= 1:
            break
        cur = p.ppid

    return {
        "batch_key": batch_key,
        "batch_label": batch_label,
        "parent_agent": parent_agent,
        "xargs_task_file": xargs_task_file,
        "parallelism": parallelism,
    }


def _read_tail_nonempty_line(path: str, max_bytes: int = 1024, max_chars: int = 48) -> str | None:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size <= 0:
                return None
            read_len = min(size, max_bytes)
            f.seek(size - read_len, os.SEEK_SET)
            chunk = f.read(read_len)
    except OSError:
        return None
    text = chunk.decode("utf-8", errors="replace")
    for raw in reversed(text.splitlines()):
        cleaned = " ".join(raw.split())
        if cleaned:
            if len(cleaned) > max_chars:
                return cleaned[: max_chars - 3] + "..."
            return cleaned
    return None


def _count_nonempty_lines(path: str, max_size_bytes: int = 5 * 1024 * 1024) -> int | None:
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_size_bytes:
            return None
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return None


def inspect_group_evidence(
    members: list[dict[str, Any]],
    launcher: dict[str, Any],
    mount_fstypes: dict[str, str],
    allow_file_stat: bool = True,
    now_epoch: float | None = None,
    proc_root: str = "/proc",
) -> dict[str, Any]:
    """Inspect fd/0,1,2 and local output files for up to 16 members of a workload group."""
    now = now_epoch if now_epoch is not None else time.time()
    has_tty = False
    fd_kinds_checked = 0
    socket_or_pipe_fds = 0
    regular_files: dict[str, dict[str, Any]] = {}
    grew_in_window = 0

    for m in members[:16]:
        pid = m["pid"]
        t0_sizes: dict[str, int] = m.get("fd_sizes_t0") or {}
        for fd_num in ("0", "1", "2"):
            try:
                target = os.readlink(f"{proc_root}/{pid}/fd/{fd_num}")
            except OSError:
                continue
            fd_kinds_checked += 1
            if target.startswith(("/dev/pts/", "/dev/tty")):
                has_tty = True
                continue
            if target.startswith(("socket:", "pipe:")):
                socket_or_pipe_fds += 1
                continue
            if fd_num in ("1", "2") and allow_file_stat and is_safe_local_path(target, mount_fstypes):
                if target not in regular_files:
                    try:
                        st = os.stat(target)
                        if stat.S_ISREG(st.st_mode):
                            age_sec = max(0.0, now - st.st_mtime)
                            grew = target in t0_sizes and st.st_size > t0_sizes[target]
                            if grew:
                                grew_in_window += 1
                            regular_files[target] = {
                                "path": target,
                                "size": st.st_size,
                                "mtime": st.st_mtime,
                                "age_sec": age_sec,
                                "grew": grew,
                            }
                    except OSError:
                        pass

    all_sockets_or_pipes = fd_kinds_checked > 0 and not has_tty and not regular_files and socket_or_pipe_fds > 0
    recently_modified_60s = sum(1 for f in regular_files.values() if f["age_sec"] <= 60.0)
    recently_modified_600s = sum(1 for f in regular_files.values() if f["age_sec"] <= 600.0)

    newest_file = max(regular_files.values(), key=lambda f: f["mtime"], default=None)
    sample_log_tail: str | None = None
    newest_log_name: str | None = None
    newest_log_age_sec: float | None = None
    if newest_file is not None:
        newest_log_name = os.path.basename(newest_file["path"])
        newest_log_age_sec = round(newest_file["age_sec"], 1)
        sample_log_tail = _read_tail_nonempty_line(newest_file["path"])

    log_dir_files = 0
    log_dir_recent_60s = 0
    if allow_file_stat and len(regular_files) >= 1 and newest_file is not None:
        parent_dir = os.path.dirname(newest_file["path"])
        if is_safe_local_path(parent_dir, mount_fstypes):
            try:
                with os.scandir(parent_dir) as it:
                    for idx, entry in enumerate(it):
                        if idx >= 2000:
                            break
                        try:
                            if entry.is_file(follow_symlinks=False):
                                log_dir_files += 1
                                st = entry.stat(follow_symlinks=False)
                                if (now - st.st_mtime) <= 60.0:
                                    log_dir_recent_60s += 1
                        except OSError:
                            continue
            except OSError:
                pass

    xargs_task_total: int | None = None
    task_file = launcher.get("xargs_task_file")
    if allow_file_stat and task_file and is_safe_local_path(task_file, mount_fstypes):
        xargs_task_total = _count_nonempty_lines(task_file)

    return {
        "has_tty": has_tty,
        "all_sockets_or_pipes": all_sockets_or_pipes,
        "regular_log_files": len(regular_files),
        "grew_in_window": grew_in_window,
        "recently_modified_60s": recently_modified_60s,
        "recently_modified_600s": recently_modified_600s,
        "newest_log_name": newest_log_name,
        "newest_log_age_sec": newest_log_age_sec,
        "sample_log_tail": sample_log_tail,
        "log_dir_files": log_dir_files,
        "log_dir_recent_60s": log_dir_recent_60s,
        "xargs_task_total": xargs_task_total,
    }


def classify_workload_group(
    group: dict[str, Any],
    sys_ctx: dict[str, Any],
) -> tuple[str, bool, str]:
    """Classify a workload group into (status, is_issue, evidence_summary)."""
    count = group["count"]
    d_threads = group["d_threads_total"]
    io_mbs = group["io_total_mbs"]
    wchar_mbs = group["wchar_mbs"]
    turnover_total = group["turnover"]["started"] + group["turnover"]["exited"]
    ev = group["evidence"]
    grew = ev["grew_in_window"]
    rec60 = ev["recently_modified_60s"]
    rec600 = ev["recently_modified_600s"]
    reg_logs = ev["regular_log_files"]
    sys_ratio = group["sys_ratio"]
    oldest_sec = group["oldest_elapsed_sec"]
    cpu_max = group["cpu_pct_max"]
    rss_max = group["rss_max_mib"]
    rss_delta_max = group["rss_max_abs_delta_mib"]
    oom_max = group["oom_score_max"]
    desc_total = group["descendant_count_total"]
    wchans = group.get("d_wchans") or {}

    max_disk_util = sys_ctx.get("max_disk_util", 0.0)
    dirty_gib = sys_ctx.get("dirty_gib", 0.0)
    sat_disk = max_disk_util >= 85.0 or dirty_gib >= 2.0

    # 1. STALLED: blocked in D-state with no progress
    if d_threads >= max(4, count) and io_mbs < 1.0 and turnover_total == 0:
        top_wchan = next(iter(wchans.keys()), "uninterruptible")
        return (
            "STALLED",
            True,
            f"{d_threads} D-state threads in {top_wchan} with {io_mbs:.2f} MB/s I/O and 0 turnover",
        )

    # 2. THRASHING: blocked in dirty writeback / saturated disk
    if (d_threads >= 4 or "balance_dirty_pages" in wchans) and sat_disk:
        return (
            "THRASHING",
            True,
            f"{d_threads} D-state threads (dirty={dirty_gib:.2f} GiB, disk_util={max_disk_util:.1f}%)",
        )

    # 2b. SUSPICIOUS fork/exec storm: short-lived child CPU with high sys ratio and no output
    child_cpu_total = float(group.get("child_cpu_pct_total", 0.0))
    orphan_count = int(group.get("orphan_count", 0))
    if (
        child_cpu_total >= 25.0
        and child_cpu_total >= 0.6 * group["cpu_pct_total"]
        and sys_ratio >= 0.60
        and io_mbs < 0.5
        and grew == 0
        and rec60 == 0
        and reg_logs == 0
        and not (ev["has_tty"] and desc_total > 0)
        and (oldest_sec >= 300 or orphan_count >= max(1, count // 2))
    ):
        return (
            "SUSPICIOUS",
            True,
            (
                f"fork/exec storm: {child_cpu_total:.0f}% CPU in short-lived children "
                f"({int(sys_ratio * 100)}% sys, {orphan_count}/{count} orphaned, "
                f"up {group['oldest_elapsed']}, 0 log/disk output)"
            ),
        )

    # Build concise positive evidence string for YES/LIKELY
    ev_parts: list[str] = []
    if ev.get("xargs_task_total") and ev.get("log_dir_files"):
        pct = min(100, round(100 * ev["log_dir_files"] / max(1, ev["xargs_task_total"])))
        ev_parts.append(f"{ev['log_dir_files']}/{ev['xargs_task_total']} tasks logged ({pct}%)")
    elif ev.get("log_dir_files") and ev["log_dir_files"] > reg_logs:
        ev_parts.append(f"{ev['log_dir_files']} logs in dir ({ev['log_dir_recent_60s']} <60s)")
    if turnover_total > 0:
        ev_parts.append(f"turnover +{group['turnover']['started']}/-{group['turnover']['exited']}")
    if grew > 0:
        ev_parts.append(f"{grew} log(s) grew in window")
    elif rec60 > 0:
        ev_parts.append(f"{rec60} log(s) updated <60s")
    elif rec600 > 0 and ev.get("newest_log_age_sec") is not None:
        ev_parts.append(f"last output {int(ev['newest_log_age_sec'])}s ago")
    if ev.get("sample_log_tail"):
        ev_parts.append(f"tail: {ev['sample_log_tail']}")

    # 3. YES: observed forward progress or active multi-worker compute batch
    is_active_batch = (
        count >= 2
        and sys_ratio < 0.5
        and d_threads == 0
        and (reg_logs > 0 or (oldest_sec < 3600 and not ev["has_tty"]))
    )
    if turnover_total > 0 or grew > 0 or rec60 > 0 or (io_mbs >= 0.5 and d_threads < 4) or is_active_batch:
        if not ev_parts:
            if io_mbs >= 0.5:
                ev_parts.append(f"active disk I/O {io_mbs:.2f} MB/s")
            else:
                ev_parts.append(f"{count} active workers computing ({group['cpu_pct_total']:.0f}% CPU, sys={int(sys_ratio * 100)}%)")
        return ("YES", False, "; ".join(ev_parts[:3]))

    # 4. SUSPICIOUS: long-running silent process with memory churn, spin loop, or syscall storm
    silent_long = (
        count <= 2
        and oldest_sec >= 600
        and cpu_max >= 35.0
        and io_mbs < 0.05
        and grew == 0
        and rec60 == 0
        and turnover_total == 0
        and not (ev["has_tty"] and desc_total > 0)
    )
    if silent_long:
        if rss_max >= 1024.0 and (rss_delta_max >= 10.0 or oom_max >= 500 or ev["all_sockets_or_pipes"]):
            return (
                "SUSPICIOUS",
                True,
                (
                    f"up {group['oldest_elapsed']}, 0.00 MB/s disk I/O, RSS={rss_max:.0f} MiB "
                    f"(delta {group['rss_max_signed_delta_mib']:+.1f} MiB, oom={oom_max}), socket/pipe only"
                ),
            )
        if cpu_max >= 90.0 and wchar_mbs < 0.1 and reg_logs == 0:
            return (
                "SUSPICIOUS",
                True,
                f"up {group['oldest_elapsed']}, {cpu_max:.1f}% CPU spin with 0 disk/log output",
            )
        if sys_ratio >= 0.65 and cpu_max >= 50.0:
            return (
                "SUSPICIOUS",
                True,
                f"up {group['oldest_elapsed']}, {int(sys_ratio * 100)}% kernel/syscall CPU at {cpu_max:.1f}% with 0 output",
            )

    # 5. LIKELY: active userspace work without red flags
    likely_parts: list[str] = []
    if ev["has_tty"] and desc_total > 0:
        likely_parts.append(f"interactive TTY session ({desc_total} child proc)")
    elif reg_logs > 0 and ev.get("newest_log_age_sec") is not None:
        likely_parts.append(f"{reg_logs} log file(s), last write {int(ev['newest_log_age_sec'])}s ago")
    else:
        likely_parts.append(f"userspace compute ({group['cpu_pct_total']:.1f}% CPU, sys={int(sys_ratio * 100)}%)")
    if ev.get("sample_log_tail"):
        likely_parts.append(f"tail: {ev['sample_log_tail']}")
    return ("LIKELY", False, "; ".join(likely_parts[:2]))


def classify_overall_verdict(
    cpu_pct: dict[str, float],
    load: dict[str, Any],
    psi: dict[str, Any],
    mem: dict[str, float],
    disks: list[dict[str, Any]],
    r_threads: int,
    d_threads: int,
    groups: list[dict[str, Any]],
    unaccounted_cpu_pct: float = 0.0,
) -> dict[str, Any]:
    busy_cpu = cpu_pct.get("us", 0.0) + cpu_pct.get("sy", 0.0) + cpu_pct.get("ni", 0.0)
    wa = cpu_pct.get("wa", 0.0)
    cpus = load.get("cpus", CPU_COUNT)
    cpu_some10 = psi.get("cpu", {}).get("some", {}).get("avg10", 0.0)
    io_some10 = psi.get("io", {}).get("some", {}).get("avg10", 0.0)
    mem_some10 = psi.get("memory", {}).get("some", {}).get("avg10", 0.0)

    max_disk_util = max((d["util_pct"] for d in disks), default=0.0)
    oversubscribed = r_threads > cpus or load.get("load1", 0.0) > (cpus * 1.25)

    if wa >= 20.0 or io_some10 >= 30.0 or max_disk_util >= 85.0 or d_threads >= 16:
        bottleneck = "IO_WAIT_SATURATION"
    elif mem_some10 >= 20.0 or mem.get("mem_avail_gib", 99.0) < 1.0:
        bottleneck = "MEMORY_PRESSURE"
    elif busy_cpu >= 70.0 or cpu_some10 >= 30.0:
        bottleneck = "CPU_COMPUTE_BOUND"
    else:
        bottleneck = "HEALTHY_IDLE"

    issue_groups = [g for g in groups if g["is_issue"]]
    sus_groups = [g for g in groups if g["productivity"] == "SUSPICIOUS"]
    thrash_groups = [g for g in groups if g["productivity"] in ("THRASHING", "STALLED")]
    prod_groups = [g for g in groups if g["productivity"] in ("YES", "LIKELY")]

    if thrash_groups:
        productivity = "THRASHING" if any(g["productivity"] == "THRASHING" for g in thrash_groups) else "STALLED"
    elif sus_groups and not prod_groups:
        productivity = "SUSPICIOUS_ACTIVITY"
    elif sus_groups and prod_groups:
        productivity = "PRODUCTIVE_WITH_ISSUES"
    elif bottleneck == "HEALTHY_IDLE" and (not groups or busy_cpu < 20.0):
        productivity = "HEALTHY_IDLE"
    else:
        productivity = "PRODUCTIVE_COMPUTE"

    is_issue = bool(issue_groups) or bottleneck in ("IO_WAIT_SATURATION", "MEMORY_PRESSURE")

    if productivity == "PRODUCTIVE_COMPUTE" and not oversubscribed:
        summary = f"Productive CPU compute ({busy_cpu:.1f}% busy, {r_threads} runnable on {cpus} cores)."
    elif productivity == "PRODUCTIVE_COMPUTE":
        summary = (
            f"Productive CPU compute ({busy_cpu:.1f}% busy) with core oversubscription "
            f"({r_threads} runnable on {cpus} cores, cpu PSI some10={cpu_some10:.1f}%)."
        )
    elif productivity == "PRODUCTIVE_WITH_ISSUES":
        sus_labels = ", ".join(g["workload"] for g in sus_groups[:2])
        summary = (
            f"Main load is productive CPU compute ({busy_cpu:.1f}% busy), "
            + ("with core oversubscription and " if oversubscribed else "with ")
            + f"{len(sus_groups)} suspicious workload(s) ({sus_labels})."
        )
    elif productivity == "SUSPICIOUS_ACTIVITY":
        summary = f"Suspicious CPU activity without forward progress ({', '.join(g['workload'] for g in sus_groups[:3])})."
    elif productivity in ("THRASHING", "STALLED"):
        summary = f"Workloads {productivity.lower()} ({d_threads} D-state threads, iowait={wa:.1f}%, disk_util={max_disk_util:.1f}%)."
    else:
        summary = f"System is healthy/idle ({busy_cpu:.1f}% busy, {r_threads} runnable on {cpus} cores)."

    next_steps: list[str] = []
    if oversubscribed:
        batch_parts = [
            f"{g['count']} ({g['workload']})"
            for g in prod_groups[:4]
            if g["count"] >= 2
        ]
        batch_desc = " + ".join(batch_parts) if batch_parts else f"{r_threads} runnable threads"
        next_steps.append(
            f"Oversubscription ({r_threads} runnable / load1={load['load1']:.2f} on {cpus} cores): "
            f"{batch_desc}; cpu PSI some10={cpu_some10:.1f}%, disk/RAM thrashing=none."
        )
    for g in sus_groups[:3]:
        pids = ", ".join(str(p) for p in g["pids"][:4])
        next_steps.append(
            f"Suspicious workload `{g['workload']}` (PID {pids}): {g['evidence']} — inspect or terminate if unintended."
        )
    for g in thrash_groups[:3]:
        pids = ", ".join(str(p) for p in g["pids"][:4])
        next_steps.append(
            f"{g['productivity']} workload `{g['workload']}` (PID {pids}): {g['evidence']} — throttle concurrency or inspect storage."
        )

    host_busy = round(busy_cpu * cpus, 1)
    if unaccounted_cpu_pct >= 200.0 and host_busy >= 200.0 and unaccounted_cpu_pct >= 0.5 * host_busy:
        next_steps.append(
            f"Unaccounted CPU (~{unaccounted_cpu_pct / 100.0:.1f} cores outside top survivor processes): "
            f"run `sys-systemd-watch` to inspect cgroup cpu.stat for short-lived process churn."
        )

    if not next_steps:
        if is_issue:
            next_steps.append("Inspect flagged workloads and resource bottlenecks above.")
        else:
            next_steps.append("No immediate intervention needed.")

    return {
        "bottleneck": bottleneck,
        "productivity": productivity,
        "oversubscribed": oversubscribed,
        "is_issue": is_issue,
        "summary": summary,
        "next_steps": next_steps,
    }


def _fmt_cores(cpu_pct_total: float) -> str:
    cores = cpu_pct_total / 100.0
    return f"~{cores:.1f} cores ({cpu_pct_total:.0f}%)"


def triage_cpu(
    interval: float = 2.0,
    top_n: int = 10,
    min_cpu: float = 5.0,
    allow_file_stat: bool = True,
    proc_root: str = "/proc",
) -> dict[str, Any]:
    mount_fstypes = read_local_mounts(proc_root=proc_root)
    ts_start = time.monotonic()
    cpu0 = read_cpu_times(proc_root=proc_root)
    disk0 = read_diskstats(proc_root=proc_root)
    procs0 = snapshot_procs(
        inspect_threads=False,
        allow_file_stat=allow_file_stat,
        record_r_fd_sizes=allow_file_stat,
        mount_fstypes=mount_fstypes,
        proc_root=proc_root,
    )

    time.sleep(interval)

    cpu1 = read_cpu_times(proc_root=proc_root)
    disk1 = read_diskstats(proc_root=proc_root)
    procs1 = snapshot_procs(
        inspect_threads=True,
        allow_file_stat=allow_file_stat,
        record_r_fd_sizes=False,
        mount_fstypes=mount_fstypes,
        proc_root=proc_root,
    )
    dt_sec = max(0.05, time.monotonic() - ts_start)

    uptime = read_uptime_sec(proc_root=proc_root)
    cpu_pct = compute_cpu_pct(cpu0, cpu1)
    load = read_loadavg(proc_root=proc_root)
    psi = read_psi(proc_root=proc_root)
    mem = read_meminfo(proc_root=proc_root)
    disks = compute_disk_deltas(disk0, disk1, dt_sec)
    gpus = read_gpu_busy()
    cpu_temps = read_cpu_temps()
    nvme_max_temp = read_nvme_max_temp()

    # Descendant count map in procs1
    children_map: dict[int, list[int]] = defaultdict(list)
    for cpid, psnap in procs1.items():
        if cpid != psnap.ppid:
            children_map[psnap.ppid].append(cpid)

    def count_descendants(root_pid: int) -> int:
        cnt = 0
        q = list(children_map.get(root_pid, []))
        seen = {root_pid}
        while q:
            cur = q.pop()
            if cur in seen or cur not in procs1:
                continue
            seen.add(cur)
            cnt += 1
            q.extend(children_map.get(cur, []))
        return cnt

    # Per-workload-key turnover across all procs0/procs1
    keys0: dict[str, set[int]] = defaultdict(set)
    keys1: dict[str, set[int]] = defaultdict(set)
    for pid, p0 in procs0.items():
        keys0[p0.workload_key].add(pid)
    for pid, p1 in procs1.items():
        keys1[p1.workload_key].add(pid)

    r_threads_total = sum(p.r_threads for p in procs1.values())
    d_threads_total = sum(sum(p.d_threads.values()) for p in procs1.values())
    total_turnover = {
        "started": len(set(procs1.keys()) - set(procs0.keys())),
        "exited": len(set(procs0.keys()) - set(procs1.keys())),
        "total_procs": len(procs1),
    }

    # Accumulate pre-window ticks of children that existed at t0 and exited before t1
    # so reaping a long-lived child cannot appear as in-window child CPU.
    exited_u: dict[int, int] = defaultdict(int)
    exited_s: dict[int, int] = defaultdict(int)
    for pid0, p0 in procs0.items():
        p1_chk = procs1.get(pid0)
        if not p1_chk or p1_chk.starttime != p0.starttime:
            exited_u[p0.ppid] += p0.utime + p0.cutime
            exited_s[p0.ppid] += p0.stime + p0.cstime

    max_ticks = int(load["cpus"] * CLK_TCK * dt_sec)
    pid_floor = min(0.5, min_cpu)

    # Build active per-PID rows and group them
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for pid, p1 in procs1.items():
        p0 = procs0.get(pid)
        if not p0 or p0.starttime != p1.starttime:
            continue
        dticks = max(0, p1.cpu_ticks - p0.cpu_ticks)
        dstime = max(0, p1.stime - p0.stime)
        if pid == 1 or p1.comm in ("systemd", "init"):
            adj_d_cu = 0
            adj_d_cs = 0
        else:
            adj_d_cu = max(0, (p1.cutime - p0.cutime) - exited_u[pid])
            adj_d_cs = max(0, (p1.cstime - p0.cstime) - exited_s[pid])
            tot_adj = adj_d_cu + adj_d_cs
            if tot_adj > max_ticks:
                if max_ticks <= 0:
                    adj_d_cu = adj_d_cs = 0
                else:
                    adj_d_cu = int(adj_d_cu * max_ticks / tot_adj)
                    adj_d_cs = max_ticks - adj_d_cu

        self_cpu_pct = round(100.0 * (dticks / CLK_TCK) / dt_sec, 1)
        child_cpu_pct = round(100.0 * ((adj_d_cu + adj_d_cs) / CLK_TCK) / dt_sec, 1)
        effective_cpu_pct = round(self_cpu_pct + child_cpu_pct, 1)
        effective_dticks = dticks + adj_d_cu + adj_d_cs
        effective_dstime = dstime + adj_d_cs
        is_orphan = p1.ppid == 1

        r_mbs = w_mbs = wchar_mbs = 0.0
        if p1.read_bytes is not None and p0.read_bytes is not None:
            r_mbs = round(max(0, p1.read_bytes - p0.read_bytes) / (1e6 * dt_sec), 2)
        if p1.write_bytes is not None and p0.write_bytes is not None:
            w_mbs = round(max(0, p1.write_bytes - p0.write_bytes) / (1e6 * dt_sec), 2)
        if p1.wchar is not None and p0.wchar is not None:
            wchar_mbs = round(max(0, p1.wchar - p0.wchar) / (1e6 * dt_sec), 2)

        d_cnt = sum(p1.d_threads.values())
        io_tot = round(r_mbs + w_mbs, 2)
        if effective_cpu_pct < pid_floor and io_tot < 0.2 and d_cnt == 0:
            continue

        launcher = detect_launcher(pid, procs1)
        b_key = launcher["batch_key"] or ""
        g_key = (p1.workload_key, b_key)
        if g_key not in buckets:
            buckets[g_key] = {
                "workload_key": p1.workload_key,
                "launcher": launcher,
                "members": [],
            }
        el_sec = max(0.0, uptime - p1.starttime / CLK_TCK)
        buckets[g_key]["members"].append(
            {
                "pid": pid,
                "comm": p1.comm,
                "cpu_pct": effective_cpu_pct,
                "self_cpu_pct": self_cpu_pct,
                "child_cpu_pct": child_cpu_pct,
                "dticks": effective_dticks,
                "dstime": effective_dstime,
                "is_orphan": is_orphan,
                "rss_mib": p1.rss_mib,
                "rss_delta_mib": round(p1.rss_mib - p0.rss_mib, 1),
                "oom_score": p1.oom_score or 0,
                "r_mbs": r_mbs,
                "w_mbs": w_mbs,
                "io_total_mbs": io_tot,
                "wchar_mbs": wchar_mbs,
                "elapsed_sec": int(el_sec),
                "elapsed": format_elapsed(el_sec),
                "d_threads": d_cnt,
                "d_wchans": p1.d_threads,
                "r_threads": p1.r_threads,
                "descendant_count": count_descendants(pid),
                "fd_sizes_t0": p0.fd_sizes,
            }
        )

    sys_ctx = {
        "max_disk_util": max((d["util_pct"] for d in disks), default=0.0),
        "dirty_gib": mem.get("dirty_gib", 0.0),
    }
    now_epoch = time.time()
    workloads: list[dict[str, Any]] = []
    for (_, _), b in buckets.items():
        members = sorted(b["members"], key=lambda m: m["cpu_pct"], reverse=True)
        cpu_total = round(sum(m["cpu_pct"] for m in members), 1)
        io_total_mbs = round(sum(m["io_total_mbs"] for m in members), 2)
        d_threads_total_grp = sum(m["d_threads"] for m in members)
        if not (cpu_total >= min_cpu or io_total_mbs >= 0.2 or d_threads_total_grp > 0):
            continue

        wkey = b["workload_key"]
        launcher = b["launcher"]
        label = f"{wkey} ({launcher['batch_label']})" if launcher.get("batch_label") else wkey

        p0_pids = keys0.get(wkey, set())
        p1_pids = keys1.get(wkey, set())
        g_turnover = {"started": len(p1_pids - p0_pids), "exited": len(p0_pids - p1_pids)}

        tot_dticks = sum(m["dticks"] for m in members)
        tot_dstime = sum(m["dstime"] for m in members)
        sys_ratio = round(tot_dstime / tot_dticks, 3) if tot_dticks > 0 else 0.0

        d_wchans: Counter[str] = Counter()
        for m in members:
            for wc, cnt in m["d_wchans"].items():
                d_wchans[wc] += cnt

        evidence = inspect_group_evidence(
            members=members,
            launcher=launcher,
            mount_fstypes=mount_fstypes,
            allow_file_stat=allow_file_stat,
            now_epoch=now_epoch,
            proc_root=proc_root,
        )

        oldest = max(members, key=lambda m: m["elapsed_sec"])
        rss_delta_member = max(members, key=lambda m: abs(m["rss_delta_mib"]))
        self_cpu_total = round(sum(m["self_cpu_pct"] for m in members), 1)
        child_cpu_total = round(sum(m["child_cpu_pct"] for m in members), 1)
        orphan_count = sum(1 for m in members if m["is_orphan"])
        rss_total = round(sum(m["rss_mib"] for m in members), 1)

        grp: dict[str, Any] = {
            "workload": label,
            "workload_key": wkey,
            "launcher": launcher.get("batch_label") or launcher.get("parent_agent"),
            "count": len(members),
            "pids": [m["pid"] for m in members[:12]],
            "cpu_pct_total": cpu_total,
            "self_cpu_pct_total": self_cpu_total,
            "child_cpu_pct_total": child_cpu_total,
            "orphan_count": orphan_count,
            "cores_equiv": round(cpu_total / 100.0, 2),
            "cpu_pct_max": max(m["cpu_pct"] for m in members),
            "sys_ratio": sys_ratio,
            "rss_total_mib": rss_total,
            "rss_max_mib": max(m["rss_mib"] for m in members),
            "rss_max_abs_delta_mib": abs(rss_delta_member["rss_delta_mib"]),
            "rss_max_signed_delta_mib": rss_delta_member["rss_delta_mib"],
            "oom_score_max": max(m["oom_score"] for m in members),
            "r_mbs": round(sum(m["r_mbs"] for m in members), 2),
            "w_mbs": round(sum(m["w_mbs"] for m in members), 2),
            "io_total_mbs": io_total_mbs,
            "wchar_mbs": round(sum(m["wchar_mbs"] for m in members), 2),
            "d_threads_total": d_threads_total_grp,
            "d_wchans": dict(d_wchans),
            "r_threads_total": sum(m["r_threads"] for m in members),
            "descendant_count_total": sum(m["descendant_count"] for m in members),
            "oldest_elapsed_sec": oldest["elapsed_sec"],
            "oldest_elapsed": oldest["elapsed"],
            "turnover": g_turnover,
            "evidence": evidence,
        }
        status, is_issue, ev_text = classify_workload_group(grp, sys_ctx)
        grp["productivity"] = status
        grp["is_issue"] = is_issue
        grp["evidence_summary"] = ev_text
        # Keep clean name alias for verdict helper
        grp["evidence"] = ev_text
        grp["evidence_detail"] = evidence
        workloads.append(grp)

    accounted_cpu_pct = sum(g["cpu_pct_total"] for g in workloads)
    reaped_child_cpu_pct = round(sum(g["child_cpu_pct_total"] for g in workloads), 1)
    host_busy_cpu_pct = round((cpu_pct["us"] + cpu_pct["sy"] + cpu_pct["ni"]) * load["cpus"], 1)
    unaccounted_cpu_pct = round(max(0.0, host_busy_cpu_pct - accounted_cpu_pct), 1)

    workloads.sort(key=lambda g: (g["cpu_pct_total"], g["io_total_mbs"], g["count"]), reverse=True)
    workloads = workloads[:top_n]

    verdict = classify_overall_verdict(
        cpu_pct=cpu_pct,
        load=load,
        psi=psi,
        mem=mem,
        disks=disks,
        r_threads=r_threads_total,
        d_threads=d_threads_total,
        groups=workloads,
        unaccounted_cpu_pct=unaccounted_cpu_pct,
    )

    return {
        "version": VERSION,
        "timestamp": dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds"),
        "sample_sec": round(dt_sec, 2),
        "verdict": verdict,
        "cpu_pct": cpu_pct,
        "load": {**load, "r_threads": r_threads_total, "d_threads": d_threads_total},
        "turnover": total_turnover,
        "psi": psi,
        "memory": mem,
        "disks": disks,
        "gpus": gpus,
        "cpu_temps": cpu_temps,
        "nvme_max_temp_c": nvme_max_temp,
        "reaped_child_cpu_pct": reaped_child_cpu_pct,
        "unaccounted_cpu_pct": unaccounted_cpu_pct,
        "workloads": workloads,
    }


def _fmt_rss(rss_mib: float) -> str:
    if rss_mib >= 1024.0:
        return f"{rss_mib / 1024.0:.1f} GiB"
    return f"{rss_mib:.0f} MiB"


def render_markdown(rep: dict[str, Any]) -> str:
    v = rep["verdict"]
    c = rep["cpu_pct"]
    l = rep["load"]
    m = rep["memory"]
    psi = rep["psi"]
    turn = rep["turnover"]
    lines: list[str] = []

    lines.append("### Verdict")
    lines.append(
        f"**{v['productivity']}** (`{v['bottleneck']}`, issue={'YES' if v['is_issue'] else 'no'}) — {v['summary']}"
    )
    lines.append("")

    lines.append(f"### System Snapshot ({l['cpus']} cores @ {rep['timestamp']}, window={rep['sample_sec']}s)")
    lines.append(
        f"- **CPU:** `{c['us']}% us`, `{c['sy']}% sy`, `{c['wa']}% wa`, `{c['id']}% id` (`ni={c['ni']}%`) | "
        f"**Load:** `{l['load1']:.2f}, {l['load5']:.2f}, {l['load15']:.2f}` | "
        f"**Runnable:** `{l['r_threads']}` (`D={l['d_threads']}`) | **Turnover:** `+{turn['started']}/-{turn['exited']}`"
    )
    if psi:
        c10 = psi.get("cpu", {}).get("some", {}).get("avg10", 0.0)
        i10 = psi.get("io", {}).get("some", {}).get("avg10", 0.0)
        m10 = psi.get("memory", {}).get("some", {}).get("avg10", 0.0)
        lines.append(f"- **PSI (10s):** `cpu some10={c10}%`, `io={i10}%`, `memory={m10}%`")

    max_util = max((d["util_pct"] for d in rep["disks"]), default=0.0)
    temp_str = (
        f"{rep['cpu_temps']['temp_c']:.1f}°C ({rep['cpu_temps']['source']})"
        if rep["cpu_temps"].get("temp_c") is not None
        else "n/a"
    )
    gpu_str = (
        ", ".join(f"{g['card']}={g['busy_pct']}%" for g in rep["gpus"])
        if rep["gpus"]
        else "none"
    )
    lines.append(
        f"- **Memory / Disk / Thermals:** `{m['mem_avail_gib']} / {m['mem_total_gib']} GiB` avail, "
        f"`Dirty={m['dirty_mib']} MiB`, `Swap={m['swap_used_gib']}/{m['swap_total_gib']} GiB`, "
        f"`Disk max_util={max_util:.1f}%`, `CPU temp={temp_str}`, `GPUs: {gpu_str}`"
    )
    lines.append("")

    lines.append("### What Is Using CPU")
    if rep["workloads"]:
        lines.append("| Workload | Count | Instant CPU | RSS | Productive? | Evidence |")
        lines.append("|---|---:|---:|---:|---|---|")
        for g in rep["workloads"]:
            wl = g["workload"].replace("|", "\\|")
            ev = g["evidence"].replace("|", "\\|")
            lines.append(
                f"| `{wl}` | {g['count']} | {_fmt_cores(g['cpu_pct_total'])} | "
                f"{_fmt_rss(g['rss_total_mib'])} | **{g['productivity']}** | {ev} |"
            )
    else:
        lines.append("No active workloads exceeded the CPU/IO threshold in this window.")
    lines.append("")

    lines.append("### Bottleneck / Next Steps")
    for step in v["next_steps"]:
        lines.append(f"- {step}")
    return "\n".join(lines)


def render_text(rep: dict[str, Any]) -> str:
    v = rep["verdict"]
    c = rep["cpu_pct"]
    l = rep["load"]
    m = rep["memory"]
    psi = rep["psi"]
    turn = rep["turnover"]
    lines: list[str] = []

    lines.append(f"CPU Triage @ {rep['timestamp']} (window={rep['sample_sec']}s, {l['cpus']} cores)")
    lines.append(f"Verdict     : {v['productivity']} ({v['bottleneck']}, issue={'YES' if v['is_issue'] else 'no'})")
    lines.append(f"Summary     : {v['summary']}")
    lines.append("")

    lines.append("=== System Snapshot ===")
    lines.append(
        f"CPU  : us={c['us']}% sy={c['sy']}% wa={c['wa']}% id={c['id']}% (ni={c['ni']}%) | "
        f"Load: {l['load1']:.2f}, {l['load5']:.2f}, {l['load15']:.2f}"
    )
    lines.append(
        f"Tasks: runnable={l['r_threads']} D={l['d_threads']} | "
        f"turnover=+{turn['started']}/-{turn['exited']} (total={turn['total_procs']})"
    )
    if psi:
        c10 = psi.get("cpu", {}).get("some", {}).get("avg10", 0.0)
        i10 = psi.get("io", {}).get("some", {}).get("avg10", 0.0)
        m10 = psi.get("memory", {}).get("some", {}).get("avg10", 0.0)
        lines.append(f"PSI  : cpu(some10={c10}%) io(some10={i10}%) memory(some10={m10}%)")
    max_util = max((d["util_pct"] for d in rep["disks"]), default=0.0)
    temp_str = (
        f"{rep['cpu_temps']['temp_c']:.1f}C ({rep['cpu_temps']['source']})"
        if rep["cpu_temps"].get("temp_c") is not None
        else "n/a"
    )
    gpu_str = " ".join(f"{g['card']}={g['busy_pct']}%" for g in rep["gpus"]) if rep["gpus"] else "none"
    lines.append(
        f"Mem  : avail={m['mem_avail_gib']}/{m['mem_total_gib']} GiB | Dirty={m['dirty_mib']} MiB | "
        f"Disk max_util={max_util:.1f}% | CPU temp={temp_str} | GPUs: {gpu_str}"
    )
    lines.append("")

    lines.append("=== What Is Using CPU ===")
    if rep["workloads"]:
        lines.append(f"{'WORKLOAD':<38} {'CNT':>4} {'CPU%':>7} {'CORES':>6} {'RSS':>9} {'PRODUCTIVE':<11} EVIDENCE")
        for g in rep["workloads"]:
            wl = g["workload"][:38]
            lines.append(
                f"{wl:<38} {g['count']:>4} {g['cpu_pct_total']:>6.1f}% {g['cores_equiv']:>5.1f}c "
                f"{_fmt_rss(g['rss_total_mib']):>9} {g['productivity']:<11} {g['evidence']}"
            )
    else:
        lines.append("No active workloads exceeded the CPU/IO threshold in this window.")
    lines.append("")

    lines.append("=== Bottleneck / Next Steps ===")
    for step in v["next_steps"]:
        lines.append(f"- {step}")
    return "\n".join(lines)


def _rotated_log_path(target: Path, index: int) -> Path:
    if target.suffix:
        return target.with_name(f"{target.stem}.{index}{target.suffix}")
    return target.with_name(f"{target.name}.{index}")


def append_jsonl_log(
    path: str | Path,
    rep: dict[str, Any],
    max_bytes: int = 0,
    keep: int = 5,
) -> None:
    """Append a report dictionary as a single compact UTF-8 JSONL line, rotating if max_bytes > 0."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(rep, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    if max_bytes > 0 and target.exists():
        try:
            cur_size = target.stat().st_size
        except FileNotFoundError:
            cur_size = 0
        if cur_size > 0 and cur_size + len(encoded) > max_bytes:
            keep_n = max(0, keep)
            if keep_n == 0:
                target.unlink(missing_ok=True)
            else:
                _rotated_log_path(target, keep_n).unlink(missing_ok=True)
                for idx in range(keep_n - 1, 0, -1):
                    src = _rotated_log_path(target, idx)
                    if src.exists():
                        os.replace(src, _rotated_log_path(target, idx + 1))
                os.replace(target, _rotated_log_path(target, 1))
    with target.open("ab") as f:
        f.write(encoded)


def build_parser() -> argparse.ArgumentParser:
    env_interval = os.environ.get("SYS_CPU_TRIAGE_INTERVAL", "2.0")
    env_top = os.environ.get("SYS_CPU_TRIAGE_TOP", "10")
    p = argparse.ArgumentParser(
        prog="sys-cpu-triage",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--interval",
        type=float,
        default=float(env_interval) if env_interval else 2.0,
        help="Sampling window in seconds (0.2..60.0, env SYS_CPU_TRIAGE_INTERVAL, default: 2.0)",
    )
    p.add_argument(
        "--top",
        type=int,
        default=int(env_top) if env_top else 10,
        help="Max grouped workloads to display (1..100, env SYS_CPU_TRIAGE_TOP, default: 10)",
    )
    p.add_argument(
        "--min-cpu",
        type=float,
        default=5.0,
        help="Minimum per-PID instantaneous %%CPU to include (0.5..100.0, default: 5.0)",
    )
    fmt = p.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="Emit deterministic JSON report to stdout")
    fmt.add_argument("--markdown", action="store_true", help="Emit Markdown report to stdout")
    p.add_argument(
        "--watch",
        type=int,
        nargs="?",
        const=0,
        default=None,
        metavar="COUNT",
        help="Repeat triage COUNT times (0 or omitted = run until Ctrl-C)",
    )
    p.add_argument(
        "--no-file-stat",
        action="store_true",
        help="Skip os.stat() and tail reads on process stdout/stderr log files",
    )
    p.add_argument(
        "--exit-on-issue",
        action="store_true",
        help="Exit with code 3 when an issue (suspicious, thrashing, stalled, or I/O/mem saturation) is detected",
    )
    p.add_argument(
        "--append-log",
        metavar="PATH",
        default=None,
        help="Append each report as a compact JSONL line to PATH (creates parent directories if needed)",
    )
    p.add_argument(
        "--log-max-mib",
        type=float,
        default=0.0,
        metavar="MIB",
        help="Rotate --append-log file once appending would exceed MIB MiB (0 = unlimited, default: 0)",
    )
    p.add_argument(
        "--log-keep",
        type=int,
        default=5,
        metavar="N",
        help="Number of rotated --append-log backups to retain when --log-max-mib > 0 (default: 5)",
    )
    p.add_argument("--verbose", action="store_true", help="Print diagnostic configuration to stderr")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return p


def main(argv: list[str] | None = None) -> int:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    parser = build_parser()
    args = parser.parse_args(argv)

    if not (0.2 <= args.interval <= 60.0):
        print("error: --interval must be between 0.2 and 60.0", file=sys.stderr)
        return 1
    if not (1 <= args.top <= 100):
        print("error: --top must be between 1 and 100", file=sys.stderr)
        return 1
    if not (0.5 <= args.min_cpu <= 100.0):
        print("error: --min-cpu must be between 0.5 and 100.0", file=sys.stderr)
        return 1
    if args.watch is not None and args.watch < 0:
        print("error: --watch COUNT must be >= 0", file=sys.stderr)
        return 1
    if not (0.0 <= args.log_max_mib <= 1048576.0):
        print("error: --log-max-mib must be between 0 and 1048576", file=sys.stderr)
        return 1
    if args.log_keep < 0:
        print("error: --log-keep N must be >= 0", file=sys.stderr)
        return 1
    if args.log_max_mib > 0 and args.append_log is None:
        print("error: --log-max-mib requires --append-log", file=sys.stderr)
        return 1

    if args.verbose:
        print(
            f"[sys-cpu-triage v{VERSION}] interval={args.interval}s top={args.top} "
            f"min_cpu={args.min_cpu}% no_file_stat={args.no_file_stat} append_log={args.append_log}",
            file=sys.stderr,
        )

    runs = 1 if args.watch is None else args.watch
    i = 0
    saw_issue = False
    try:
        while runs == 0 or i < runs:
            rep = triage_cpu(
                interval=args.interval,
                top_n=args.top,
                min_cpu=args.min_cpu,
                allow_file_stat=not args.no_file_stat,
            )
            if args.append_log:
                append_jsonl_log(
                    args.append_log,
                    rep,
                    max_bytes=int(args.log_max_mib * 1024 * 1024) if args.log_max_mib > 0 else 0,
                    keep=args.log_keep,
                )
            if rep["verdict"]["is_issue"]:
                saw_issue = True
            if args.json:
                print(json.dumps(rep, sort_keys=True), flush=True)
            elif args.markdown:
                if i > 0:
                    print("\n---\n", flush=True)
                print(render_markdown(rep), flush=True)
            else:
                if i > 0:
                    print("\n" + "=" * 72 + "\n", flush=True)
                print(render_text(rep), flush=True)
            i += 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.exit_on_issue and saw_issue:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
