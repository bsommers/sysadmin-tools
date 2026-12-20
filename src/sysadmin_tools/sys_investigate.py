#!/usr/bin/env python3
"""sys-investigate: diagnose what is driving CPU/load and whether it is productive.

Reads Linux /proc and /sys directly (no shelling out to top/iostat/vmstat), so it
stays responsive even when disks are severely stalled.

Examples:
  sys-investigate
  sys-investigate --interval 3 --top 15
  sys-investigate --json | jq '.verdict'
  sys-investigate --watch 5 --interval 2
  sys-investigate --progress-check --interval 2
  sys-investigate --append-log /var/tmp/sys-investigate.jsonl --no-statvfs
  sys-investigate --diff-log /var/tmp/sys-investigate.jsonl
  sys-investigate --diff-log /var/tmp/sys-investigate.jsonl --diff-window 5 --json
  sys-investigate --diff-log /var/tmp/after.jsonl --diff-baseline /var/tmp/before.jsonl
  sys-investigate --exit-on-issue --json > /tmp/diag.json
  sys-investigate --diagnose-pid 12345 --interval 2
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import glob
import json
import os
import re
import signal
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

# Pure-procfs implementation: avoids fork/exec and disk I/O during severe stalls.

VERSION = "0.7.0"

SECTOR_BYTES = 512
CLK_TCK = os.sysconf(os.sysconf_names["SC_CLK_TCK"]) if hasattr(os, "sysconf") else 100
CPU_COUNT = os.cpu_count() or 1

BUILD_OR_HEAVY_COMMS = {
    "cargo",
    "cargo-clippy",
    "rustc",
    "rust-lld",
    "ld",
    "lld",
    "mold",
    "cc1",
    "cc1plus",
    "gcc",
    "g++",
    "clang",
    "clang++",
    "ninja",
    "make",
    "cmake",
    "pytest",
    "python",
    "python3",
    "node",
    "node-MainThread",
    "go",
    "javac",
    "ffmpeg",
}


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


def read_cpu_times() -> list[int]:
    txt = read_text("/proc/stat")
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
    if total <= 0:
        return {k: 0.0 for k in ("us", "ni", "sy", "id", "wa", "hi", "si", "st")}
    names = ("us", "ni", "sy", "id", "wa", "hi", "si", "st")
    return {name: round(100.0 * deltas[i] / total, 1) for i, name in enumerate(names)}


def read_loadavg() -> dict[str, Any]:
    txt = read_text("/proc/loadavg") or "0 0 0 0/0 0"
    parts = txt.split()
    run_tot = parts[3].split("/") if len(parts) > 3 and "/" in parts[3] else ["0", "0"]
    return {
        "load1": float(parts[0]),
        "load5": float(parts[1]),
        "load15": float(parts[2]),
        "runnable_kernel": int(run_tot[0]),
        "entities_total": int(run_tot[1]),
        "cpus": CPU_COUNT,
    }


def read_uptime_sec() -> float:
    txt = read_text("/proc/uptime")
    if not txt:
        return 0.0
    try:
        return float(txt.split()[0])
    except ValueError:
        return 0.0


def read_psi() -> dict[str, dict[str, dict[str, float]]]:
    out: dict[str, dict[str, dict[str, float]]] = {}
    for kind in ("cpu", "io", "memory"):
        txt = read_text(f"/proc/pressure/{kind}")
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


def read_meminfo() -> dict[str, float]:
    txt = read_text("/proc/meminfo") or ""
    raw: dict[str, int] = {}
    for line in txt.splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        toks = rest.strip().split()
        if toks and toks[0].isdigit():
            raw[k] = int(toks[0])  # kB
    kb = lambda k: raw.get(k, 0)
    mib = lambda k: round(kb(k) / 1024.0, 1)
    gib = lambda k: round(kb(k) / (1024.0 * 1024.0), 2)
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


def read_vmstat_swap() -> tuple[int, int]:
    txt = read_text("/proc/vmstat") or ""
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


def read_diskstats() -> dict[str, dict[str, int]]:
    txt = read_text("/proc/diskstats") or ""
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

PSEUDO_PATH_PREFIXES = ("/proc", "/sys", "/dev", "/run")


def is_safe_statvfs_fstype(fstype: str) -> bool:
    """Return False for network, FUSE, or automount filesystems where statvfs can hang."""
    ft = fstype.lower()
    if ft in NON_LOCAL_FSTYPES or ft.startswith("fuse."):
        return False
    return True


def map_disks_to_mounts(
    allow_statvfs: bool = True,
    mounts_txt: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    txt = read_text("/proc/mounts") or "" if mounts_txt is None else mounts_txt
    mapping: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen: set[tuple[str, str]] = set()
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[0].startswith("/dev/"):
            continue
        fstype = parts[2]
        try:
            resolved_dev = os.path.realpath(parts[0])
        except OSError:
            resolved_dev = parts[0]
        dev_name = os.path.basename(resolved_dev)
        mnt = parts[1].replace("\\040", " ")
        parent = dev_name
        if dev_name.startswith("nvme") and "p" in dev_name:
            parent = dev_name.rsplit("p", 1)[0]
        elif dev_name.startswith(("sd", "vd", "hd", "xvd")):
            parent = dev_name.rstrip("0123456789")
        elif dev_name.startswith("mmcblk") and "p" in dev_name:
            parent = dev_name.rsplit("p", 1)[0]
        if (parent, mnt) in seen:
            continue
        seen.add((parent, mnt))
        used_pct = None
        if allow_statvfs and is_safe_statvfs_fstype(fstype):
            try:
                st = os.statvfs(mnt)
                if st.f_blocks > 0:
                    used_pct = round(100.0 * (st.f_blocks - st.f_bfree) / st.f_blocks, 1)
            except OSError:
                pass
        mapping[parent].append({"mount": mnt, "fstype": fstype, "used_pct": used_pct})
    return dict(mapping)


def resolve_mount_for_path(path: str, mount_points: list[str]) -> str | None:
    """Resolve a file path to its deepest matching mountpoint, ignoring pseudo-filesystems."""
    if not path.startswith("/"):
        return None
    if path.endswith(" (deleted)"):
        path = path[: -len(" (deleted)")]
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


def attribute_pid_mounts(
    pid: int,
    mount_points: list[str],
    max_fds: int = 128,
    max_mounts: int = 3,
    proc_root: str = "/proc",
) -> list[str]:
    """Inspect /proc/<pid>/cwd and bounded /proc/<pid>/fd/* symlinks to attribute active mounts."""
    if not mount_points:
        return []
    hits: Counter[str] = Counter()
    pdir = f"{proc_root}/{pid}"
    try:
        cwd = os.readlink(f"{pdir}/cwd")
        m = resolve_mount_for_path(cwd, mount_points)
        if m:
            hits[m] += 1
    except OSError:
        pass

    try:
        fd_names = os.listdir(f"{pdir}/fd")
    except OSError:
        fd_names = []
    for fd in fd_names[:max_fds]:
        try:
            target = os.readlink(f"{pdir}/fd/{fd}")
        except OSError:
            continue
        m = resolve_mount_for_path(target, mount_points)
        if m:
            hits[m] += 1

    ranked = sorted(hits.items(), key=lambda kv: (-kv[1], kv[0] == "/", -len(kv[0]), kv[0]))
    return [m for m, _ in ranked[:max_mounts]]


def read_disk_model(dev: str) -> str:
    m = read_text(f"/sys/block/{dev}/device/model")
    return m.strip() if m else ""


def compute_disk_deltas(
    d0: dict[str, dict[str, int]],
    d1: dict[str, dict[str, int]],
    dt_sec: float,
    mount_map: dict[str, list[dict[str, Any]]],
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
                "model": read_disk_model(dev),
                "mounts": mount_map.get(dev, []),
                "r_iops": round(r_ios / dt_sec, 1),
                "w_iops": round(w_ios / dt_sec, 1),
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


def read_gpu_busy() -> list[dict[str, Any]]:
    gpus: list[dict[str, Any]] = []
    drm = Path("/sys/class/drm")
    if not drm.exists():
        return gpus
    for card in sorted(drm.glob("card[0-9]*")):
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


def read_nvme_health(sys_nvme_root: str = "/sys/class/nvme") -> list[dict[str, Any]]:
    """Read NVMe controller state and hwmon thermal sensors directly from /sys."""
    root = Path(sys_nvme_root)
    if not root.exists():
        return []
    try:
        entries = [
            p
            for p in root.iterdir()
            if p.name.startswith("nvme") and "n" not in p.name[4:] and p.is_dir()
        ]
    except OSError:
        return []

    entries.sort(key=lambda p: _natural_suffix_key(p.name, "nvme"))
    results: list[dict[str, Any]] = []
    for ctrl_dir in entries:
        model = (read_text(ctrl_dir / "model") or "").strip()
        state = (read_text(ctrl_dir / "state") or "unknown").strip() or "unknown"

        sensors: list[dict[str, Any]] = []
        try:
            hwmons = sorted(
                (p for p in ctrl_dir.iterdir() if p.name.startswith("hwmon") and p.is_dir()),
                key=lambda p: _natural_suffix_key(p.name, "hwmon"),
            )
        except OSError:
            hwmons = []

        for hwmon in hwmons:
            try:
                hw_files = [p.name for p in hwmon.iterdir()]
            except OSError:
                continue
            indices: list[int] = []
            for fname in hw_files:
                if fname.startswith("temp") and fname.endswith("_input"):
                    mid = fname[4:-6]
                    if mid.isdigit():
                        indices.append(int(mid))
            for idx in sorted(set(indices)):
                raw_temp = _read_sysfs_int(hwmon / f"temp{idx}_input")
                if raw_temp is None:
                    continue
                t_c = round(raw_temp / 1000.0, 1)
                raw_max = _read_sysfs_int(hwmon / f"temp{idx}_max")
                raw_crit = _read_sysfs_int(hwmon / f"temp{idx}_crit")
                raw_alarm = _read_sysfs_int(hwmon / f"temp{idx}_alarm")
                label = (read_text(hwmon / f"temp{idx}_label") or "").strip() or f"temp{idx}"
                sensors.append(
                    {
                        "label": label,
                        "temp_c": t_c,
                        "max_c": round(raw_max / 1000.0, 1) if raw_max is not None else None,
                        "crit_c": round(raw_crit / 1000.0, 1) if raw_crit is not None else None,
                        "alarm": bool(raw_alarm != 0) if raw_alarm is not None else False,
                    }
                )

        primary = next((s for s in sensors if s["label"].lower() == "composite"), None)
        if primary is None and sensors:
            primary = sensors[0]

        temp_c = primary["temp_c"] if primary else None
        temp_max_c = primary["max_c"] if primary else None
        temp_crit_c = primary["crit_c"] if primary else None
        alarm = any(s["alarm"] for s in sensors)

        if (
            alarm
            or (temp_crit_c is not None and temp_c is not None and temp_c >= temp_crit_c)
            or state != "live"
        ):
            thermal_status = "CRITICAL"
        elif (
            (temp_max_c is not None and temp_c is not None and temp_c >= temp_max_c)
            or (temp_c is not None and temp_c >= 70.0)
        ):
            thermal_status = "WARM"
        else:
            thermal_status = "OK"

        results.append(
            {
                "controller": ctrl_dir.name,
                "model": model,
                "state": state,
                "temp_c": temp_c,
                "temp_max_c": temp_max_c,
                "temp_crit_c": temp_crit_c,
                "alarm": alarm,
                "thermal_status": thermal_status,
                "sensors": sensors,
            }
        )
    return results


def read_thermal_zones(sys_thermal_root: str = "/sys/class/thermal") -> list[dict[str, Any]]:
    """Read Linux thermal_zone* temperatures directly from /sys."""
    root = Path(sys_thermal_root)
    if not root.exists():
        return []
    try:
        zones = [p for p in root.iterdir() if p.name.startswith("thermal_zone") and p.is_dir()]
    except OSError:
        return []

    zones.sort(key=lambda p: _natural_suffix_key(p.name, "thermal_zone"))
    out: list[dict[str, Any]] = []
    for zdir in zones:
        raw_temp = _read_sysfs_int(zdir / "temp")
        if raw_temp is None:
            continue
        ztype = (read_text(zdir / "type") or "").strip() or zdir.name
        out.append({"zone": zdir.name, "type": ztype, "temp_c": round(raw_temp / 1000.0, 1)})
    return out


def _truncate_label(label: str, max_len: int = 40) -> str:
    if len(label) <= max_len:
        return label
    return label[: max_len - 3] + "..."


def _classify_cgroup_path(path: str) -> str:
    p = path.strip()
    if not p:
        return "-"
    if p == "/":
        return "/"
    parts = [seg for seg in p.split("/") if seg]
    if not parts:
        return "/"

    # 1. Container runtimes (check deepest-first for scope names and path segments).
    for seg in reversed(parts):
        if seg.startswith("docker-") and seg.endswith(".scope"):
            cid = seg[len("docker-") : -len(".scope")]
            if cid:
                return f"docker:{cid[:12]}"
        if seg.startswith("libpod-") and seg.endswith(".scope"):
            cid = seg[len("libpod-") : -len(".scope")]
            if cid:
                return f"podman:{cid[:12]}"
        if seg.startswith("cri-containerd-") and seg.endswith(".scope"):
            cid = seg[len("cri-containerd-") : -len(".scope")]
            if cid:
                return f"containerd:{cid[:12]}"

    for i, seg in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        if seg == "docker" and nxt:
            return f"docker:{nxt[:12]}"
        if seg == "libpod" and nxt:
            return f"podman:{nxt[:12]}"
        if seg in ("cri-containerd", "containerd") and nxt:
            return f"containerd:{nxt[:12]}"

    # 2. Systemd service/scope unit (deepest match).
    for seg in reversed(parts):
        if seg.endswith((".service", ".scope")):
            return _truncate_label(f"systemd:{seg}", 40)

    # 3. Other non-root cgroup path.
    return _truncate_label(p if len(p) <= 40 else parts[-1], 40)


def parse_cgroup_text(txt: str) -> str:
    """Parse /proc/<pid>/cgroup (v2 unified or v1 fallback) into a concise attribution label."""
    if not txt or not txt.strip():
        return "-"

    v2_path: str | None = None
    v1_entries: list[tuple[str, str]] = []
    for raw_line in txt.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hier, ctrl, path = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if hier == "0" and ctrl == "":
            v2_path = path
        else:
            v1_entries.append((ctrl, path))

    if v2_path is not None and v2_path not in ("", "/"):
        return _classify_cgroup_path(v2_path)

    if v1_entries:
        # Prefer container-specific paths, then name=systemd, then first non-root path.
        non_root = [(c, p) for c, p in v1_entries if p and p != "/"]
        if non_root:
            for _, p in non_root:
                lbl = _classify_cgroup_path(p)
                if lbl.startswith(("docker:", "podman:", "containerd:")):
                    return lbl
            for c, p in non_root:
                if "systemd" in c:
                    return _classify_cgroup_path(p)
            return _classify_cgroup_path(non_root[0][1])

    if v2_path == "/" or any(p == "/" for _, p in v1_entries):
        return "/"
    return "-"


def read_proc_cgroup(pid: int, proc_root: str = "/proc") -> str:
    """Read and classify /proc/<pid>/cgroup; returns '-' when missing or unreadable."""
    txt = read_text(f"{proc_root}/{pid}/cgroup")
    if txt is None:
        return "-"
    return parse_cgroup_text(txt)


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


@dataclasses.dataclass
class ProcSnap:
    pid: int
    ppid: int
    comm: str
    state: str
    cpu_ticks: int
    starttime: int
    cmdline: str
    read_bytes: int | None
    write_bytes: int | None
    rchar: int | None
    wchar: int | None
    rss_mib: float
    d_threads: dict[str, int]
    r_threads: int
    utime: int = 0
    stime: int = 0
    cutime: int = 0
    cstime: int = 0


def snapshot_procs(inspect_threads: bool = True, include_self: bool = False) -> dict[int, ProcSnap]:
    snaps: dict[int, ProcSnap] = {}
    my_pid = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return snaps

    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if not include_self and pid == my_pid:
            continue
        pdir = f"/proc/{pid}"
        st_txt = read_text(f"{pdir}/stat")
        if not st_txt:
            continue
        parsed = parse_proc_stat_full(st_txt)
        if not parsed:
            continue
        comm, state, ppid, utime, stime, cutime, cstime, starttime = parsed

        raw_cmd = read_bytes(f"{pdir}/cmdline")
        if raw_cmd:
            cmdline = raw_cmd.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        else:
            cmdline = f"[{comm}]"

        rss_mib = 0.0
        statm = read_text(f"{pdir}/statm")
        if statm:
            parts = statm.split()
            if len(parts) >= 2 and parts[1].isdigit():
                rss_mib = round(int(parts[1]) * os.sysconf("SC_PAGE_SIZE") / (1024.0 * 1024.0), 1)

        rb = wb = rc = wc = None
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
            rc = vals.get("rchar")
            wc = vals.get("wchar")

        d_threads: dict[str, int] = {}
        r_threads = 0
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
                tstate = tst[rp + 2]
                if tstate == "D":
                    wchan = (read_text(f"{pdir}/task/{tid}/wchan") or "-").strip() or "-"
                    d_threads[wchan] = d_threads.get(wchan, 0) + 1
                elif tstate == "R":
                    r_threads += 1

        snaps[pid] = ProcSnap(
            pid=pid,
            ppid=ppid,
            comm=comm,
            state=state,
            cpu_ticks=utime + stime,
            starttime=starttime,
            cmdline=cmdline,
            read_bytes=rb,
            write_bytes=wb,
            rchar=rc,
            wchar=wc,
            rss_mib=rss_mib,
            d_threads=d_threads,
            r_threads=r_threads,
            utime=utime,
            stime=stime,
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


def build_ancestry(pid: int, snaps: dict[int, ProcSnap], uptime: float, max_depth: int = 8) -> str:
    chain: list[str] = []
    cur = pid
    seen: set[int] = set()
    while cur in snaps and cur not in seen and len(chain) < max_depth:
        seen.add(cur)
        p = snaps[cur]
        el = format_elapsed(uptime - p.starttime / CLK_TCK)
        chain.append(f"{p.pid}:{p.comm}({el})")
        if p.ppid <= 1:
            break
        cur = p.ppid
    return " <- ".join(chain)


def detect_overlapping_workloads(snaps: dict[int, ProcSnap], uptime: float) -> list[dict[str, Any]]:
    """Detect duplicate/concurrent build, test, or script families competing for resources."""
    groups: dict[str, list[ProcSnap]] = defaultdict(list)
    for p in snaps.values():
        cmd = p.cmdline
        if not cmd or cmd.startswith("["):
            continue
        toks = cmd.split()
        if p.comm in ("bash", "sh", "zsh") and len(toks) >= 2 and not toks[1].startswith("-"):
            key = f"script:{os.path.basename(toks[1])}"
            groups[key].append(p)
        elif p.comm in ("cargo", "cargo-clippy", "rustc", "rust-lld", "pytest", "ninja", "make"):
            groups[f"tool:{p.comm}"].append(p)

    findings: list[dict[str, Any]] = []
    for key, plist in sorted(groups.items()):
        min_count = 2 if key.startswith("script:") or key in ("tool:cargo", "tool:pytest", "tool:make", "tool:ninja") else 4
        if len(plist) < min_count:
            continue
        plist_sorted = sorted(plist, key=lambda x: x.starttime)
        parents = Counter(p.ppid for p in plist_sorted)
        findings.append(
            {
                "group": key,
                "count": len(plist_sorted),
                "pids": [p.pid for p in plist_sorted[:12]],
                "oldest_elapsed": format_elapsed(uptime - plist_sorted[0].starttime / CLK_TCK),
                "shared_parent_top": parents.most_common(1)[0][0] if parents else 0,
                "sample_cmds": [p.cmdline[:140] for p in plist_sorted[:5]],
                "sample_trees": [build_ancestry(p.pid, snaps, uptime) for p in plist_sorted[:3]],
            }
        )
    findings.sort(key=lambda x: (x["group"].startswith("script:"), x["count"]), reverse=True)
    return findings


_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_0X_RE = re.compile(r"\b0x[0-9a-fA-F]{4,}\b")
_HEX_8_RE = re.compile(r"(?<![a-zA-Z0-9])[0-9a-fA-F]{8,}(?![a-zA-Z0-9])")
_HEX_TOK_RE = re.compile(r"(?<![a-zA-Z0-9])(?=[0-9a-fA-F]*[0-9])[0-9a-fA-F]{6,}(?![a-zA-Z0-9])")
_LONG_NUM_RE = re.compile(r"(?<![0-9])[0-9]{4,}(?![0-9])")


def _normalize_fork_family(comm: str, cmdline: str) -> str:
    cmd = (cmdline or "").strip()
    if not cmd or cmd.startswith("["):
        return cmd[:60] or comm
    toks = cmd.split()
    prog = os.path.basename(toks[0])
    shell = comm if comm in ("sh", "bash", "zsh") else (prog if prog in ("sh", "bash", "zsh") else None)
    if shell is not None:
        c_idx = next(
            (
                i
                for i, t in enumerate(toks[1:], start=1)
                if t == "-c" or (t.startswith("-") and t.endswith("c") and t[1:-1].isalpha())
            ),
            None,
        )
        if c_idx is not None and c_idx + 1 < len(toks):
            body = " ".join(toks[c_idx + 1 :])
            body = _UUID_RE.sub("<UUID>", body)
            body = _HEX_0X_RE.sub("<HEX>", body)
            body = _HEX_8_RE.sub("<N>", body)
            body = _HEX_TOK_RE.sub("<N>", body)
            body = _LONG_NUM_RE.sub("<N>", body)
            return _truncate_label(f"{shell} -c {body}", 80)
    if len(toks) >= 2:
        return f"{comm} {toks[1]}"[:60]
    return cmd[:60] or comm


def compute_fork_storm_families(
    procs0: dict[int, ProcSnap],
    procs1: dict[int, ProcSnap],
    dt_sec: float,
    cpus: int,
    uptime: float,
) -> tuple[dict[int, tuple[float, float]], list[dict[str, Any]]]:
    """Compute per-process reaped child CPU (cutime+cstime) with exited-child baseline subtraction."""
    if dt_sec <= 0:
        return {}, []

    # Subtract pre-window ticks of children present in procs0 that exited and were reaped before procs1.
    exited_u: dict[int, int] = defaultdict(int)
    exited_s: dict[int, int] = defaultdict(int)
    for pid, p0 in procs0.items():
        p1 = procs1.get(pid)
        if p1 is None or p1.starttime != p0.starttime:
            exited_u[p0.ppid] += max(0, p0.utime + p0.cutime)
            exited_s[p0.ppid] += max(0, p0.stime + p0.cstime)

    max_ticks = int(max(1, cpus) * CLK_TCK * dt_sec)
    child_cpu_map: dict[int, tuple[float, float]] = {}
    groups: dict[str, list[tuple[ProcSnap, float, float, float]]] = defaultdict(list)

    for pid, p1 in procs1.items():
        p0 = procs0.get(pid)
        if not p0 or p0.starttime != p1.starttime:
            continue
        if pid == 1 or p1.comm in ("systemd", "init"):
            adj_d_cu = 0
            adj_d_cs = 0
        else:
            adj_d_cu = max(0, (p1.cutime - p0.cutime) - exited_u[pid])
            adj_d_cs = max(0, (p1.cstime - p0.cstime) - exited_s[pid])
            total_adj = adj_d_cu + adj_d_cs
            if max_ticks <= 0:
                adj_d_cu = 0
                adj_d_cs = 0
            elif total_adj > max_ticks:
                adj_d_cu = round(adj_d_cu * max_ticks / total_adj)
                adj_d_cs = max(0, max_ticks - adj_d_cu)

        child_cpu_pct = round(100.0 * ((adj_d_cu + adj_d_cs) / CLK_TCK) / dt_sec, 1)
        child_sys_pct = round(100.0 * (adj_d_cs / CLK_TCK) / dt_sec, 1)
        child_cpu_map[pid] = (child_cpu_pct, child_sys_pct)

        if child_cpu_pct >= 0.5:
            self_cpu_pct = 100.0 * (max(0, p1.cpu_ticks - p0.cpu_ticks) / CLK_TCK) / dt_sec
            sig = _normalize_fork_family(p1.comm, p1.cmdline)
            groups[sig].append((p1, child_cpu_pct, child_sys_pct, self_cpu_pct))

    families: list[dict[str, Any]] = []
    for sig, members in groups.items():
        tot_child_cpu = round(sum(m[1] for m in members), 1)
        if tot_child_cpu < 10.0:
            continue
        tot_child_sys = round(sum(m[2] for m in members), 1)
        tot_self_cpu = round(sum(m[3] for m in members), 1)
        sys_ratio = min(1.0, round(tot_child_sys / tot_child_cpu, 2)) if tot_child_cpu > 0 else 0.0

        orphan_count = 0
        for p1, _, _, _ in members:
            if p1.ppid <= 1:
                orphan_count += 1
            else:
                parent = procs1.get(p1.ppid)
                if parent is not None and parent.comm == "systemd" and "--user" in parent.cmdline:
                    orphan_count += 1

        oldest_start = min(m[0].starttime for m in members)
        oldest_elapsed = format_elapsed(uptime - oldest_start / CLK_TCK)
        members_sorted = sorted(members, key=lambda m: (-m[1], m[0].starttime, m[0].pid))
        families.append(
            {
                "family": sig,
                "count": len(members),
                "orphan_count": orphan_count,
                "child_cpu_pct": tot_child_cpu,
                "child_sys_pct": tot_child_sys,
                "sys_ratio": sys_ratio,
                "self_cpu_pct": tot_self_cpu,
                "oldest_elapsed": oldest_elapsed,
                "pids": [m[0].pid for m in members_sorted],
                "sample_cmd": members_sorted[0][0].cmdline[:160],
            }
        )

    families.sort(key=lambda f: (f["child_cpu_pct"], f["count"], f["family"]), reverse=True)
    return child_cpu_map, families


def classify_verdict(
    cpu: dict[str, float],
    load: dict[str, Any],
    psi: dict[str, Any],
    mem: dict[str, float],
    swap_delta: tuple[int, int],
    disks: list[dict[str, Any]],
    d_state_total: int,
    d_wchan_counts: Counter[str],
    top_cpu: list[dict[str, Any]],
    overlaps: list[dict[str, Any]],
    turnover: dict[str, int],
    top_io: list[dict[str, Any]] | None = None,
    d_state_top: list[dict[str, Any]] | None = None,
    nvme_health: list[dict[str, Any]] | None = None,
    top_child_cpu: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    wa = cpu.get("wa", 0.0)
    busy_cpu = cpu.get("us", 0.0) + cpu.get("sy", 0.0) + cpu.get("ni", 0.0)
    io_some10 = psi.get("io", {}).get("some", {}).get("avg10", 0.0)
    mem_some10 = psi.get("memory", {}).get("some", {}).get("avg10", 0.0)
    cpu_some10 = psi.get("cpu", {}).get("some", {}).get("avg10", 0.0)

    sat_disks = [d for d in disks if d["util_pct"] >= 85.0 or d["w_await_ms"] >= 50.0 or d["aqu_sz"] >= 8.0]
    dirty_gb = mem["dirty_gib"]
    bdp_threads = d_wchan_counts.get("balance_dirty_pages", 0)
    swap_pages_delta = swap_delta[0] + swap_delta[1]

    io_bound = wa >= 20.0 or io_some10 >= 30.0 or bool(sat_disks) or d_state_total >= 16
    mem_thrash = mem_some10 >= 20.0 or swap_pages_delta >= 1000 or mem["mem_avail_gib"] < 1.0
    cpu_bound = busy_cpu >= 70.0 or cpu_some10 >= 30.0

    child_families = top_child_cpu or []
    storm_families = [
        f
        for f in child_families
        if f.get("child_cpu_pct", 0.0) >= 100.0 and f.get("sys_ratio", 0.0) >= 0.60
    ]
    tot_child_cpu = sum(f.get("child_cpu_pct", 0.0) for f in child_families)
    tot_child_sys = sum(
        f.get("child_sys_pct", f.get("child_cpu_pct", 0.0) * f.get("sys_ratio", 0.0))
        for f in child_families
    )
    weighted_sys_ratio = (tot_child_sys / tot_child_cpu) if tot_child_cpu > 0 else 0.0
    fork_storm = bool(storm_families) or (tot_child_cpu >= 150.0 and weighted_sys_ratio >= 0.60)

    if mem_thrash and io_bound:
        bottleneck = "MEMORY_SWAP_AND_IO_THRASH"
    elif mem_thrash:
        bottleneck = "MEMORY_SWAP_THRASH"
    elif io_bound and cpu_bound:
        bottleneck = "MIXED_CPU_AND_IO"
    elif io_bound:
        bottleneck = "IO_WAIT_SATURATION"
    elif cpu_bound or fork_storm:
        bottleneck = "CPU_COMPUTE_BOUND"
    else:
        bottleneck = "NORMAL_OR_IDLE"

    reasons: list[str] = []
    recommendations: list[str] = []

    concurrent_heavy = [
        o for o in overlaps if o["group"].startswith("script:") or o["group"] in ("tool:cargo", "tool:rust-lld", "tool:rustc")
    ]
    total_disk_mbs = sum(d["r_mbs"] + d["w_mbs"] for d in (sat_disks or disks))
    worst_w_await = max((d["w_await_ms"] for d in disks), default=0.0)
    worst_util = max((d["util_pct"] for d in disks), default=0.0)
    worst_aqu = max((d["aqu_sz"] for d in disks), default=0.0)

    if bottleneck == "NORMAL_OR_IDLE":
        productivity = "HEALTHY_IDLE_OR_LIGHT"
        reasons.append(f"CPU active={busy_cpu:.1f}%, iowait={wa:.1f}%, load1={load['load1']:.2f}/{load['cpus']} cores.")
    elif bottleneck in ("IO_WAIT_SATURATION", "MEMORY_SWAP_AND_IO_THRASH", "MIXED_CPU_AND_IO"):
        thrashing = (
            bdp_threads >= 4
            or dirty_gb >= 2.0
            or (worst_util >= 90.0 and worst_w_await >= 100.0)
            or (worst_w_await >= 250.0 and worst_aqu >= 16.0)
            or mem_thrash
        )
        making_progress = turnover["started"] > 0 or turnover["exited"] > 0 or total_disk_mbs >= 5.0
        if thrashing and not making_progress:
            productivity = "WEDGED_OR_STALLED"
            reasons.append("Severe disk/memory stall with negligible throughput or process turnover in sample window.")
        elif thrashing:
            productivity = "THRASHING_LOW_EFFICIENCY"
            reasons.append(
                f"Making slow forward progress ({turnover['started']} started, {turnover['exited']} exited in window) "
                f"but heavily throttled by I/O contention."
            )
        else:
            productivity = "PRODUCTIVE_IO"
            reasons.append(f"Active I/O workload moving {total_disk_mbs:.1f} MB/s without severe writeback stall.")

        if dirty_gb >= 2.0 or bdp_threads > 0:
            reasons.append(
                f"Dirty page backlog={dirty_gb:.2f} GiB with {bdp_threads} thread(s) stalled in balance_dirty_pages."
            )
        for d in sat_disks[:3]:
            mnts = ",".join(m["mount"] for m in d["mounts"]) or "unmounted"
            reasons.append(
                f"{d['device']} ({mnts}): util={d['util_pct']}%, aqu-sz={d['aqu_sz']}, "
                f"w_await={d['w_await_ms']}ms, w={d['w_mbs']} MB/s, r={d['r_mbs']} MB/s."
            )
        if concurrent_heavy:
            summary = ", ".join(f"{o['group']} x{o['count']}" for o in concurrent_heavy[:4])
            reasons.append(f"Overlapping build/test workloads detected: {summary}.")
            recommendations.append("Serialize overlapping build/verify scripts so only one runs per SSD at a time.")
            if any("cargo" in o["group"] or "rust" in o["group"] for o in concurrent_heavy):
                recommendations.append("Cap Cargo parallelism (e.g. CARGO_BUILD_JOBS=4..8) to avoid SSD writeback collapse.")
        if mem_thrash:
            recommendations.append("Reduce concurrent memory consumers to stop swap/page-cache thrashing.")

        sat_targets = [
            f"{d['device']}({','.join(m['mount'] for m in d['mounts']) or 'unmounted'})"
            for d in sat_disks[:2]
        ]
        sat_label = ", ".join(sat_targets) if sat_targets else "saturated storage"
        if productivity == "WEDGED_OR_STALLED":
            recommendations.append(
                f"Storage/memory appears stalled on {sat_label}; inspect top D-state PIDs, "
                "run --progress-check to confirm stall, and check dmesg/NVMe health."
            )
        elif productivity == "THRASHING_LOW_EFFICIENCY" and not recommendations:
            top_writers = [
                f"{p['pid']}:{p['comm']}"
                for p in (top_io or [])[:3]
                if p.get("w_mbs", 0.0) > 0 or p.get("io_total_mbs", 0.0) > 0
            ]
            writer_note = f" ({', '.join(top_writers)})" if top_writers else ""
            recommendations.append(
                f"Throttle or pause heavy writers{writer_note} targeting {sat_label} "
                f"(dirty={dirty_gb:.2f} GiB, w_await={worst_w_await:.0f}ms) or run with ionice -c3 / lower parallelism."
            )
    elif bottleneck == "MEMORY_SWAP_THRASH":
        productivity = "THRASHING_LOW_EFFICIENCY"
        reasons.append(f"Memory PSI some10={mem_some10}%, swap pages delta={swap_pages_delta}, avail={mem['mem_avail_gib']} GiB.")
        recommendations.append("Kill or throttle largest RSS processes to relieve memory pressure.")
    else:
        single_spinners = [p for p in top_cpu if p["cpu_pct"] >= 95.0 and p["io_total_mbs"] == 0.0 and p["elapsed_sec"] >= 300]
        if fork_storm:
            productivity = "SUSPECTED_SPIN_OR_RUNAWAY"
        elif single_spinners and busy_cpu < 15.0 * len(single_spinners) and turnover["started"] == 0 and turnover["exited"] == 0:
            productivity = "SUSPECT_SPIN_LOOP"
            reasons.append(
                f"Long-running CPU spinner(s) with zero I/O: "
                + ", ".join(f"{p['pid']}:{p['comm']}({p['cpu_pct']}%)" for p in single_spinners[:3])
            )
            recommendations.append("Inspect suspected spin-loop PIDs with strace/perf or terminate if unintended.")
        else:
            productivity = "PRODUCTIVE_COMPUTE"
            reasons.append(f"CPU actively computing ({busy_cpu:.1f}% busy, iowait={wa:.1f}%, load1={load['load1']:.2f}).")

    if fork_storm:
        productivity = "SUSPECTED_SPIN_OR_RUNAWAY"
        target_fams = storm_families or sorted(
            child_families,
            key=lambda f: f.get("child_cpu_pct", 0.0),
            reverse=True,
        )
        lead = target_fams[0]
        fam_summary = ", ".join(
            f"{f['family']} x{f.get('count', 1)} ({f['child_cpu_pct']:.1f}% child CPU, sys_ratio={f['sys_ratio']:.2f})"
            for f in target_fams[:3]
        )
        reasons.append(f"Fork/exec storm detected: {fam_summary}.")
        sample_pids = ",".join(str(p) for p in (lead.get("pids") or [])[:5])
        pid_note = f" (PIDs: {sample_pids})" if sample_pids else ""
        orphan_note = f" [{lead['orphan_count']} orphaned]" if lead.get("orphan_count", 0) > 0 else ""
        recommendations.append(
            f"Inspect and terminate runaway fork/exec loop '{lead['family']}'{pid_note}{orphan_note}; "
            "check parent test harness or leaked background shells."
        )

    crit_nvme = [n for n in (nvme_health or []) if n.get("thermal_status") == "CRITICAL"]
    warm_nvme = [n for n in (nvme_health or []) if n.get("thermal_status") == "WARM"]
    if crit_nvme:
        details = ", ".join(
            f"{n['controller']}({n['temp_c']}°C, state={n['state']}, alarm={n['alarm']})"
            if n.get("temp_c") is not None
            else f"{n['controller']}(state={n['state']}, alarm={n['alarm']})"
            for n in crit_nvme
        )
        reasons.append(f"NVMe critical thermal/health alert: {details}.")
        ctrls = ", ".join(n["controller"] for n in crit_nvme)
        recommendations.append(
            f"Check NVMe cooling, airflow, and SMART/dmesg health immediately for critical controller(s): {ctrls}."
        )
    if warm_nvme:
        details = ", ".join(
            f"{n['controller']}({n['temp_c']}°C"
            + (f"/max {n['temp_max_c']}°C" if n.get("temp_max_c") is not None else "")
            + ")"
            for n in warm_nvme
        )
        reasons.append(f"NVMe elevated temperature warning: {details}.")
        ctrls = ", ".join(n["controller"] for n in warm_nvme)
        recommendations.append(
            f"Monitor NVMe thermals and airflow for warm controller(s) ({ctrls}) to prevent thermal throttling."
        )

    is_issue = (
        productivity in (
            "THRASHING_LOW_EFFICIENCY",
            "WEDGED_OR_STALLED",
            "SUSPECT_SPIN_LOOP",
            "SUSPECTED_SPIN_OR_RUNAWAY",
        )
        or bool(crit_nvme)
    )
    if not recommendations:
        if is_issue:
            recommendations.append("Inspect top offending PIDs and wait channels above; throttle or restart stalled workloads.")
        else:
            recommendations.append("No immediate intervention needed.")

    return {
        "bottleneck": bottleneck,
        "productivity": productivity,
        "is_issue": is_issue,
        "reasons": reasons,
        "recommendations": recommendations,
    }


def compare_windows(rep1: dict[str, Any], rep2: dict[str, Any]) -> dict[str, Any]:
    """Compare two consecutive investigation windows to confirm stalls vs transient spikes."""
    v1 = rep1["verdict"]
    v2 = rep2["verdict"]
    dirty_delta = round(rep2["memory"]["dirty_gib"] - rep1["memory"]["dirty_gib"], 2)
    total_started = rep1["turnover"]["started"] + rep2["turnover"]["started"]
    total_exited = rep1["turnover"]["exited"] + rep2["turnover"]["exited"]

    d1_pids = {g["pid"] for g in rep1.get("d_state_top", [])}
    d2_pids = {g["pid"] for g in rep2.get("d_state_top", [])}
    persistent_d = sorted(d1_pids & d2_pids)

    c1_pids = {p["pid"] for p in rep1.get("top_cpu", []) if p.get("cpu_pct", 0.0) >= 50.0}
    c2_pids = {p["pid"] for p in rep2.get("top_cpu", []) if p.get("cpu_pct", 0.0) >= 50.0}
    persistent_cpu = sorted(c1_pids & c2_pids)

    stall_states = ("WEDGED_OR_STALLED", "SUSPECT_SPIN_LOOP")
    if v1["productivity"] in stall_states and v2["productivity"] in stall_states:
        status = "CONFIRMED_STALL"
    elif v1["is_issue"] and v2["is_issue"]:
        status = "PERSISTENT_THRASH"
    elif v1["is_issue"] and not v2["is_issue"]:
        status = "RECOVERING"
    elif not v1["is_issue"] and v2["is_issue"]:
        status = "WORSENING"
    elif v2["bottleneck"] == "NORMAL_OR_IDLE":
        status = "IDLE"
    else:
        status = "STEADY_PROGRESS"

    sign = "+" if dirty_delta >= 0 else ""
    summary = (
        f"{status}: w1={v1['productivity']} -> w2={v2['productivity']}; "
        f"dirty_delta={sign}{dirty_delta:.2f} GiB; "
        f"turnover=+{total_started}/-{total_exited}; "
        f"persistent_d_pids={len(persistent_d)}, persistent_cpu_pids={len(persistent_cpu)}."
    )
    return {
        "windows": 2,
        "status": status,
        "window1_verdict": {
            "bottleneck": v1["bottleneck"],
            "productivity": v1["productivity"],
            "is_issue": v1["is_issue"],
        },
        "window2_verdict": {
            "bottleneck": v2["bottleneck"],
            "productivity": v2["productivity"],
            "is_issue": v2["is_issue"],
        },
        "dirty_gib_delta": dirty_delta,
        "total_turnover": {"started": total_started, "exited": total_exited},
        "persistent_d_pids": persistent_d,
        "persistent_cpu_pids": persistent_cpu,
        "summary": summary,
    }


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
    """Append one deterministic compact JSON line to PATH, rotating when max_bytes > 0 is exceeded."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(rep, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    if max_bytes > 0 and p.exists():
        try:
            cur_size = p.stat().st_size
        except FileNotFoundError:
            cur_size = 0
        if cur_size > 0 and cur_size + len(encoded) > max_bytes:
            keep_n = max(0, keep)
            if keep_n == 0:
                p.unlink(missing_ok=True)
            else:
                _rotated_log_path(p, keep_n).unlink(missing_ok=True)
                for idx in range(keep_n - 1, 0, -1):
                    src = _rotated_log_path(p, idx)
                    if src.exists():
                        os.replace(src, _rotated_log_path(p, idx + 1))
                os.replace(p, _rotated_log_path(p, 1))
    with open(p, "ab") as f:
        f.write(encoded)


_SNAPSHOT_MARKER_KEYS = frozenset({"verdict", "cpu_pct", "memory", "load", "disks", "timestamp"})
_DIFF_METRICS: tuple[tuple[str, int], ...] = (
    ("cpu_busy_pct", 1),
    ("cpu_wa_pct", 1),
    ("load1", 2),
    ("d_threads", 1),
    ("dirty_gib", 2),
    ("mem_avail_gib", 2),
    ("swap_used_pct", 1),
    ("max_disk_util_pct", 1),
    ("max_w_await_ms", 1),
    ("max_aqu_sz", 2),
    ("io_psi_some10", 1),
    ("mem_psi_some10", 1),
)
_CPU_TRIAGE_DIFF_METRICS: tuple[tuple[str, int], ...] = _DIFF_METRICS + (
    ("reaped_child_cpu_pct", 1),
    ("unaccounted_cpu_pct", 1),
    ("cpu_psi_some10", 1),
)
_NET_DIFF_METRICS: tuple[tuple[str, int], ...] = (
    ("net_rx_kbps", 1),
    ("net_tx_kbps", 1),
    ("net_link_errors", 1),
    ("net_drops", 1),
    ("tcp_retrans_rate_pct", 2),
    ("tcp_retrans_segs", 1),
    ("tcp_estab", 1),
    ("tcp_close_wait", 1),
    ("tcp_queue_kib", 1),
    ("udp_rcvbuf_errors", 1),
    ("softnet_dropped", 1),
    ("softnet_squeeze", 1),
)
_SYSTEMD_DIFF_METRICS: tuple[tuple[str, int], ...] = (
    ("units_mem_pressure", 1),
    ("units_cpu_throttling", 1),
    ("units_io_pressure", 1),
    ("units_crash_loop", 1),
    ("d_threads", 1),
    ("zombie_pids", 1),
    ("max_unit_cpu_pct", 1),
    ("max_unit_throttled_pct", 1),
    ("max_unit_mem_mib", 1),
    ("max_unit_io_mibs", 2),
    ("journal_growth_kibs", 2),
    ("journal_total_mib", 2),
)
_CRASH_DIFF_METRICS: tuple[tuple[str, int], ...] = (
    ("unclean_pct", 1),
    ("hw_reset_pct", 1),
    ("fatal_categories", 1),
    ("context_categories", 1),
    ("kernel_change_pct", 1),
    ("downtime_sec", 1),
    ("edac_ce", 1),
    ("edac_ue", 1),
)


def _metrics_for_source(source_tool: str) -> tuple[tuple[str, int], ...]:
    if source_tool == "sys-cpu-triage":
        return _CPU_TRIAGE_DIFF_METRICS
    if source_tool == "sys-net-watch":
        return _NET_DIFF_METRICS
    if source_tool == "sys-systemd-watch":
        return _SYSTEMD_DIFF_METRICS
    if source_tool == "sys-crash-triage":
        return _CRASH_DIFF_METRICS
    return _DIFF_METRICS


def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def resolve_log_paths(path: str | Path) -> list[Path]:
    """Resolve a JSONL log path or glob pattern to an ordered list of non-directory files."""
    raw = str(path)
    if glob.has_magic(raw):
        matches = sorted(Path(p) for p in glob.glob(raw) if not Path(p).is_dir())
        if not matches:
            raise FileNotFoundError(f"no log files matched pattern: {path}")
        return matches
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"log file not found: {p}")
    if p.is_dir():
        raise IsADirectoryError(f"log path is a directory: {p}")
    return [p]


def _load_jsonl_paths(paths: list[Path]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load JSONL snapshots from resolved PATHS, skipping blank lines and recording corrupt lines."""
    multi = len(paths) > 1
    snapshots: list[dict[str, Any]] = []
    corrupt: list[dict[str, Any]] = []

    def _rec_corrupt(p: Path, lineno: int, error: str) -> None:
        rec: dict[str, Any] = {"line": lineno, "error": error}
        if multi:
            rec["file"] = p.name
        corrupt.append(rec)

    for p in paths:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for lineno, raw in enumerate(f, start=1):
                s = raw.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError as exc:
                    _rec_corrupt(p, lineno, exc.msg)
                    continue
                if not isinstance(obj, dict):
                    _rec_corrupt(p, lineno, f"expected JSON object, got {type(obj).__name__}")
                    continue
                if not any(k in obj for k in _SNAPSHOT_MARKER_KEYS):
                    _rec_corrupt(p, lineno, "JSON object missing snapshot telemetry keys")
                    continue
                snapshots.append(obj)

    if multi and len(snapshots) > 1:
        epoch_min = dt.datetime.min.replace(tzinfo=dt.timezone.utc)

        def _ts_key(snap: dict[str, Any]) -> tuple[bool, dt.datetime]:
            parsed = _parse_iso_timestamp(snap.get("timestamp"))
            return (parsed is None, parsed or epoch_min)

        snapshots.sort(key=_ts_key)
    return snapshots, corrupt


def load_jsonl_log(path: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load JSONL snapshots from PATH (or glob pattern), skipping blank lines and recording corrupt lines."""
    return _load_jsonl_paths(resolve_log_paths(path))


def _detect_log_source_tool(snapshots: list[dict[str, Any]]) -> str:
    """Detect the telemetry CLI that generated JSONL snapshots, or 'mixed'."""
    if not snapshots:
        return "mixed"
    if all("transition" in s and "hardware_reset" in s and "unclean_evidence" in s for s in snapshots):
        return "sys-crash-triage"
    if all("workloads" in s for s in snapshots):
        return "sys-cpu-triage"
    if all("interfaces_summary" in s and "snmp" in s and "softnet" in s for s in snapshots):
        return "sys-net-watch"
    if all("problem_units" in s and "top_slices" in s and "journal" in s for s in snapshots):
        return "sys-systemd-watch"
    if all("top_rss" in s and "disks" not in s for s in snapshots):
        return "sys-mem-watch"
    if all("disks" in s or "cpu_pct" in s for s in snapshots):
        return "sys-investigate"
    return "mixed"


def _parse_iso_timestamp(ts: Any) -> dt.datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        return None


def _extract_snapshot_metrics(rep: dict[str, Any]) -> dict[str, Any]:
    """Normalize a single JSONL snapshot into flat numeric and verdict fields."""
    verdict = rep.get("verdict") if isinstance(rep.get("verdict"), dict) else {}
    bottleneck = str(verdict.get("bottleneck") or verdict.get("status") or "UNKNOWN")
    productivity = str(verdict.get("productivity") or verdict.get("status") or "UNKNOWN")
    is_issue = bool(verdict.get("is_issue", False))

    cpu = rep.get("cpu_pct") if isinstance(rep.get("cpu_pct"), dict) else {}
    cpu_busy = round(
        _safe_float(cpu.get("us")) + _safe_float(cpu.get("sy")) + _safe_float(cpu.get("ni")),
        1,
    )
    cpu_wa = round(_safe_float(cpu.get("wa")), 1)

    load = rep.get("load") if isinstance(rep.get("load"), dict) else {}
    load1 = round(_safe_float(load.get("load1")), 2)
    d_threads = _safe_int(load.get("d_threads"))
    if d_threads == 0 and isinstance(rep.get("threads"), dict):
        d_threads = _safe_int(rep["threads"].get("d_threads"))
    sysd_summary = rep.get("summary") if isinstance(rep.get("summary"), dict) else {}
    if d_threads == 0 and "load" not in rep and sysd_summary:
        d_threads = _safe_int(sysd_summary.get("total_d_state_pids"))

    mem = rep.get("memory") if isinstance(rep.get("memory"), dict) else {}
    dirty_gib = round(_safe_float(mem.get("dirty_gib")), 2)
    mem_avail_gib = round(_safe_float(mem.get("mem_avail_gib")), 2)
    swap_used_pct = round(_safe_float(mem.get("swap_used_pct")), 1)

    psi = rep.get("psi") if isinstance(rep.get("psi"), dict) else {}
    cpu_node = psi.get("cpu")
    cpu_some = cpu_node.get("some") if isinstance(cpu_node, dict) else None
    cpu_psi = _safe_float(cpu_some.get("avg10") if isinstance(cpu_some, dict) else 0.0)
    io_node = psi.get("io")
    io_some = io_node.get("some") if isinstance(io_node, dict) else None
    io_psi = _safe_float(io_some.get("avg10") if isinstance(io_some, dict) else 0.0)
    if "memory" not in psi and isinstance(psi.get("some"), dict):
        mem_psi = _safe_float(psi["some"].get("avg10"))
    else:
        mem_node = psi.get("memory")
        mem_some = mem_node.get("some") if isinstance(mem_node, dict) else None
        mem_psi = _safe_float(mem_some.get("avg10") if isinstance(mem_some, dict) else 0.0)

    disks_raw = rep.get("disks") if isinstance(rep.get("disks"), list) else []
    per_disk: dict[str, dict[str, float]] = {}
    max_util = 0.0
    max_util_dev = "-"
    max_w_await = 0.0
    max_w_await_dev = "-"
    max_aqu = 0.0
    max_aqu_dev = "-"
    for d in disks_raw:
        if not isinstance(d, dict):
            continue
        dev = str(d.get("device") or "unknown")
        util = round(_safe_float(d.get("util_pct")), 1)
        w_await = round(_safe_float(d.get("w_await_ms")), 1)
        aqu = round(_safe_float(d.get("aqu_sz")), 2)
        per_disk[dev] = {"util_pct": util, "w_await_ms": w_await, "aqu_sz": aqu}
        if util > max_util or max_util_dev == "-":
            max_util = util
            max_util_dev = dev
        if w_await > max_w_await or max_w_await_dev == "-":
            max_w_await = w_await
            max_w_await_dev = dev
        if aqu > max_aqu or max_aqu_dev == "-":
            max_aqu = aqu
            max_aqu_dev = dev

    nvme_raw = rep.get("nvme_health") if isinstance(rep.get("nvme_health"), list) else []
    max_nvme_temp: float | None = None
    max_nvme_ctrl: str | None = None
    for n in nvme_raw:
        if not isinstance(n, dict):
            continue
        tc = n.get("temp_c")
        if tc is None or isinstance(tc, bool):
            continue
        val = round(_safe_float(tc), 1)
        if max_nvme_temp is None or val > max_nvme_temp:
            max_nvme_temp = val
            max_nvme_ctrl = str(n.get("controller") or "nvme")
    if max_nvme_temp is None and rep.get("nvme_max_temp_c") is not None and not isinstance(rep.get("nvme_max_temp_c"), bool):
        max_nvme_temp = round(_safe_float(rep.get("nvme_max_temp_c")), 1)
        max_nvme_ctrl = "nvme"

    reaped_child_cpu_pct = round(_safe_float(rep.get("reaped_child_cpu_pct")), 1)
    unaccounted_cpu_pct = round(_safe_float(rep.get("unaccounted_cpu_pct")), 1)

    # sys-net-watch metrics
    isum = rep.get("interfaces_summary") if isinstance(rep.get("interfaces_summary"), dict) else {}
    ifaces_raw = rep.get("interfaces") if isinstance(rep.get("interfaces"), list) else []
    net_rx_kbps = round(sum(_safe_float(r.get("rx_kbps")) for r in ifaces_raw if isinstance(r, dict)), 1)
    net_tx_kbps = round(sum(_safe_float(r.get("tx_kbps")) for r in ifaces_raw if isinstance(r, dict)), 1)
    net_link_errors = round(_safe_float(isum.get("link_errors_delta")), 1)
    net_drops = round(_safe_float(isum.get("drops_delta")), 1)
    sockets_node = rep.get("sockets") if isinstance(rep.get("sockets"), dict) else {}
    tcp_sock = sockets_node.get("tcp") if isinstance(sockets_node.get("tcp"), dict) else {}
    tcp_states = tcp_sock.get("states") if isinstance(tcp_sock.get("states"), dict) else {}
    tcp_estab = round(_safe_float(tcp_states.get("ESTABLISHED")), 1)
    tcp_close_wait = round(_safe_float(tcp_states.get("CLOSE_WAIT")), 1)
    tcp_queue_kib = round(
        (_safe_float(tcp_sock.get("tx_queue_bytes")) + _safe_float(tcp_sock.get("rx_queue_bytes"))) / 1024.0,
        1,
    )
    snmp_node = rep.get("snmp") if isinstance(rep.get("snmp"), dict) else {}
    snmp_tcp = snmp_node.get("tcp") if isinstance(snmp_node.get("tcp"), dict) else {}
    snmp_udp = snmp_node.get("udp") if isinstance(snmp_node.get("udp"), dict) else {}
    tcp_retrans_rate_pct = round(_safe_float(snmp_tcp.get("retrans_rate_pct")), 2)
    tcp_retrans_segs = round(_safe_float(snmp_tcp.get("retrans_segs_delta")), 1)
    udp_rcvbuf_errors = round(_safe_float(snmp_udp.get("rcvbuf_errors_delta")), 1)
    softnet_node = rep.get("softnet") if isinstance(rep.get("softnet"), dict) else {}
    softnet_dropped = round(_safe_float(softnet_node.get("dropped_delta")), 1)
    softnet_squeeze = round(_safe_float(softnet_node.get("time_squeeze_delta")), 1)

    # sys-systemd-watch metrics
    units_mem_pressure = round(_safe_float(sysd_summary.get("units_memory_pressure")), 1)
    units_cpu_throttling = round(_safe_float(sysd_summary.get("units_cpu_throttling")), 1)
    units_io_pressure = round(_safe_float(sysd_summary.get("units_io_pressure")), 1)
    units_crash_loop = round(_safe_float(sysd_summary.get("units_crash_loop")), 1)
    zombie_pids = round(_safe_float(sysd_summary.get("total_zombie_pids")), 1)
    sysd_prob = rep.get("problem_units") if isinstance(rep.get("problem_units"), list) else []
    sysd_top_cpu = rep.get("top_cpu") if isinstance(rep.get("top_cpu"), list) else []
    sysd_top_mem = rep.get("top_memory") if isinstance(rep.get("top_memory"), list) else []
    sysd_top_io = rep.get("top_io") if isinstance(rep.get("top_io"), list) else []
    max_unit_cpu_pct = round(
        max((_safe_float(u.get("cpu_pct")) for u in (sysd_top_cpu + sysd_prob) if isinstance(u, dict)), default=0.0),
        1,
    )
    max_unit_throttled_pct = round(
        max((_safe_float(u.get("cpu_throttled_pct")) for u in (sysd_top_cpu + sysd_prob) if isinstance(u, dict)), default=0.0),
        1,
    )
    max_unit_mem_mib = round(
        max((_safe_float(u.get("memory_current_mib")) for u in (sysd_top_mem + sysd_prob) if isinstance(u, dict)), default=0.0),
        1,
    )
    max_unit_io_mibs = round(
        max((_safe_float(u.get("io_total_mibs")) for u in (sysd_top_io + sysd_prob) if isinstance(u, dict)), default=0.0),
        2,
    )
    journal_node = rep.get("journal") if isinstance(rep.get("journal"), dict) else {}
    journal_growth_kibs = round(_safe_float(journal_node.get("growth_rate_kibs")), 2)
    journal_total_mib = round(_safe_float(journal_node.get("total_mib")), 2)

    # sys-crash-triage metrics (boot-history records)
    crash_unclean = rep.get("unclean_evidence") if isinstance(rep.get("unclean_evidence"), dict) else {}
    crash_hw = rep.get("hardware_reset") if isinstance(rep.get("hardware_reset"), dict) else {}
    crash_sigs = rep.get("signatures") if isinstance(rep.get("signatures"), dict) else {}
    crash_trans = rep.get("transition") if isinstance(rep.get("transition"), dict) else {}
    crash_cap = rep.get("crash_capture") if isinstance(rep.get("crash_capture"), dict) else {}
    crash_edac = crash_cap.get("edac") if isinstance(crash_cap.get("edac"), dict) else {}
    unclean_pct = 100.0 if crash_unclean.get("is_unclean") is True else 0.0
    hw_reset_class = str(crash_hw.get("reset_class") or "NONE")
    hw_reset_pct = 100.0 if hw_reset_class not in ("NONE", "SOFTWARE_SHUTDOWN", "ACPI_TRANSITION") else 0.0
    fatal_cats = crash_sigs.get("fatal_categories")
    fatal_categories = float(len(fatal_cats)) if isinstance(fatal_cats, list) else 0.0
    context_cats = crash_sigs.get("context_categories")
    context_categories = float(len(context_cats)) if isinstance(context_cats, list) else 0.0
    kernel_change_pct = 100.0 if crash_trans.get("kernel_changed") is True else 0.0
    downtime_sec = round(max(0.0, _safe_float(crash_trans.get("downtime_sec"))), 1)
    edac_ce = round(_safe_float(crash_edac.get("total_ce")), 1)
    edac_ue = round(_safe_float(crash_edac.get("total_ue")), 1)

    ts = str(rep.get("timestamp") or "")
    return {
        "timestamp": ts,
        "verdict": {
            "bottleneck": bottleneck,
            "productivity": productivity,
            "is_issue": is_issue,
        },
        "cpu_busy_pct": cpu_busy,
        "cpu_wa_pct": cpu_wa,
        "load1": load1,
        "d_threads": float(d_threads),
        "dirty_gib": dirty_gib,
        "mem_avail_gib": mem_avail_gib,
        "swap_used_pct": swap_used_pct,
        "max_disk_util_pct": max_util,
        "max_disk_util_dev": max_util_dev,
        "max_w_await_ms": max_w_await,
        "max_w_await_dev": max_w_await_dev,
        "max_aqu_sz": max_aqu,
        "max_aqu_dev": max_aqu_dev,
        "io_psi_some10": round(io_psi, 1),
        "mem_psi_some10": round(mem_psi, 1),
        "cpu_psi_some10": round(cpu_psi, 1),
        "reaped_child_cpu_pct": reaped_child_cpu_pct,
        "unaccounted_cpu_pct": unaccounted_cpu_pct,
        "net_rx_kbps": net_rx_kbps,
        "net_tx_kbps": net_tx_kbps,
        "net_link_errors": net_link_errors,
        "net_drops": net_drops,
        "tcp_retrans_rate_pct": tcp_retrans_rate_pct,
        "tcp_retrans_segs": tcp_retrans_segs,
        "tcp_estab": tcp_estab,
        "tcp_close_wait": tcp_close_wait,
        "tcp_queue_kib": tcp_queue_kib,
        "udp_rcvbuf_errors": udp_rcvbuf_errors,
        "softnet_dropped": softnet_dropped,
        "softnet_squeeze": softnet_squeeze,
        "units_mem_pressure": units_mem_pressure,
        "units_cpu_throttling": units_cpu_throttling,
        "units_io_pressure": units_io_pressure,
        "units_crash_loop": units_crash_loop,
        "zombie_pids": zombie_pids,
        "max_unit_cpu_pct": max_unit_cpu_pct,
        "max_unit_throttled_pct": max_unit_throttled_pct,
        "max_unit_mem_mib": max_unit_mem_mib,
        "max_unit_io_mibs": max_unit_io_mibs,
        "journal_growth_kibs": journal_growth_kibs,
        "journal_total_mib": journal_total_mib,
        "unclean_pct": unclean_pct,
        "hw_reset_pct": hw_reset_pct,
        "fatal_categories": fatal_categories,
        "context_categories": context_categories,
        "kernel_change_pct": kernel_change_pct,
        "downtime_sec": downtime_sec,
        "edac_ce": edac_ce,
        "edac_ue": edac_ue,
        "per_disk": per_disk,
        "max_nvme_temp_c": max_nvme_temp,
        "max_nvme_ctrl": max_nvme_ctrl,
    }


def _compute_cohort_averages(
    extracted: list[dict[str, Any]],
    metrics: tuple[tuple[str, int], ...] = _DIFF_METRICS,
) -> dict[str, float]:
    n = len(extracted)
    if n == 0:
        return {k: 0.0 for k, _ in metrics}
    return {
        key: round(sum(item[key] for item in extracted) / n, digits)
        for key, digits in metrics
    }


def _compute_metric_deltas(
    before: dict[str, Any],
    after: dict[str, Any],
    metrics: tuple[tuple[str, int], ...] = _DIFF_METRICS,
) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for key, digits in metrics:
        b = round(float(before[key]), digits)
        a = round(float(after[key]), digits)
        out[key] = {"before": b, "after": a, "delta": round(a - b, digits)}
    return out


def _summarize_extracted_log(
    extracted: list[dict[str, Any]],
    corrupt: list[dict[str, Any]],
    source_tool: str = "sys-investigate",
) -> dict[str, Any]:
    n = len(extracted)
    first_ts = extracted[0]["timestamp"] if n else ""
    last_ts = extracted[-1]["timestamp"] if n else ""
    t0 = _parse_iso_timestamp(first_ts)
    t1 = _parse_iso_timestamp(last_ts)
    span_sec = round((t1 - t0).total_seconds(), 1) if (t0 is not None and t1 is not None) else None

    bn_counts: Counter[str] = Counter()
    pr_counts: Counter[str] = Counter()
    issue_count = 0
    for item in extracted:
        v = item["verdict"]
        bn_counts[v["bottleneck"]] += 1
        pr_counts[v["productivity"]] += 1
        if v["is_issue"]:
            issue_count += 1

    def _peak_max(key: str, dev_key: str | None = None) -> dict[str, Any]:
        best = max(extracted, key=lambda x: x[key])
        res: dict[str, Any] = {"value": best[key], "timestamp": best["timestamp"]}
        if dev_key:
            res["device"] = best[dev_key]
        return res

    metrics = _metrics_for_source(source_tool)
    if source_tool in ("sys-net-watch", "sys-crash-triage"):
        peaks = {key: _peak_max(key) for key, _ in metrics}
    elif source_tool == "sys-systemd-watch":
        peaks = {key: _peak_max(key) for key, _ in metrics}
        peaks["d_threads"] = {
            "value": int(peaks["d_threads"]["value"]),
            "timestamp": peaks["d_threads"]["timestamp"],
        }
        peaks["zombie_pids"] = {
            "value": int(peaks["zombie_pids"]["value"]),
            "timestamp": peaks["zombie_pids"]["timestamp"],
        }
    else:
        min_avail = min(extracted, key=lambda x: x["mem_avail_gib"])
        peaks = {
            "dirty_gib": _peak_max("dirty_gib"),
            "w_await_ms": _peak_max("max_w_await_ms", "max_w_await_dev"),
            "disk_util_pct": _peak_max("max_disk_util_pct", "max_disk_util_dev"),
            "aqu_sz": _peak_max("max_aqu_sz", "max_aqu_dev"),
            "cpu_busy_pct": _peak_max("cpu_busy_pct"),
            "cpu_wa_pct": _peak_max("cpu_wa_pct"),
            "load1": _peak_max("load1"),
            "d_threads": {
                "value": int(max(extracted, key=lambda x: x["d_threads"])["d_threads"]),
                "timestamp": max(extracted, key=lambda x: x["d_threads"])["timestamp"],
            },
            "min_mem_avail_gib": {"value": min_avail["mem_avail_gib"], "timestamp": min_avail["timestamp"]},
            "swap_used_pct": _peak_max("swap_used_pct"),
            "io_psi_some10": _peak_max("io_psi_some10"),
        }
        if source_tool == "sys-cpu-triage":
            peaks["reaped_child_cpu_pct"] = _peak_max("reaped_child_cpu_pct")
            peaks["unaccounted_cpu_pct"] = _peak_max("unaccounted_cpu_pct")
            peaks["cpu_psi_some10"] = _peak_max("cpu_psi_some10")
        nvme_samples = [x for x in extracted if x["max_nvme_temp_c"] is not None]
        if nvme_samples:
            hot = max(nvme_samples, key=lambda x: float(x["max_nvme_temp_c"]))
            peaks["nvme_temp_c"] = {
                "value": hot["max_nvme_temp_c"],
                "controller": hot["max_nvme_ctrl"],
                "timestamp": hot["timestamp"],
            }

    return {
        "snapshot_count": n,
        "corrupt_line_count": len(corrupt),
        "corrupt_lines": corrupt[:10],
        "time_range": {"first": first_ts, "last": last_ts, "span_sec": span_sec},
        "issue_count": issue_count,
        "issue_rate_pct": round(100.0 * issue_count / n, 1) if n else 0.0,
        "verdict_distribution": {
            "bottleneck": dict(sorted(bn_counts.items())),
            "productivity": dict(sorted(pr_counts.items())),
        },
        "averages": _compute_cohort_averages(extracted, metrics=metrics),
        "peaks": peaks,
    }


def _compute_disk_cohort_deltas(
    baseline: list[dict[str, Any]],
    recent: list[dict[str, Any]],
    all_target: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    devs: set[str] = set()
    for grp in (baseline, recent, all_target):
        for item in grp:
            devs.update(item["per_disk"].keys())

    rows: list[dict[str, Any]] = []
    for dev in sorted(devs):
        b_vals = [x["per_disk"][dev] for x in baseline if dev in x["per_disk"]]
        r_vals = [x["per_disk"][dev] for x in recent if dev in x["per_disk"]]
        t_vals = [x["per_disk"][dev] for x in all_target if dev in x["per_disk"]]
        b_util = round(sum(v["util_pct"] for v in b_vals) / len(b_vals), 1) if b_vals else 0.0
        r_util = round(sum(v["util_pct"] for v in r_vals) / len(r_vals), 1) if r_vals else 0.0
        b_wait = round(sum(v["w_await_ms"] for v in b_vals) / len(b_vals), 1) if b_vals else 0.0
        r_wait = round(sum(v["w_await_ms"] for v in r_vals) / len(r_vals), 1) if r_vals else 0.0
        peak_util = max((v["util_pct"] for v in t_vals), default=0.0)
        peak_wait = max((v["w_await_ms"] for v in t_vals), default=0.0)
        peak_aqu = max((v["aqu_sz"] for v in t_vals), default=0.0)
        rows.append(
            {
                "device": dev,
                "baseline_avg_util_pct": b_util,
                "recent_avg_util_pct": r_util,
                "util_delta_pct": round(r_util - b_util, 1),
                "baseline_avg_w_await_ms": b_wait,
                "recent_avg_w_await_ms": r_wait,
                "w_await_delta_ms": round(r_wait - b_wait, 1),
                "peak_util_pct": peak_util,
                "peak_w_await_ms": peak_wait,
                "peak_aqu_sz": peak_aqu,
            }
        )
    rows.sort(
        key=lambda r: (abs(r["w_await_delta_ms"]), abs(r["util_delta_pct"]), r["peak_util_pct"]),
        reverse=True,
    )
    return rows


def _collect_recurring_offenders(snapshots: list[dict[str, Any]], top_n: int = 10) -> dict[str, Any]:
    wchan_totals: Counter[str] = Counter()
    d_comms: Counter[str] = Counter()
    io_comms: Counter[str] = Counter()
    cpu_comms: Counter[str] = Counter()
    mem_grower_comms: Counter[str] = Counter()
    oom_risk_comms: Counter[str] = Counter()
    overlap_groups: Counter[str] = Counter()
    cpu_workloads: Counter[str] = Counter()
    net_ifaces: Counter[str] = Counter()
    systemd_units: Counter[str] = Counter()
    crash_fatal: Counter[str] = Counter()
    crash_resets: Counter[str] = Counter()

    for rep in snapshots:
        sigs = rep.get("signatures")
        if isinstance(sigs, dict) and isinstance(sigs.get("fatal_categories"), list):
            for cat in sigs["fatal_categories"]:
                crash_fatal[str(cat)] += 1
        hw = rep.get("hardware_reset")
        if isinstance(hw, dict) and hw.get("reset_class") not in (None, "NONE"):
            crash_resets[str(hw["reset_class"])] += 1
        wchans = rep.get("d_state_wchans")
        if isinstance(wchans, dict):
            for k, v in wchans.items():
                wchan_totals[str(k)] += _safe_int(v)
        for row in rep.get("d_state_top") or []:
            if isinstance(row, dict) and row.get("comm"):
                d_comms[str(row["comm"])] += max(1, _safe_int(row.get("threads"), 1))
        for row in rep.get("top_io") or []:
            if isinstance(row, dict) and row.get("comm"):
                io_comms[str(row["comm"])] += 1
        for row in rep.get("top_cpu") or []:
            if isinstance(row, dict) and row.get("comm") and _safe_float(row.get("cpu_pct")) >= 20.0:
                cpu_comms[str(row["comm"])] += 1
        for row in rep.get("top_growers") or []:
            if isinstance(row, dict) and row.get("comm"):
                mem_grower_comms[str(row["comm"])] += 1
        for row in rep.get("top_oom_risk") or []:
            if isinstance(row, dict) and row.get("comm") and _safe_int(row.get("oom_score")) >= 500:
                oom_risk_comms[str(row["comm"])] += 1
        for o in rep.get("overlapping_workloads") or []:
            if isinstance(o, dict) and o.get("group"):
                overlap_groups[str(o["group"])] += 1
        for w in rep.get("workloads") or []:
            if isinstance(w, dict) and w.get("workload"):
                if (
                    bool(w.get("is_issue"))
                    or _safe_float(w.get("cpu_pct_total")) >= 20.0
                    or _safe_float(w.get("child_cpu_pct_total")) >= 20.0
                ):
                    cpu_workloads[str(w["workload"])] += 1
        for iface_row in rep.get("interfaces") or []:
            if isinstance(iface_row, dict) and iface_row.get("iface"):
                bad_cnt = (
                    _safe_int(iface_row.get("rx_errs_delta"))
                    + _safe_int(iface_row.get("tx_errs_delta"))
                    + _safe_int(iface_row.get("rx_drop_delta"))
                    + _safe_int(iface_row.get("tx_drop_delta"))
                )
                if bad_cnt > 0:
                    net_ifaces[str(iface_row["iface"])] += 1
        for unit_row in rep.get("problem_units") or []:
            if isinstance(unit_row, dict) and unit_row.get("unit"):
                systemd_units[str(unit_row["unit"])] += 1

    return {
        "d_state_wchans": dict(wchan_totals.most_common(top_n)),
        "d_state_comms": [{"comm": c, "hits": n} for c, n in d_comms.most_common(top_n)],
        "io_comms": [{"comm": c, "snapshots": n} for c, n in io_comms.most_common(top_n)],
        "cpu_comms": [{"comm": c, "snapshots": n} for c, n in cpu_comms.most_common(top_n)],
        "mem_grower_comms": [{"comm": c, "snapshots": n} for c, n in mem_grower_comms.most_common(top_n)],
        "oom_risk_comms": [{"comm": c, "snapshots": n} for c, n in oom_risk_comms.most_common(top_n)],
        "overlapping_groups": [{"group": g, "snapshots": n} for g, n in overlap_groups.most_common(top_n)],
        "cpu_workloads": [{"workload": w, "snapshots": n} for w, n in cpu_workloads.most_common(top_n)],
        "net_ifaces": [{"iface": i, "snapshots": n} for i, n in net_ifaces.most_common(top_n)],
        "systemd_units": [{"unit": u, "snapshots": n} for u, n in systemd_units.most_common(top_n)],
        "crash_fatal_categories": [{"category": c, "snapshots": n} for c, n in crash_fatal.most_common(top_n)],
        "crash_reset_classes": [{"reset_class": c, "snapshots": n} for c, n in crash_resets.most_common(top_n)],
    }


def classify_log_trend(
    comparison_mode: str,
    snapshot_count: int,
    earliest: dict[str, Any],
    latest: dict[str, Any],
    baseline_issue_rate_pct: float,
    recent_issue_rate_pct: float,
    avg_deltas: dict[str, dict[str, float]],
    peaks: dict[str, Any],
    source_tool: str = "sys-investigate",
) -> dict[str, Any]:
    """Classify overall health trend across a JSONL telemetry log or baseline-vs-target pair."""
    earliest_issue = bool(earliest["verdict"]["is_issue"])
    latest_issue = bool(latest["verdict"]["is_issue"])
    issue_rate_delta = round(recent_issue_rate_pct - baseline_issue_rate_pct, 1)

    reasons: list[str] = []
    recommendations: list[str] = []

    if comparison_mode == "single_file" and snapshot_count == 1:
        if latest_issue:
            status = "SINGLE_SNAPSHOT_ISSUE"
            reasons.append(
                f"Single snapshot recorded an active issue: {latest['verdict']['bottleneck']} / "
                f"{latest['verdict']['productivity']}."
            )
            recommendations.append(
                "Capture additional snapshots with --append-log or run live --progress-check to confirm persistence."
            )
        else:
            status = "SINGLE_SNAPSHOT_HEALTHY"
            reasons.append(
                f"Single snapshot was healthy ({latest['verdict']['bottleneck']} / "
                f"{latest['verdict']['productivity']}); trend requires >=2 snapshots."
            )
            recommendations.append("No immediate intervention needed.")
        return {
            "status": status,
            "is_issue": latest_issue,
            "reasons": reasons,
            "recommendations": recommendations,
        }

    # Check material metric degradation between baseline and recent cohorts.
    degradation_signals: list[str] = []
    if source_tool == "sys-net-watch":
        if (d := avg_deltas["net_link_errors"])["delta"] >= 1.0 and d["after"] >= 1.0:
            degradation_signals.append(f"avg link errors rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["net_drops"])["delta"] >= 5.0 and d["after"] >= 5.0:
            degradation_signals.append(f"avg NIC drops rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["tcp_retrans_rate_pct"])["delta"] >= 1.0 and d["after"] >= 2.0:
            degradation_signals.append(f"avg TCP retrans rate rose {d['before']:.2f}% -> {d['after']:.2f}%")
        if (d := avg_deltas["softnet_dropped"])["delta"] >= 5.0 and d["after"] >= 5.0:
            degradation_signals.append(f"avg softnet drops rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["tcp_close_wait"])["delta"] >= 20.0 and d["after"] >= 50.0:
            degradation_signals.append(f"avg CLOSE_WAIT sockets rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["udp_rcvbuf_errors"])["delta"] >= 5.0 and d["after"] >= 5.0:
            degradation_signals.append(f"avg UDP rcvbuf errors rose {d['before']:.1f} -> {d['after']:.1f}")
    elif source_tool == "sys-crash-triage":
        if (d := avg_deltas["unclean_pct"])["delta"] >= 25.0 and d["after"] >= 50.0:
            degradation_signals.append(f"unclean-reboot share rose {d['before']:.1f}% -> {d['after']:.1f}%")
        if (d := avg_deltas["hw_reset_pct"])["delta"] >= 25.0 and d["after"] >= 50.0:
            degradation_signals.append(f"hardware-reset share rose {d['before']:.1f}% -> {d['after']:.1f}%")
        if (d := avg_deltas["fatal_categories"])["delta"] >= 0.5 and d["after"] >= 1.0:
            degradation_signals.append(f"avg fatal signature categories rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["edac_ue"])["delta"] >= 1.0 and d["after"] >= 1.0:
            degradation_signals.append(f"avg EDAC uncorrectable errors rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["edac_ce"])["delta"] >= 10.0 and d["after"] >= 10.0:
            degradation_signals.append(f"avg EDAC correctable errors rose {d['before']:.1f} -> {d['after']:.1f}")
    elif source_tool == "sys-systemd-watch":
        if (d := avg_deltas["units_mem_pressure"])["delta"] >= 1.0 and d["after"] >= 1.0:
            degradation_signals.append(f"avg units under memory pressure rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["units_cpu_throttling"])["delta"] >= 1.0 and d["after"] >= 1.0:
            degradation_signals.append(f"avg throttled units rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["units_io_pressure"])["delta"] >= 1.0 and d["after"] >= 1.0:
            degradation_signals.append(f"avg units under I/O pressure rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["units_crash_loop"])["delta"] >= 1.0 and d["after"] >= 1.0:
            degradation_signals.append(f"avg crash-looping units rose {d['before']:.1f} -> {d['after']:.1f}")
        if (d := avg_deltas["max_unit_throttled_pct"])["delta"] >= 15.0 and d["after"] >= 25.0:
            degradation_signals.append(f"avg peak unit throttling rose {d['before']:.1f}% -> {d['after']:.1f}%")
        if (d := avg_deltas["journal_growth_kibs"])["delta"] >= 256.0 and d["after"] >= 512.0:
            degradation_signals.append(f"avg journal growth rose {d['before']:.1f} -> {d['after']:.1f} KiB/s")
        if (d := avg_deltas["zombie_pids"])["delta"] >= 5.0 and d["after"] >= 10.0:
            degradation_signals.append(f"avg zombie PIDs rose {d['before']:.1f} -> {d['after']:.1f}")
    else:
        d_dirty = avg_deltas["dirty_gib"]
        if d_dirty["delta"] >= 1.5 and d_dirty["after"] >= 2.0:
            degradation_signals.append(f"avg dirty backlog rose {d_dirty['before']:.2f} -> {d_dirty['after']:.2f} GiB")
        d_wait = avg_deltas["max_w_await_ms"]
        if d_wait["delta"] >= 50.0 and d_wait["after"] >= 50.0:
            degradation_signals.append(f"avg peak w_await rose {d_wait['before']:.1f} -> {d_wait['after']:.1f} ms")
        d_util = avg_deltas["max_disk_util_pct"]
        if d_util["delta"] >= 20.0 and d_util["after"] >= 85.0:
            degradation_signals.append(f"avg peak disk util rose {d_util['before']:.1f}% -> {d_util['after']:.1f}%")
        d_wa = avg_deltas["cpu_wa_pct"]
        if d_wa["delta"] >= 15.0 and d_wa["after"] >= 20.0:
            degradation_signals.append(f"avg CPU iowait rose {d_wa['before']:.1f}% -> {d_wa['after']:.1f}%")
        d_mem = avg_deltas["mem_avail_gib"]
        if d_mem["delta"] <= -4.0 and d_mem["after"] < 2.0:
            degradation_signals.append(f"avg available memory dropped {d_mem['before']:.2f} -> {d_mem['after']:.2f} GiB")
        d_dth = avg_deltas["d_threads"]
        if d_dth["delta"] >= 8.0 and d_dth["after"] >= 12.0:
            degradation_signals.append(f"avg D-state threads rose {d_dth['before']:.1f} -> {d_dth['after']:.1f}")
        d_swap = avg_deltas["swap_used_pct"]
        if d_swap["delta"] >= 15.0 and d_swap["after"] >= 25.0:
            degradation_signals.append(f"avg swap usage rose {d_swap['before']:.1f}% -> {d_swap['after']:.1f}%")
        d_mpsi = avg_deltas["mem_psi_some10"]
        if d_mpsi["delta"] >= 15.0 and d_mpsi["after"] >= 20.0:
            degradation_signals.append(f"avg memory PSI some10 rose {d_mpsi['before']:.1f}% -> {d_mpsi['after']:.1f}%")
        if source_tool == "sys-cpu-triage":
            if (d := avg_deltas["reaped_child_cpu_pct"])["delta"] >= 50.0 and d["after"] >= 100.0:
                degradation_signals.append(f"avg reaped-child CPU rose {d['before']:.1f}% -> {d['after']:.1f}%")
            if (d := avg_deltas["unaccounted_cpu_pct"])["delta"] >= 50.0 and d["after"] >= 100.0:
                degradation_signals.append(f"avg unaccounted CPU rose {d['before']:.1f}% -> {d['after']:.1f}%")
            if (d := avg_deltas["cpu_psi_some10"])["delta"] >= 15.0 and d["after"] >= 25.0:
                degradation_signals.append(f"avg CPU PSI some10 rose {d['before']:.1f}% -> {d['after']:.1f}%")

    if (
        (not earliest_issue and latest_issue)
        or (issue_rate_delta >= 20.0 and recent_issue_rate_pct > 0.0)
        or bool(degradation_signals)
    ):
        status = "DEGRADING"
    elif latest_issue and (baseline_issue_rate_pct >= 50.0 or earliest_issue):
        status = "PERSISTENT_ISSUE"
    elif latest_issue:
        status = "DEGRADING"
    elif (baseline_issue_rate_pct > 0.0 or earliest_issue) and recent_issue_rate_pct < baseline_issue_rate_pct and recent_issue_rate_pct < 50.0:
        status = "RECOVERING"
    elif recent_issue_rate_pct >= 25.0 or baseline_issue_rate_pct >= 25.0:
        status = "INTERMITTENT_ISSUES"
    else:
        status = "STABLE_HEALTHY"

    is_issue = (
        latest_issue
        or status in ("DEGRADING", "PERSISTENT_ISSUE")
        or (status == "INTERMITTENT_ISSUES" and recent_issue_rate_pct >= 50.0)
    )

    reasons.append(
        f"Issue rate shifted {baseline_issue_rate_pct:.1f}% -> {recent_issue_rate_pct:.1f}% "
        f"(latest={latest['verdict']['bottleneck']}/{latest['verdict']['productivity']})."
    )
    if degradation_signals:
        reasons.append("Degradation signals: " + "; ".join(degradation_signals) + ".")
    if source_tool == "sys-net-watch":
        if (
            peaks["net_link_errors"]["value"] > 0
            or peaks["net_drops"]["value"] > 0
            or peaks["tcp_retrans_rate_pct"]["value"] >= 1.0
        ):
            reasons.append(
                f"Observed peaks: link_errs={peaks['net_link_errors']['value']:.0f}, "
                f"drops={peaks['net_drops']['value']:.0f}, "
                f"retrans={peaks['tcp_retrans_rate_pct']['value']:.2f}%."
            )
    elif source_tool == "sys-crash-triage":
        if (
            peaks["unclean_pct"]["value"] > 0
            or peaks["fatal_categories"]["value"] > 0
            or peaks["edac_ue"]["value"] > 0
        ):
            reasons.append(
                f"Observed peaks: unclean={peaks['unclean_pct']['value']:.0f}%, "
                f"fatal_categories={peaks['fatal_categories']['value']:.0f}, "
                f"edac_ue={peaks['edac_ue']['value']:.0f}, "
                f"max_downtime={peaks['downtime_sec']['value']:.0f}s."
            )
    elif source_tool == "sys-systemd-watch":
        if (
            peaks["max_unit_throttled_pct"]["value"] >= 20.0
            or peaks["journal_growth_kibs"]["value"] >= 256.0
            or peaks["units_crash_loop"]["value"] > 0
        ):
            reasons.append(
                f"Observed peaks: unit_cpu={peaks['max_unit_cpu_pct']['value']:.1f}%, "
                f"throttled={peaks['max_unit_throttled_pct']['value']:.1f}%, "
                f"journal_growth={peaks['journal_growth_kibs']['value']:.1f} KiB/s."
            )
    else:
        if peaks["dirty_gib"]["value"] >= 2.0 or peaks["w_await_ms"]["value"] >= 100.0:
            reasons.append(
                f"Observed peaks: dirty={peaks['dirty_gib']['value']:.2f} GiB, "
                f"w_await={peaks['w_await_ms']['value']:.1f} ms ({peaks['w_await_ms'].get('device', '-')}), "
                f"util={peaks['disk_util_pct']['value']:.1f}%."
            )

    if status == "DEGRADING":
        if source_tool == "sys-net-watch":
            recommendations.append(
                "Network health is degrading across the sampled log; inspect interface drops/link errors, TCP retransmits, and socket queues."
            )
        elif source_tool == "sys-crash-triage":
            recommendations.append(
                "Reboot/crash history is degrading across the logged boots; review recurring fatal signatures and reset classes, enable kdump/rasdaemon, and check PSU, thermals, and BIOS stability."
            )
        elif source_tool == "sys-systemd-watch":
            recommendations.append(
                "Systemd cgroup health is degrading across the sampled log; inspect flagged units, CPU throttling, memory pressure, and journal bursts."
            )
        else:
            recommendations.append(
                "Performance is degrading across the sampled log; inspect peak writers, D-state wchans, and serialize heavy disk workloads."
            )
    elif status == "PERSISTENT_ISSUE":
        if source_tool == "sys-net-watch":
            recommendations.append(
                "Network faults persisted across both baseline and recent windows; inspect recurring interfaces, softnet drops, and peer connectivity."
            )
        elif source_tool == "sys-crash-triage":
            recommendations.append(
                "Unclean reboots or crash signatures persisted across both windows; correlate recurring reset classes with hardware (PSU, thermals, RAM/EXPO) and kernel changes."
            )
        elif source_tool == "sys-systemd-watch":
            recommendations.append(
                "Unit cgroup pressure or crash loops persisted across both windows; inspect recurring problem units with systemctl/journalctl."
            )
        else:
            recommendations.append(
                "Bottleneck persisted across both baseline and recent windows; throttle concurrent I/O/CPU jobs (e.g. sys-io-guard) and inspect recurring offenders."
            )
    elif status == "RECOVERING":
        recommendations.append(
            "Recent window shows recovery from earlier issues; continue monitoring briefly to confirm stability."
        )
    elif status == "INTERMITTENT_ISSUES":
        recommendations.append(
            "Intermittent spikes occurred during the log window; correlate spike timestamps with scheduled builds or cron jobs."
        )
    else:
        recommendations.append("No immediate intervention needed.")

    if is_issue and "No immediate intervention needed." in recommendations:
        recommendations = [
            "Active or degrading issue detected in telemetry log; inspect top recurring offenders and peak metrics above."
        ]

    return {
        "status": status,
        "is_issue": is_issue,
        "reasons": reasons,
        "recommendations": recommendations,
    }


def diff_jsonl_logs(
    log_path: str | Path,
    baseline_path: str | Path | None = None,
    window: int | None = None,
    top_n: int = 10,
) -> dict[str, Any]:
    """Analyze trends across a JSONL log file or diff a baseline log against a target log."""
    if window is not None and window < 1:
        raise ValueError("--diff-window N must be >= 1")

    target_paths = resolve_log_paths(log_path)
    target_raw, target_corrupt = _load_jsonl_paths(target_paths)
    if not target_raw:
        raise ValueError(
            f"no valid snapshots found in {log_path} (corrupt_lines={len(target_corrupt)})"
        )
    source_tool = _detect_log_source_tool(target_raw)
    effective_tool = source_tool

    baseline_summary: dict[str, Any] | None = None
    baseline_paths: list[Path] | None = None
    base_ext: list[dict[str, Any]] = []
    base_corrupt: list[dict[str, Any]] = []
    if baseline_path is not None:
        comparison_mode = "two_file"
        baseline_paths = resolve_log_paths(baseline_path)
        base_raw, base_corrupt = _load_jsonl_paths(baseline_paths)
        if not base_raw:
            raise ValueError(
                f"no valid snapshots found in baseline {baseline_path} (corrupt_lines={len(base_corrupt)})"
            )
        base_tool = _detect_log_source_tool(base_raw)
        if base_tool != source_tool:
            effective_tool = "mixed"
        base_ext = [_extract_snapshot_metrics(r) for r in base_raw]
        baseline_summary = _summarize_extracted_log(base_ext, base_corrupt, source_tool=effective_tool)

    metrics = _metrics_for_source(effective_tool)
    target_ext = [_extract_snapshot_metrics(r) for r in target_raw]
    target_summary = _summarize_extracted_log(target_ext, target_corrupt, source_tool=effective_tool)

    if baseline_path is not None:
        if window is not None:
            baseline_cohort = base_ext[-window:]
            recent_cohort = target_ext[-window:]
            baseline_label = f"baseline_last_{len(baseline_cohort)}"
            recent_label = f"target_last_{len(recent_cohort)}"
        else:
            baseline_cohort = base_ext
            recent_cohort = target_ext
            baseline_label = f"baseline_all_{len(baseline_cohort)}"
            recent_label = f"target_all_{len(recent_cohort)}"

        before_snap = base_ext[-1]
        after_snap = target_ext[-1]
        before_label = "baseline_latest"
        after_label = "target_latest"
    else:
        comparison_mode = "single_file"
        n = len(target_ext)
        if n == 1:
            baseline_cohort = target_ext
            recent_cohort = target_ext
            baseline_label = "single_snapshot"
            recent_label = "single_snapshot"
        elif window is not None:
            if n > window:
                recent_cohort = target_ext[-window:]
                baseline_cohort = target_ext[max(0, n - 2 * window) : n - window]
            else:
                mid = max(1, n // 2)
                baseline_cohort = target_ext[:mid]
                recent_cohort = target_ext[mid:]
            baseline_label = f"prior_{len(baseline_cohort)}"
            recent_label = f"last_{len(recent_cohort)}"
        else:
            mid = n // 2
            baseline_cohort = target_ext[:mid]
            recent_cohort = target_ext[mid:]
            baseline_label = f"early_half_{len(baseline_cohort)}"
            recent_label = f"late_half_{len(recent_cohort)}"

        before_snap = target_ext[0]
        after_snap = target_ext[-1]
        before_label = "earliest"
        after_label = "latest"

    b_avg = _compute_cohort_averages(baseline_cohort, metrics=metrics)
    r_avg = _compute_cohort_averages(recent_cohort, metrics=metrics)
    avg_deltas = _compute_metric_deltas(b_avg, r_avg, metrics=metrics)

    b_issue_rate = round(
        100.0 * sum(1 for x in baseline_cohort if x["verdict"]["is_issue"]) / len(baseline_cohort),
        1,
    )
    r_issue_rate = round(
        100.0 * sum(1 for x in recent_cohort if x["verdict"]["is_issue"]) / len(recent_cohort),
        1,
    )

    disk_deltas = _compute_disk_cohort_deltas(baseline_cohort, recent_cohort, target_ext)
    offenders = _collect_recurring_offenders(target_raw, top_n=top_n)
    verdict = classify_log_trend(
        comparison_mode=comparison_mode,
        snapshot_count=len(target_ext),
        earliest=before_snap,
        latest=after_snap,
        baseline_issue_rate_pct=b_issue_rate,
        recent_issue_rate_pct=r_issue_rate,
        avg_deltas=avg_deltas,
        peaks=target_summary["peaks"],
        source_tool=effective_tool,
    )

    rep: dict[str, Any] = {
        "mode": "diff_log",
        "version": VERSION,
        "comparison_mode": comparison_mode,
        "source_tool": effective_tool,
        "log_path": str(log_path),
        "matched_files": [str(p) for p in target_paths],
        "baseline_path": str(baseline_path) if baseline_path is not None else None,
        "window_requested": window,
        "verdict": verdict,
        "summary": target_summary,
        "baseline_summary": baseline_summary,
        "earliest_vs_latest": {
            "before_label": before_label,
            "after_label": after_label,
            "before_timestamp": before_snap["timestamp"],
            "after_timestamp": after_snap["timestamp"],
            "before_verdict": before_snap["verdict"],
            "after_verdict": after_snap["verdict"],
            "deltas": _compute_metric_deltas(before_snap, after_snap, metrics=metrics),
        },
        "window_diff": {
            "baseline_label": baseline_label,
            "recent_label": recent_label,
            "baseline_count": len(baseline_cohort),
            "recent_count": len(recent_cohort),
            "baseline_issue_rate_pct": b_issue_rate,
            "recent_issue_rate_pct": r_issue_rate,
            "issue_rate_delta_pct": round(r_issue_rate - b_issue_rate, 1),
            "avg_deltas": avg_deltas,
            "disk_deltas": disk_deltas,
        },
        "recurring_offenders": offenders,
    }
    if baseline_paths is not None:
        rep["baseline_matched_files"] = [str(p) for p in baseline_paths]
    return rep


def _fmt_signed(val: float, digits: int = 1) -> str:
    sign = "+" if val >= 0 else ""
    return f"{sign}{val:.{digits}f}"


def render_diff_text(rep: dict[str, Any], markdown: bool = False) -> str:
    """Format a JSONL log diff & trend report in plain text or Markdown."""
    v = rep["verdict"]
    s = rep["summary"]
    evl = rep["earliest_vs_latest"]
    wd = rep["window_diff"]
    peaks = s["peaks"]
    h = (lambda title: f"## {title}") if markdown else (lambda title: f"=== {title} ===")

    lines: list[str] = []
    title_prefix = "# " if markdown else ""
    if rep["baseline_path"]:
        lines.append(
            f"{title_prefix}Log Trend Diff: {rep['baseline_path']} -> {rep['log_path']}"
        )
    else:
        lines.append(f"{title_prefix}Log Trend Summary: {rep['log_path']}")
    lines.append(f"Trend Status: {v['status']} (issue={'YES' if v['is_issue'] else 'no'})")
    for r in v["reasons"]:
        lines.append(f"  - {r}")
    lines.append("")

    lines.append(h("Log Overview & Verdict Distribution"))
    tr = s["time_range"]
    span_str = f" ({format_elapsed(tr['span_sec'])})" if tr.get("span_sec") is not None else ""
    src_tool = rep.get("source_tool")
    if src_tool:
        matched_files = rep.get("matched_files") or []
        files_note = f" ({len(matched_files)} files)" if len(matched_files) > 1 else ""
        lines.append(f"Source    : {src_tool}{files_note}")
    lines.append(
        f"Snapshots : {s['snapshot_count']} valid | {s['corrupt_line_count']} corrupt skipped | "
        f"Issues: {s['issue_count']}/{s['snapshot_count']} ({s['issue_rate_pct']:.1f}%)"
    )
    if rep.get("baseline_summary"):
        bs = rep["baseline_summary"]
        lines.append(
            f"Baseline  : {bs['snapshot_count']} valid | {bs['corrupt_line_count']} corrupt skipped | "
            f"Issues: {bs['issue_count']}/{bs['snapshot_count']} ({bs['issue_rate_pct']:.1f}%)"
        )
    lines.append(f"Time Range: {tr['first'] or '-'} -> {tr['last'] or '-'}{span_str}")
    bn_str = ", ".join(f"{k}={cnt}" for k, cnt in s["verdict_distribution"]["bottleneck"].items())
    pr_str = ", ".join(f"{k}={cnt}" for k, cnt in s["verdict_distribution"]["productivity"].items())
    lines.append(f"Bottlenecks : {bn_str or '-'}")
    lines.append(f"Productivity: {pr_str or '-'}")
    lines.append("")

    lines.append(h("Observed Peaks"))
    if src_tool == "sys-net-watch":
        lines.append(
            f"RX={peaks['net_rx_kbps']['value']:.1f} kbps | TX={peaks['net_tx_kbps']['value']:.1f} kbps | "
            f"LinkErrs={peaks['net_link_errors']['value']:.0f} | Drops={peaks['net_drops']['value']:.0f} | "
            f"SoftnetDrop={peaks['softnet_dropped']['value']:.0f}"
        )
        lines.append(
            f"TCP Retrans={peaks['tcp_retrans_rate_pct']['value']:.2f}% ({peaks['tcp_retrans_segs']['value']:.0f} segs) | "
            f"ESTAB={peaks['tcp_estab']['value']:.0f} | CLOSE_WAIT={peaks['tcp_close_wait']['value']:.0f} | "
            f"TCP Queue={peaks['tcp_queue_kib']['value']:.1f} KiB | UDP RcvErr={peaks['udp_rcvbuf_errors']['value']:.0f}"
        )
    elif src_tool == "sys-crash-triage":
        lines.append(
            f"Unclean={peaks['unclean_pct']['value']:.0f}% | HWReset={peaks['hw_reset_pct']['value']:.0f}% | "
            f"FatalCategories={peaks['fatal_categories']['value']:.0f} | "
            f"ContextCategories={peaks['context_categories']['value']:.0f} | "
            f"KernelChange={peaks['kernel_change_pct']['value']:.0f}%"
        )
        lines.append(
            f"MaxDowntime={peaks['downtime_sec']['value']:.0f}s | "
            f"EDAC CE={peaks['edac_ce']['value']:.0f} | EDAC UE={peaks['edac_ue']['value']:.0f}"
        )
    elif src_tool == "sys-systemd-watch":
        lines.append(
            f"MemPressUnits={peaks['units_mem_pressure']['value']:.0f} | "
            f"ThrottledUnits={peaks['units_cpu_throttling']['value']:.0f} | "
            f"IOPressUnits={peaks['units_io_pressure']['value']:.0f} | "
            f"CrashLoopUnits={peaks['units_crash_loop']['value']:.0f}"
        )
        lines.append(
            f"UnitCPU={peaks['max_unit_cpu_pct']['value']:.1f}% | "
            f"UnitThrottle={peaks['max_unit_throttled_pct']['value']:.1f}% | "
            f"UnitMem={peaks['max_unit_mem_mib']['value']:.1f} MiB | "
            f"UnitIO={peaks['max_unit_io_mibs']['value']:.2f} MiB/s | "
            f"JournalGrowth={peaks['journal_growth_kibs']['value']:.2f} KiB/s"
        )
    else:
        lines.append(
            f"Dirty={peaks['dirty_gib']['value']:.2f} GiB | "
            f"W_Await={peaks['w_await_ms']['value']:.1f} ms ({peaks['w_await_ms'].get('device', '-')}) | "
            f"DiskUtil={peaks['disk_util_pct']['value']:.1f}% ({peaks['disk_util_pct'].get('device', '-')}) | "
            f"AQU={peaks['aqu_sz']['value']:.2f}"
        )
        lines.append(
            f"CPU Busy={peaks['cpu_busy_pct']['value']:.1f}% | IOWait={peaks['cpu_wa_pct']['value']:.1f}% | "
            f"Load1={peaks['load1']['value']:.2f} | D-Threads={peaks['d_threads']['value']} | "
            f"MinMemAvail={peaks['min_mem_avail_gib']['value']:.2f} GiB | Swap={peaks['swap_used_pct']['value']:.1f}%"
        )
        if src_tool == "sys-cpu-triage" and "reaped_child_cpu_pct" in peaks:
            lines.append(
                f"ReapedChild={peaks['reaped_child_cpu_pct']['value']:.1f}% | "
                f"Unaccounted={peaks['unaccounted_cpu_pct']['value']:.1f}% | "
                f"CPU PSI={peaks['cpu_psi_some10']['value']:.1f}%"
            )
        if "nvme_temp_c" in peaks:
            nt = peaks["nvme_temp_c"]
            lines.append(f"Peak NVMe Temp: {nt['value']:.1f}°C ({nt.get('controller', '-')})")
    lines.append("")

    metrics = _metrics_for_source(src_tool or "sys-investigate")
    lines.append(h(f"Point Diff ({evl['before_label']} -> {evl['after_label']})"))
    lines.append(
        f"Verdict: {evl['before_verdict']['bottleneck']}/{evl['before_verdict']['productivity']} -> "
        f"{evl['after_verdict']['bottleneck']}/{evl['after_verdict']['productivity']}"
    )
    lines.append(f"{'METRIC':<24} {'BEFORE':>10} {'AFTER':>10} {'DELTA':>10}")
    for key, digits in metrics:
        d = evl["deltas"][key]
        lines.append(
            f"{key:<24} {d['before']:>10.{digits}f} {d['after']:>10.{digits}f} {_fmt_signed(d['delta'], digits):>10}"
        )
    lines.append("")

    lines.append(h(f"Window Trend ({wd['baseline_label']} -> {wd['recent_label']})"))
    lines.append(
        f"Issue Rate: {wd['baseline_issue_rate_pct']:.1f}% -> {wd['recent_issue_rate_pct']:.1f}% "
        f"({_fmt_signed(wd['issue_rate_delta_pct'], 1)}%)"
    )
    lines.append(f"{'AVG METRIC':<24} {'BASELINE':>10} {'RECENT':>10} {'DELTA':>10}")
    for key, digits in metrics:
        d = wd["avg_deltas"][key]
        lines.append(
            f"{key:<24} {d['before']:>10.{digits}f} {d['after']:>10.{digits}f} {_fmt_signed(d['delta'], digits):>10}"
        )
    lines.append("")

    if wd["disk_deltas"]:
        lines.append(h("Per-Disk Trend"))
        lines.append(
            f"{'DEV':<10} {'BASE_U%':>8} {'REC_U%':>8} {'DU%':>7} {'BASE_WMS':>9} {'REC_WMS':>9} {'DWMS':>8} {'PK_U%':>7} {'PK_WMS':>8}"
        )
        for d in wd["disk_deltas"]:
            lines.append(
                f"{d['device']:<10} {d['baseline_avg_util_pct']:>8.1f} {d['recent_avg_util_pct']:>8.1f} "
                f"{_fmt_signed(d['util_delta_pct'], 1):>7} {d['baseline_avg_w_await_ms']:>9.1f} "
                f"{d['recent_avg_w_await_ms']:>9.1f} {_fmt_signed(d['w_await_delta_ms'], 1):>8} "
                f"{d['peak_util_pct']:>7.1f} {d['peak_w_await_ms']:>8.1f}"
            )
        lines.append("")

    off = rep["recurring_offenders"]
    mem_growers = off.get("mem_grower_comms") or []
    oom_risks = off.get("oom_risk_comms") or []
    cpu_workloads = off.get("cpu_workloads") or []
    net_ifaces = off.get("net_ifaces") or []
    systemd_units = off.get("systemd_units") or []
    crash_fatal = off.get("crash_fatal_categories") or []
    crash_resets = off.get("crash_reset_classes") or []
    if (
        off["d_state_wchans"]
        or off["d_state_comms"]
        or off["io_comms"]
        or off["cpu_comms"]
        or mem_growers
        or oom_risks
        or cpu_workloads
        or net_ifaces
        or systemd_units
        or crash_fatal
        or crash_resets
    ):
        lines.append(h("Recurring Offenders"))
        if off["d_state_wchans"]:
            lines.append("D-Wchans : " + ", ".join(f"{k}={cnt}" for k, cnt in list(off["d_state_wchans"].items())[:8]))
        if off["d_state_comms"]:
            lines.append("D-Comms  : " + ", ".join(f"{x['comm']}({x['hits']})" for x in off["d_state_comms"][:8]))
        if off["io_comms"]:
            lines.append("IO-Comms : " + ", ".join(f"{x['comm']}({x['snapshots']})" for x in off["io_comms"][:8]))
        if off["cpu_comms"]:
            lines.append("CPU-Comms: " + ", ".join(f"{x['comm']}({x['snapshots']})" for x in off["cpu_comms"][:8]))
        if mem_growers:
            lines.append("Mem-Grow : " + ", ".join(f"{x['comm']}({x['snapshots']})" for x in mem_growers[:8]))
        if oom_risks:
            lines.append("OOM-Risk : " + ", ".join(f"{x['comm']}({x['snapshots']})" for x in oom_risks[:8]))
        if cpu_workloads:
            lines.append("CPU-Work : " + ", ".join(f"{x['workload']}({x['snapshots']})" for x in cpu_workloads[:8]))
        if net_ifaces:
            lines.append("Net-Iface: " + ", ".join(f"{x['iface']}({x['snapshots']})" for x in net_ifaces[:8]))
        if systemd_units:
            lines.append("Units    : " + ", ".join(f"{x['unit']}({x['snapshots']})" for x in systemd_units[:8]))
        if crash_fatal:
            lines.append("Fatal-Sig: " + ", ".join(f"{x['category']}({x['snapshots']})" for x in crash_fatal[:8]))
        if crash_resets:
            lines.append("Resets   : " + ", ".join(f"{x['reset_class']}({x['snapshots']})" for x in crash_resets[:8]))
        lines.append("")

    lines.append(h("Recommendations"))
    for rec in v["recommendations"]:
        lines.append(f"- {rec}")
    return "\n".join(lines)


def investigate(interval: float = 2.0, top_n: int = 10, no_statvfs: bool = False) -> dict[str, Any]:
    ts_start = time.monotonic()
    cpu0 = read_cpu_times()
    disk0 = read_diskstats()
    swap0 = read_vmstat_swap()
    procs0 = snapshot_procs(inspect_threads=False)

    time.sleep(interval)

    cpu1 = read_cpu_times()
    disk1 = read_diskstats()
    swap1 = read_vmstat_swap()
    procs1 = snapshot_procs(inspect_threads=True)
    dt_sec = max(0.05, time.monotonic() - ts_start)

    uptime = read_uptime_sec()
    cpu_pct = compute_cpu_pct(cpu0, cpu1)
    load = read_loadavg()
    psi = read_psi()
    mem = read_meminfo()
    mount_map = map_disks_to_mounts(allow_statvfs=not no_statvfs)
    disks = compute_disk_deltas(disk0, disk1, dt_sec, mount_map)
    gpus = read_gpu_busy()
    nvme_health = read_nvme_health()
    thermal_zones = read_thermal_zones()

    all_mount_points = sorted({m["mount"] for mlist in mount_map.values() for m in mlist})

    swap_delta = (max(0, swap1[0] - swap0[0]), max(0, swap1[1] - swap0[1]))
    child_cpu_map, fork_families = compute_fork_storm_families(procs0, procs1, dt_sec, load["cpus"], uptime)
    pids0, pids1 = set(procs0.keys()), set(procs1.keys())
    turnover = {
        "started": len(pids1 - pids0),
        "exited": len(pids0 - pids1),
        "total_procs": len(procs1),
    }

    proc_metrics: list[dict[str, Any]] = []
    d_groups: list[dict[str, Any]] = []
    d_wchan_counts: Counter[str] = Counter()
    d_state_total = 0
    r_state_total = 0

    for pid, p1 in procs1.items():
        r_state_total += p1.r_threads
        if p1.d_threads:
            for wchan, cnt in p1.d_threads.items():
                d_state_total += cnt
                d_wchan_counts[wchan] += cnt
                d_groups.append(
                    {
                        "threads": cnt,
                        "pid": pid,
                        "comm": p1.comm,
                        "wchan": wchan,
                        "elapsed": format_elapsed(uptime - p1.starttime / CLK_TCK),
                        "cmdline": p1.cmdline[:160],
                    }
                )

        p0 = procs0.get(pid)
        if not p0 or p0.starttime != p1.starttime:
            continue
        dticks = max(0, p1.cpu_ticks - p0.cpu_ticks)
        pct = round(100.0 * (dticks / CLK_TCK) / dt_sec, 1)
        child_pct, _ = child_cpu_map.get(pid, (0.0, 0.0))

        r_mbs = w_mbs = wchar_mbs = 0.0
        if p1.read_bytes is not None and p0.read_bytes is not None:
            r_mbs = round(max(0, p1.read_bytes - p0.read_bytes) / (1e6 * dt_sec), 2)
        if p1.write_bytes is not None and p0.write_bytes is not None:
            w_mbs = round(max(0, p1.write_bytes - p0.write_bytes) / (1e6 * dt_sec), 2)
        if p1.wchar is not None and p0.wchar is not None:
            wchar_mbs = round(max(0, p1.wchar - p0.wchar) / (1e6 * dt_sec), 2)

        el_sec = max(0.0, uptime - p1.starttime / CLK_TCK)
        if pct >= 0.5 or child_pct >= 5.0 or (r_mbs + w_mbs) >= 0.05 or wchar_mbs >= 1.0:
            proc_metrics.append(
                {
                    "pid": pid,
                    "comm": p1.comm,
                    "state": p1.state,
                    "cpu_pct": pct,
                    "child_cpu_pct": child_pct,
                    "rss_mib": p1.rss_mib,
                    "r_mbs": r_mbs,
                    "w_mbs": w_mbs,
                    "io_total_mbs": round(r_mbs + w_mbs, 2),
                    "wchar_mbs": wchar_mbs,
                    "elapsed_sec": int(el_sec),
                    "elapsed": format_elapsed(el_sec),
                    "cmdline": p1.cmdline[:160],
                    "ancestry": build_ancestry(pid, procs1, uptime),
                }
            )

    top_cpu = sorted(
        proc_metrics,
        key=lambda x: (x["cpu_pct"], x["io_total_mbs"], x["child_cpu_pct"]),
        reverse=True,
    )[:top_n]
    top_io = sorted(
        [m for m in proc_metrics if m["io_total_mbs"] > 0 or m["wchar_mbs"] >= 1.0],
        key=lambda x: (x["io_total_mbs"], x["wchar_mbs"]),
        reverse=True,
    )[:top_n]
    d_groups.sort(key=lambda x: (x["threads"], x["comm"], x["pid"]), reverse=True)
    d_state_top = d_groups[:top_n]

    # Bounded mount and cgroup attribution only for selected top rows (avoids scanning all PIDs).
    pid_mount_cache: dict[int, list[str]] = {}
    for row in d_state_top:
        pid = row["pid"]
        if pid not in pid_mount_cache:
            pid_mount_cache[pid] = attribute_pid_mounts(pid, all_mount_points)
        row["mounts"] = pid_mount_cache[pid]
    for row in top_io:
        pid = row["pid"]
        if pid not in pid_mount_cache:
            pid_mount_cache[pid] = attribute_pid_mounts(pid, all_mount_points)
        row["mounts"] = pid_mount_cache[pid]

    pid_cgroup_cache: dict[int, str] = {}
    for row in (*top_cpu, *top_io, *d_state_top):
        pid = row["pid"]
        if pid not in pid_cgroup_cache:
            pid_cgroup_cache[pid] = read_proc_cgroup(pid)
        row["cgroup"] = pid_cgroup_cache[pid]

    overlaps = detect_overlapping_workloads(procs1, uptime)
    verdict = classify_verdict(
        cpu=cpu_pct,
        load=load,
        psi=psi,
        mem=mem,
        swap_delta=swap_delta,
        disks=disks,
        d_state_total=d_state_total,
        d_wchan_counts=d_wchan_counts,
        top_cpu=top_cpu,
        overlaps=overlaps,
        turnover=turnover,
        top_io=top_io,
        d_state_top=d_state_top,
        nvme_health=nvme_health,
        top_child_cpu=fork_families,
    )

    return {
        "timestamp": dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds"),
        "sample_sec": round(dt_sec, 2),
        "verdict": verdict,
        "cpu_pct": cpu_pct,
        "load": {**load, "r_threads": r_state_total, "d_threads": d_state_total},
        "psi": psi,
        "memory": {**mem, "swap_in_pages": swap_delta[0], "swap_out_pages": swap_delta[1]},
        "turnover": turnover,
        "disks": disks,
        "gpus": gpus,
        "nvme_health": nvme_health,
        "thermal_zones": thermal_zones,
        "d_state_wchans": dict(d_wchan_counts.most_common(10)),
        "d_state_top": d_state_top,
        "top_cpu": top_cpu,
        "top_child_cpu": fork_families[:top_n],
        "top_io": top_io,
        "overlapping_workloads": overlaps[:top_n],
    }


def read_pid_swap_mib(pid: int, proc_root: str = "/proc") -> float:
    txt = read_text(f"{proc_root}/{pid}/status") or ""
    for line in txt.splitlines():
        if line.startswith("VmSwap:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return round(int(parts[1]) / 1024.0, 1)
    return 0.0


def read_pid_oom_score(pid: int, proc_root: str = "/proc") -> int | None:
    return _read_sysfs_int(f"{proc_root}/{pid}/oom_score")


def inspect_pid_threads(pid: int, proc_root: str = "/proc") -> dict[str, Any]:
    """Inspect all threads under /proc/<pid>/task for state counts and D-state wait channels."""
    tdir = f"{proc_root}/{pid}/task"
    try:
        tids = [t for t in os.listdir(tdir) if t.isdigit()]
    except OSError:
        tids = []

    total = r_cnt = d_cnt = s_cnt = 0
    d_wchans: Counter[str] = Counter()
    blocked: list[dict[str, Any]] = []

    for tid_str in sorted(tids, key=int):
        tst = read_text(f"{tdir}/{tid_str}/stat")
        if not tst:
            continue
        parsed = parse_proc_stat(tst)
        if not parsed:
            continue
        tcomm, tstate, _, _, _, _ = parsed
        total += 1
        if tstate == "R":
            r_cnt += 1
        elif tstate == "D":
            d_cnt += 1
            wchan = (read_text(f"{tdir}/{tid_str}/wchan") or "-").strip() or "-"
            d_wchans[wchan] += 1
            blocked.append({"tid": int(tid_str), "comm": tcomm, "state": tstate, "wchan": wchan})
        elif tstate in ("S", "I"):
            s_cnt += 1

    blocked.sort(key=lambda b: (b["wchan"], b["tid"]))
    return {
        "total_threads": total,
        "r_threads": r_cnt,
        "d_threads": d_cnt,
        "s_threads": s_cnt,
        "d_wchans": dict(d_wchans.most_common(10)),
        "blocked_threads": blocked,
    }


def classify_pid_verdict(
    target: dict[str, Any],
    threads: dict[str, Any],
    subtree: dict[str, Any],
    mem: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Classify a single process + descendant subtree into an actionable verdict."""
    pid = target.get("pid", 0)
    comm = target.get("comm", "?")
    state = target.get("state", "")
    d_threads = int(threads.get("d_threads", 0))
    subtree_d = int(subtree.get("subtree_d_threads", d_threads))
    d_wchans = threads.get("d_wchans") or {}

    cpu_pct = float(target.get("cpu_pct", 0.0))
    sub_cpu_pct = float(subtree.get("subtree_cpu_pct", cpu_pct))
    eff_cpu = max(cpu_pct, sub_cpu_pct)

    r_mbs = float(target.get("r_mbs", 0.0))
    w_mbs = float(target.get("w_mbs", 0.0))
    wchar_mbs = float(target.get("wchar_mbs", 0.0))
    sub_io_mbs = float(subtree.get("subtree_r_mbs", r_mbs)) + float(subtree.get("subtree_w_mbs", w_mbs))
    eff_io_mbs = max(r_mbs + w_mbs, sub_io_mbs)

    rss_mib = float(target.get("rss_mib", 0.0))
    sub_rss_mib = float(subtree.get("subtree_rss_mib", rss_mib))
    eff_rss_mib = max(rss_mib, sub_rss_mib)
    swap_mib = float(target.get("swap_mib", 0.0))
    oom_score = target.get("oom_score") or 0
    mem_total_mib = (float(mem.get("mem_total_gib", 0.0)) * 1024.0) if mem else 0.0
    rss_pct = (100.0 * eff_rss_mib / mem_total_mib) if mem_total_mib > 0 else 0.0

    reasons: list[str] = []
    recommendations: list[str] = []

    if state == "D" or d_threads > 0 or subtree_d >= 2:
        status = "BLOCKED_ON_IO"
        is_issue = True
        wchan_str = ", ".join(f"{k}={v}" for k, v in list(d_wchans.items())[:4]) or "uninterruptible sleep"
        reasons.append(
            f"PID {pid} ({comm}) has D-state threads (target={d_threads}, subtree={subtree_d}; wchans: {wchan_str})."
        )
        mnts = target.get("mounts") or []
        if mnts:
            reasons.append(f"Active mounts for PID {pid}: {', '.join(mnts)}.")
        if "balance_dirty_pages" in d_wchans:
            recommendations.append(
                "Process is throttled in balance_dirty_pages writeback; reduce concurrent writers or lower I/O priority (ionice -c3)."
            )
        else:
            recommendations.append(
                "Check backing disk latency/utilization and dmesg for storage stalls affecting this PID's mounts."
            )
    elif (
        swap_mib >= 512.0
        or (oom_score >= 500 and eff_rss_mib >= 1024.0)
        or rss_pct >= 25.0
        or eff_rss_mib >= 8192.0
    ):
        status = "MEMORY_HEAVY"
        is_issue = True
        reasons.append(
            f"PID {pid} ({comm}) has heavy memory footprint: rss={rss_mib:.1f} MiB "
            f"(subtree={sub_rss_mib:.1f} MiB), swap={swap_mib:.1f} MiB, oom_score={oom_score}."
        )
        recommendations.append(
            "Inspect memory growth/caches or set cgroup memory limits to avoid swap thrashing or OOM kills."
        )
    elif eff_cpu >= 80.0:
        status = "CPU_BOUND"
        is_spinner = (
            cpu_pct >= 95.0
            and eff_io_mbs == 0.0
            and int(target.get("elapsed_sec", 0)) >= 300
            and int(subtree.get("descendant_count", 0)) == 0
        )
        is_issue = is_spinner
        reasons.append(
            f"PID {pid} ({comm}) is CPU-bound: target={cpu_pct:.1f}% CPU, subtree={sub_cpu_pct:.1f}% CPU "
            f"(R-threads={threads.get('r_threads', 0)})."
        )
        if is_spinner:
            reasons.append("Sustained >=95% single-process CPU with zero I/O for >=5m (possible spin loop).")
            recommendations.append("Inspect with strace/perf or stack sampler to verify forward progress.")
        else:
            recommendations.append("CPU compute appears active; use nice/cpulimit/cgroup quota if throttling is needed.")
    elif eff_io_mbs >= 1.0 or wchar_mbs >= 5.0:
        status = "IO_ACTIVE"
        is_issue = False
        reasons.append(
            f"PID {pid} ({comm}) is performing active I/O: r={r_mbs:.2f} MB/s, w={w_mbs:.2f} MB/s, "
            f"wchar={wchar_mbs:.2f} MB/s (subtree total={sub_io_mbs:.2f} MB/s)."
        )
        recommendations.append("I/O is progressing without D-state stalls; no immediate intervention needed.")
    else:
        status = "IDLE_OR_SLEEPING"
        is_issue = False
        reasons.append(
            f"PID {pid} ({comm}) is mostly idle/sleeping (state={state or '?'}, cpu={eff_cpu:.1f}%, "
            f"io={eff_io_mbs:.2f} MB/s, rss={rss_mib:.1f} MiB)."
        )
        recommendations.append("No immediate intervention needed.")

    return {
        "status": status,
        "is_issue": is_issue,
        "reasons": reasons,
        "recommendations": recommendations,
    }


def investigate_pid(
    pid: int,
    interval: float = 2.0,
    top_n: int = 10,
    no_statvfs: bool = False,
) -> dict[str, Any]:
    """Run a two-snapshot targeted investigation of a single PID and its descendant subtree."""
    if pid <= 0:
        raise ValueError("PID must be > 0")
    include_self = pid == os.getpid()

    ts_start = time.monotonic()
    procs0 = snapshot_procs(inspect_threads=False, include_self=include_self)
    if pid not in procs0:
        raise ProcessLookupError(f"PID {pid} not found in /proc")

    time.sleep(interval)

    procs1 = snapshot_procs(inspect_threads=True, include_self=include_self)
    dt_sec = max(0.05, time.monotonic() - ts_start)
    if pid not in procs1:
        raise ProcessLookupError(f"PID {pid} exited during sample window")

    p0 = procs0[pid]
    p1 = procs1[pid]
    uptime = read_uptime_sec()
    mem = read_meminfo()
    mount_map = map_disks_to_mounts(allow_statvfs=not no_statvfs)
    all_mount_points = sorted({m["mount"] for mlist in mount_map.values() for m in mlist})

    # Target process deltas.
    same_instance = p0.starttime == p1.starttime
    dticks = max(0, p1.cpu_ticks - p0.cpu_ticks) if same_instance else 0
    cpu_pct = round(100.0 * (dticks / CLK_TCK) / dt_sec, 1)
    r_mbs = w_mbs = wchar_mbs = 0.0
    if same_instance:
        if p1.read_bytes is not None and p0.read_bytes is not None:
            r_mbs = round(max(0, p1.read_bytes - p0.read_bytes) / (1e6 * dt_sec), 2)
        if p1.write_bytes is not None and p0.write_bytes is not None:
            w_mbs = round(max(0, p1.write_bytes - p0.write_bytes) / (1e6 * dt_sec), 2)
        if p1.wchar is not None and p0.wchar is not None:
            wchar_mbs = round(max(0, p1.wchar - p0.wchar) / (1e6 * dt_sec), 2)

    el_sec = max(0.0, uptime - p1.starttime / CLK_TCK)
    cgroup = read_proc_cgroup(pid)
    mounts = attribute_pid_mounts(pid, all_mount_points)
    swap_mib = read_pid_swap_mib(pid)
    oom_score = read_pid_oom_score(pid)
    thread_summary = inspect_pid_threads(pid)

    # Build descendant subtree from ppid relationships in procs1.
    children_map: dict[int, list[int]] = defaultdict(list)
    for cpid, psnap in procs1.items():
        if cpid != psnap.ppid:
            children_map[psnap.ppid].append(cpid)

    descendant_pids: list[int] = []
    queue = list(children_map.get(pid, []))
    seen: set[int] = {pid}
    while queue:
        cur = queue.pop(0)
        if cur in seen or cur not in procs1:
            continue
        seen.add(cur)
        descendant_pids.append(cur)
        queue.extend(children_map.get(cur, []))

    desc_rows: list[dict[str, Any]] = []
    for dpid in descendant_pids:
        dp1 = procs1[dpid]
        dp0 = procs0.get(dpid)
        d_same = dp0 is not None and dp0.starttime == dp1.starttime
        d_cpu = round(100.0 * (max(0, dp1.cpu_ticks - dp0.cpu_ticks) / CLK_TCK) / dt_sec, 1) if d_same and dp0 else 0.0
        d_r = d_w = 0.0
        if d_same and dp0:
            if dp1.read_bytes is not None and dp0.read_bytes is not None:
                d_r = round(max(0, dp1.read_bytes - dp0.read_bytes) / (1e6 * dt_sec), 2)
            if dp1.write_bytes is not None and dp0.write_bytes is not None:
                d_w = round(max(0, dp1.write_bytes - dp0.write_bytes) / (1e6 * dt_sec), 2)
        d_el = max(0.0, uptime - dp1.starttime / CLK_TCK)
        desc_rows.append(
            {
                "pid": dpid,
                "ppid": dp1.ppid,
                "comm": dp1.comm,
                "state": dp1.state,
                "cpu_pct": d_cpu,
                "rss_mib": dp1.rss_mib,
                "r_mbs": d_r,
                "w_mbs": d_w,
                "d_threads": sum(dp1.d_threads.values()),
                "elapsed": format_elapsed(d_el),
                "cmdline": dp1.cmdline[:160],
            }
        )

    desc_rows.sort(key=lambda r: (r["d_threads"], r["cpu_pct"], r["w_mbs"] + r["r_mbs"], r["rss_mib"]), reverse=True)
    top_descendants = desc_rows[:top_n]
    for row in top_descendants:
        row["cgroup"] = read_proc_cgroup(row["pid"])

    subtree = {
        "descendant_count": len(desc_rows),
        "subtree_cpu_pct": round(cpu_pct + sum(r["cpu_pct"] for r in desc_rows), 1),
        "subtree_rss_mib": round(p1.rss_mib + sum(r["rss_mib"] for r in desc_rows), 1),
        "subtree_w_mbs": round(w_mbs + sum(r["w_mbs"] for r in desc_rows), 2),
        "subtree_r_mbs": round(r_mbs + sum(r["r_mbs"] for r in desc_rows), 2),
        "subtree_d_threads": int(thread_summary["d_threads"]) + sum(r["d_threads"] for r in desc_rows),
        "top_descendants": top_descendants,
    }

    target = {
        "pid": pid,
        "ppid": p1.ppid,
        "comm": p1.comm,
        "state": p1.state,
        "elapsed_sec": int(el_sec),
        "elapsed": format_elapsed(el_sec),
        "cmdline": p1.cmdline[:240],
        "ancestry": build_ancestry(pid, procs1, uptime),
        "cgroup": cgroup,
        "mounts": mounts,
        "cpu_pct": cpu_pct,
        "rss_mib": p1.rss_mib,
        "swap_mib": swap_mib,
        "r_mbs": r_mbs,
        "w_mbs": w_mbs,
        "wchar_mbs": wchar_mbs,
        "oom_score": oom_score,
    }

    verdict = classify_pid_verdict(target=target, threads=thread_summary, subtree=subtree, mem=mem)
    return {
        "mode": "pid",
        "timestamp": dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds"),
        "sample_sec": round(dt_sec, 2),
        "verdict": verdict,
        "target": target,
        "threads": thread_summary,
        "subtree": subtree,
    }


def render_pid_text(rep: dict[str, Any], markdown: bool = False) -> str:
    """Format a PID diagnostic report in plain text or Markdown."""
    t = rep["target"]
    th = rep["threads"]
    sub = rep["subtree"]
    v = rep["verdict"]
    h = (lambda s: f"## {s}") if markdown else (lambda s: f"=== {s} ===")

    lines: list[str] = []
    lines.append(
        f"{'# ' if markdown else ''}PID Investigation: {t['pid']} ({t['comm']}) @ {rep['timestamp']} (window={rep['sample_sec']}s)"
    )
    lines.append(f"Status      : {v['status']}")
    for r in v["reasons"]:
        lines.append(f"  - {r}")
    lines.append("")

    lines.append(h("Process Identity"))
    lines.append(
        f"PID={t['pid']} PPID={t['ppid']} State={t['state']} Elapsed={t['elapsed']} ({t['elapsed_sec']}s)"
    )
    lines.append(f"Cgroup  : {t['cgroup']}")
    lines.append(f"Mounts  : {', '.join(t['mounts']) if t['mounts'] else '-'}")
    lines.append(f"Ancestry: {t['ancestry']}")
    lines.append(f"Cmdline : {t['cmdline']}")
    lines.append("")

    lines.append(h("Resource Metrics"))
    oom_str = str(t["oom_score"]) if t["oom_score"] is not None else "-"
    lines.append(
        f"CPU={t['cpu_pct']:.1f}% | RSS={t['rss_mib']:.1f} MiB | Swap={t['swap_mib']:.1f} MiB | OOM={oom_str}"
    )
    lines.append(
        f"I/O: R={t['r_mbs']:.2f} MB/s | W={t['w_mbs']:.2f} MB/s | WChar={t['wchar_mbs']:.2f} MB/s"
    )
    lines.append("")

    lines.append(h("Threads"))
    lines.append(
        f"Total={th['total_threads']} | R={th['r_threads']} | D={th['d_threads']} | S={th['s_threads']}"
    )
    if th["d_wchans"]:
        lines.append("D-Wchans: " + ", ".join(f"{k}={val}" for k, val in th["d_wchans"].items()))
    if th["blocked_threads"]:
        lines.append(f"{'TID':>8} {'STATE':<5} {'COMM':<16} WCHAN")
        for b in th["blocked_threads"][:20]:
            lines.append(f"{b['tid']:>8} {b['state']:<5} {b['comm']:<16} {b['wchan']}")
    lines.append("")

    lines.append(h("Descendant Subtree"))
    lines.append(
        f"Descendants={sub['descendant_count']} | Subtree CPU={sub['subtree_cpu_pct']:.1f}% | "
        f"RSS={sub['subtree_rss_mib']:.1f} MiB | W={sub['subtree_w_mbs']:.2f} MB/s | "
        f"R={sub['subtree_r_mbs']:.2f} MB/s | D-threads={sub['subtree_d_threads']}"
    )
    if sub["top_descendants"]:
        lines.append(f"{'PID':>8} {'PPID':>8} {'ST':<3} {'%CPU':>6} {'RSS_M':>7} {'W_MB/s':>7} {'D':>3} {'COMM':<16} CMD")
        for d in sub["top_descendants"]:
            lines.append(
                f"{d['pid']:>8} {d['ppid']:>8} {d['state']:<3} {d['cpu_pct']:>6.1f} {d['rss_mib']:>7.1f} "
                f"{d['w_mbs']:>7.2f} {d['d_threads']:>3} {d['comm']:<16} {d['cmdline'][:72]}"
            )
    lines.append("")

    lines.append(h("Recommendations"))
    for rec in v["recommendations"]:
        lines.append(f"- {rec}")
    return "\n".join(lines)


def investigate_progress(
    interval: float = 2.0,
    top_n: int = 10,
    no_statvfs: bool = False,
) -> dict[str, Any]:
    """Run two consecutive windows and attach stall/progress comparison to the second report."""
    rep1 = investigate(interval=interval, top_n=top_n, no_statvfs=no_statvfs)
    rep2 = investigate(interval=interval, top_n=top_n, no_statvfs=no_statvfs)
    rep2["progress_check"] = compare_windows(rep1, rep2)
    return rep2


def render_text(rep: dict[str, Any], markdown: bool = False) -> str:
    v = rep["verdict"]
    c = rep["cpu_pct"]
    l = rep["load"]
    m = rep["memory"]
    psi = rep["psi"]
    h = (lambda s: f"## {s}") if markdown else (lambda s: f"=== {s} ===")

    lines: list[str] = []
    lines.append(
        f"{'# ' if markdown else ''}System Investigation @ {rep['timestamp']} (window={rep['sample_sec']}s)"
    )
    lines.append(f"Bottleneck  : {v['bottleneck']}")
    lines.append(f"Productivity: {v['productivity']}")
    for r in v["reasons"]:
        lines.append(f"  - {r}")
    lines.append("")

    lines.append(h("CPU / Load / PSI / Memory"))
    lines.append(
        f"CPU  : us={c['us']}% sy={c['sy']}% wa={c['wa']}% id={c['id']}% (ni={c['ni']}% hi={c['hi']}% si={c['si']}%)"
    )
    lines.append(
        f"Load : {l['load1']:.2f}, {l['load5']:.2f}, {l['load15']:.2f} ({l['cpus']} cores) | "
        f"threads R={l['r_threads']} D={l['d_threads']} | "
        f"proc turnover +{rep['turnover']['started']}/-{rep['turnover']['exited']} (total {rep['turnover']['total_procs']})"
    )
    if psi:
        psi_parts = []
        for k in ("cpu", "io", "memory"):
            if k in psi:
                s10 = psi[k].get("some", {}).get("avg10", 0.0)
                f10 = psi[k].get("full", {}).get("avg10", 0.0)
                psi_parts.append(f"{k}(some10={s10}%,full10={f10}%)")
        lines.append("PSI  : " + "  ".join(psi_parts))
    lines.append(
        f"Mem  : avail={m['mem_avail_gib']}/{m['mem_total_gib']} GiB | "
        f"Dirty={m['dirty_gib']} GiB ({m['dirty_mib']} MiB) Writeback={m['writeback_mib']} MiB | "
        f"Swap={m['swap_used_gib']}/{m['swap_total_gib']} GiB ({m['swap_used_pct']}%, "
        f"in={m['swap_in_pages']} out={m['swap_out_pages']} pg)"
    )
    if rep["gpus"]:
        lines.append("GPU  : " + "  ".join(f"{g['card']}={g['busy_pct']}%" for g in rep["gpus"]))
    lines.append("")

    if rep["disks"]:
        lines.append(h("Disk I/O"))
        lines.append(f"{'DEV':<10} {'UTIL%':>6} {'AQU':>7} {'W_MS':>8} {'R_MS':>7} {'W_MB/s':>8} {'R_MB/s':>8}  MOUNTS / MODEL")
        for d in rep["disks"]:
            mnts = ",".join(
                f"{x['mount']}({x['used_pct']}%)" if x["used_pct"] is not None else x["mount"]
                for x in d["mounts"]
            ) or "-"
            lines.append(
                f"{d['device']:<10} {d['util_pct']:>6.1f} {d['aqu_sz']:>7.2f} {d['w_await_ms']:>8.1f} "
                f"{d['r_await_ms']:>7.1f} {d['w_mbs']:>8.2f} {d['r_mbs']:>8.2f}  {mnts} {d['model']}"
            )
        lines.append("")

    nvme_rows = rep.get("nvme_health") or []
    tz_rows = rep.get("thermal_zones") or []
    if nvme_rows or tz_rows:
        lines.append(h("NVMe / Thermal Telemetry"))
        if nvme_rows:
            lines.append(f"{'CTRL':<8} {'STATE':<8} {'TEMP_C':>7} {'MAX_C':>6} {'CRIT_C':>7} {'ALARM':<5} {'STATUS':<9} MODEL")
            for n in nvme_rows:
                tc = f"{n['temp_c']:.1f}" if n.get("temp_c") is not None else "-"
                tm = f"{n['temp_max_c']:.1f}" if n.get("temp_max_c") is not None else "-"
                tcr = f"{n['temp_crit_c']:.1f}" if n.get("temp_crit_c") is not None else "-"
                alm = "YES" if n.get("alarm") else "no"
                lines.append(
                    f"{n['controller']:<8} {n['state']:<8} {tc:>7} {tm:>6} {tcr:>7} {alm:<5} {n['thermal_status']:<9} {n['model']}"
                )
        if tz_rows:
            tz_str = ", ".join(f"{z['type']}({z['zone']})={z['temp_c']:.1f}°C" for z in tz_rows[:12])
            lines.append(f"Thermal zones: {tz_str}")
        lines.append("")

    if rep["d_state_top"]:
        lines.append(h(f"Blocked (D-State) Threads (total={l['d_threads']})"))
        if rep["d_state_wchans"]:
            lines.append("Wchans: " + ", ".join(f"{k}={v}" for k, v in rep["d_state_wchans"].items()))
        lines.append(f"{'THRD':>5} {'PID':>8} {'ELAPSED':>10} {'COMM':<16} {'WCHAN':<24} {'MOUNTS':<14} {'CGROUP':<22} CMD")
        for g in rep["d_state_top"]:
            mnts = ",".join(g.get("mounts") or []) or "-"
            cg = _truncate_label(g.get("cgroup") or "-", 22)
            lines.append(
                f"{g['threads']:>5} {g['pid']:>8} {g['elapsed']:>10} {g['comm']:<16} {g['wchan']:<24} {mnts:<14} {cg:<22} {g['cmdline'][:72]}"
            )
        lines.append("")

    if rep["top_cpu"]:
        lines.append(h("Top CPU Consumers (instantaneous %)"))
        lines.append(f"{'PID':>8} {'%CPU':>6} {'RSS_M':>7} {'W_MB/s':>7} {'R_MB/s':>7} {'ELAPSED':>10} {'COMM':<16} {'CGROUP':<22} CMD")
        for p in rep["top_cpu"]:
            cg = _truncate_label(p.get("cgroup") or "-", 22)
            lines.append(
                f"{p['pid']:>8} {p['cpu_pct']:>6.1f} {p['rss_mib']:>7.1f} {p['w_mbs']:>7.2f} "
                f"{p['r_mbs']:>7.2f} {p['elapsed']:>10} {p['comm']:<16} {cg:<22} {p['cmdline'][:72]}"
            )
        lines.append("")

    if rep.get("top_child_cpu"):
        lines.append(h("Short-Lived Child / Fork-Storm CPU (reaped cutime+cstime)"))
        lines.append(
            f"{'COUNT':>5} {'ORPH':>5} {'CHILD%':>7} {'SYS%':>7} {'OLDEST':>10} {'SAMPLE_PID':>10} FAMILY"
        )
        for f in rep["top_child_cpu"]:
            pids = f.get("pids") or []
            sample_pid = str(pids[0]) if pids else "-"
            lines.append(
                f"{f['count']:>5} {f['orphan_count']:>5} {f['child_cpu_pct']:>7.1f} "
                f"{f['child_sys_pct']:>7.1f} {f['oldest_elapsed']:>10} {sample_pid:>10} {f['family']}"
            )
        lines.append("")

    if rep["top_io"]:
        lines.append(h("Top Process I/O (readable /proc/*/io)"))
        lines.append(f"{'PID':>8} {'W_MB/s':>8} {'R_MB/s':>8} {'WCH_M/s':>8} {'ELAPSED':>10} {'COMM':<16} {'MOUNTS':<14} {'CGROUP':<22} CMD")
        for p in rep["top_io"]:
            mnts = ",".join(p.get("mounts") or []) or "-"
            cg = _truncate_label(p.get("cgroup") or "-", 22)
            lines.append(
                f"{p['pid']:>8} {p['w_mbs']:>8.2f} {p['r_mbs']:>8.2f} {p['wchar_mbs']:>8.2f} "
                f"{p['elapsed']:>10} {p['comm']:<16} {mnts:<14} {cg:<22} {p['cmdline'][:64]}"
            )
        lines.append("")

    if rep["overlapping_workloads"]:
        lines.append(h("Overlapping / Concurrent Workloads"))
        for o in rep["overlapping_workloads"]:
            lines.append(
                f"- {o['group']} x{o['count']} (oldest={o['oldest_elapsed']}, pids={o['pids'][:6]})"
            )
            for t in o["sample_trees"][:2]:
                lines.append(f"    tree: {t}")
        lines.append("")

    if rep.get("progress_check"):
        pc = rep["progress_check"]
        lines.append(h("Progress Check (2 windows)"))
        lines.append(f"Status: {pc['status']}")
        lines.append(f"Detail: {pc['summary']}")
        if pc["persistent_d_pids"]:
            lines.append(f"Persistent D-state PIDs: {pc['persistent_d_pids'][:10]}")
        if pc["persistent_cpu_pids"]:
            lines.append(f"Persistent >=50% CPU PIDs: {pc['persistent_cpu_pids'][:10]}")
        lines.append("")

    lines.append(h("Recommendations"))
    for rec in v["recommendations"]:
        lines.append(f"- {rec}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    env_interval = os.environ.get("SYS_INVESTIGATE_INTERVAL", "2.0")
    env_top = os.environ.get("SYS_INVESTIGATE_TOP", "10")
    p = argparse.ArgumentParser(
        prog="sys-investigate",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--interval",
        type=float,
        default=float(env_interval) if env_interval else 2.0,
        help="Sampling window in seconds (0.2..60.0, env SYS_INVESTIGATE_INTERVAL, default: 2.0)",
    )
    p.add_argument(
        "--top",
        type=int,
        default=int(env_top) if env_top else 10,
        help="Max rows per section (1..100, env SYS_INVESTIGATE_TOP, default: 10)",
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
        help="Repeat investigation COUNT times (0 or omitted = run until Ctrl-C)",
    )
    p.add_argument(
        "--progress-check",
        action="store_true",
        help="Run two consecutive sampling windows to confirm whether load/stalls are progressing or wedged",
    )
    p.add_argument(
        "--no-statvfs",
        action="store_true",
        help="Skip os.statvfs() mount fill checks (extra protection when storage mounts are hung)",
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {VERSION}",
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
    p.add_argument(
        "--diff-log",
        metavar="PATH",
        default=None,
        help=(
            "Summarize trends and diff snapshots in an --append-log JSONL file or glob pattern "
            "(supports sys-investigate, sys-mem-watch, sys-cpu-triage, sys-net-watch, "
            "sys-systemd-watch, and sys-crash-triage JSONL logs; offline mode)"
        ),
    )
    p.add_argument(
        "--diff-baseline",
        metavar="PATH",
        default=None,
        help=(
            "Baseline JSONL log file or glob pattern to compare against --diff-log PATH"
        ),
    )
    p.add_argument(
        "--diff-window",
        type=int,
        default=None,
        metavar="N",
        help="Compare the last N snapshots against the prior N snapshots (or last N of --diff-baseline)",
    )
    p.add_argument(
        "--diagnose-pid",
        type=int,
        default=None,
        metavar="PID",
        help="Run a targeted two-snapshot diagnosis of PID and its descendant process tree",
    )
    p.add_argument(
        "--exit-on-issue",
        action="store_true",
        help="Exit with code 3 when bottleneck is thrashing, wedged, suspected spin loop, or log trend degrades",
    )
    p.add_argument("--verbose", action="store_true", help="Print effective configuration to stderr")
    return p


def main(argv: list[str] | None = None) -> int:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL) if hasattr(signal, "SIGPIPE") else None
    parser = build_parser()
    args = parser.parse_args(argv)

    if not (0.2 <= args.interval <= 60.0):
        print("error: --interval must be between 0.2 and 60.0 seconds", file=sys.stderr)
        return 1
    if not (1 <= args.top <= 100):
        print("error: --top must be between 1 and 100", file=sys.stderr)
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
    if args.diff_baseline is not None and args.diff_log is None:
        print("error: --diff-baseline requires --diff-log", file=sys.stderr)
        return 1
    if args.diff_window is not None:
        if args.diff_log is None:
            print("error: --diff-window requires --diff-log", file=sys.stderr)
            return 1
        if args.diff_window < 1:
            print("error: --diff-window N must be >= 1", file=sys.stderr)
            return 1
    if args.diff_log is not None:
        if (
            args.diagnose_pid is not None
            or args.progress_check
            or args.watch is not None
            or args.append_log is not None
        ):
            print(
                "error: --diff-log cannot be combined with --diagnose-pid, --progress-check, --watch, or --append-log",
                file=sys.stderr,
            )
            return 1
        if args.verbose:
            print(
                f"config: mode=diff_log log={args.diff_log} baseline={args.diff_baseline} "
                f"window={args.diff_window} top={args.top} "
                f"format={'json' if args.json else 'markdown' if args.markdown else 'text'} "
                f"exit_on_issue={args.exit_on_issue}",
                file=sys.stderr,
            )
        try:
            rep = diff_jsonl_logs(
                log_path=args.diff_log,
                baseline_path=args.diff_baseline,
                window=args.diff_window,
                top_n=args.top,
            )
        except (OSError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1

        for label, path_str, summ in (
            ("log", args.diff_log, rep["summary"]),
            ("baseline", args.diff_baseline, rep.get("baseline_summary")),
        ):
            if summ and summ["corrupt_line_count"] > 0:
                line_nums = ", ".join(
                    f"{c['file']}:{c['line']}" if "file" in c else str(c["line"])
                    for c in summ["corrupt_lines"][:5]
                )
                suffix = "..." if summ["corrupt_line_count"] > 5 else ""
                print(
                    f"warning: skipped {summ['corrupt_line_count']} corrupt JSON line(s) in {label} "
                    f"{path_str} (lines {line_nums}{suffix})",
                    file=sys.stderr,
                )

        if args.json:
            print(json.dumps(rep, indent=2, sort_keys=True), flush=True)
        else:
            print(render_diff_text(rep, markdown=args.markdown), flush=True)

        if args.exit_on_issue and rep["verdict"]["is_issue"]:
            return 3
        return 0

    if args.diagnose_pid is not None:
        if args.diagnose_pid <= 0:
            print("error: --diagnose-pid PID must be > 0", file=sys.stderr)
            return 1
        if not Path(f"/proc/{args.diagnose_pid}").is_dir():
            print(f"error: PID {args.diagnose_pid} does not exist in /proc", file=sys.stderr)
            return 1

    if args.verbose:
        print(
            f"config: interval={args.interval}s top={args.top} "
            f"format={'json' if args.json else 'markdown' if args.markdown else 'text'} "
            f"watch={args.watch} progress_check={args.progress_check} "
            f"diagnose_pid={args.diagnose_pid} "
            f"no_statvfs={args.no_statvfs} append_log={args.append_log} "
            f"exit_on_issue={args.exit_on_issue}",
            file=sys.stderr,
        )

    runs = 1 if args.watch is None else args.watch
    i = 0
    last_issue = False
    try:
        while runs == 0 or i < runs:
            if args.diagnose_pid is not None:
                rep = investigate_pid(
                    pid=args.diagnose_pid,
                    interval=args.interval,
                    top_n=args.top,
                    no_statvfs=args.no_statvfs,
                )
            elif args.progress_check:
                rep = investigate_progress(interval=args.interval, top_n=args.top, no_statvfs=args.no_statvfs)
            else:
                rep = investigate(interval=args.interval, top_n=args.top, no_statvfs=args.no_statvfs)
            last_issue = bool(rep["verdict"]["is_issue"])
            if args.append_log:
                append_jsonl_log(
                    args.append_log,
                    rep,
                    max_bytes=int(args.log_max_mib * 1024 * 1024) if args.log_max_mib > 0 else 0,
                    keep=args.log_keep,
                )
            if args.json:
                print(json.dumps(rep, indent=2, sort_keys=True), flush=True)
            else:
                if i > 0:
                    print("\n" + "=" * 78 + "\n", flush=True)
                if args.diagnose_pid is not None:
                    print(render_pid_text(rep, markdown=args.markdown), flush=True)
                else:
                    print(render_text(rep, markdown=args.markdown), flush=True)
            i += 1
    except KeyboardInterrupt:
        return 0
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    if args.exit_on_issue and last_issue:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
