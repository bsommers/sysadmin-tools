[← Back to User's Guide](README.md) | [← Project README](../../README.md)

# Chapter 8: CPU Workload Triage (`sys-cpu-triage`)

`sys-cpu-triage` groups active CPU consumers by normalized workload and batch launcher, inspects mount-safe log/file growth and process turnover, and classifies whether each workload is making real forward progress or spinning/stalling/thrashing.

It reads `/proc` and `/sys` directly over a measured two-snapshot window with zero external subprocesses and Python 3.10+ stdlib only.

---

## 1. When to Use `sys-cpu-triage` vs. `sys-investigate`

| Question / Scenario | Preferred Tool | Why |
|---|---|---|
| **"24 worker processes are burning CPU—are they productive batch jobs or wedged?"** | `sys-cpu-triage` | Groups sibling workers by script/module/launcher (`xargs -P`, `parallel -j`, `make`, `cargo`, `pytest`), tracks per-group turnover, and inspects stdout/stderr log growth. |
| **"A single long-running process is at 100% CPU—is it spinning silently or writing logs?"** | `sys-cpu-triage` | Inspects `fd/0,1,2`, mtime, tail lines, RSS churn, `oom_score`, and `sys_ratio` to flag silent spin loops, memory churn, and syscall storms as `SUSPICIOUS`. |
| **"Why is load average 100+, which NVMe/mount is saturated, and what are the top `D`-state threads?"** | `sys-investigate` | Deep system-wide disk/NVMe/thermal/mount/cgroup breakdown, `--progress-check`, `--diagnose-pid`, and offline `--diff-log` trending. |

---

## 2. Quick Command Reference

```bash
# Default 2-second grouped CPU & productivity triage
sys-cpu-triage

# Wider window, lower per-PID inclusion threshold, more grouped rows
sys-cpu-triage --interval 3 --min-cpu 2.0 --top 15

# Paste-ready Markdown summary for chat, PRs, or incident tickets
sys-cpu-triage --markdown

# Machine-readable JSON with automated alerting exit code
sys-cpu-triage --exit-on-issue --json | jq '{verdict: .verdict, workloads: [.workloads[] | {workload, count, cpu_pct_total, productivity, evidence}]}'

# Continuous watch (infinite until Ctrl-C, or fixed N iterations)
sys-cpu-triage --watch --interval 3
sys-cpu-triage --watch 5 --interval 2

# Skip stat()/tail reads on worker stdout/stderr log files (extra safety on suspect storage)
sys-cpu-triage --no-file-stat --interval 2

# Append compact JSONL telemetry per sample
sys-cpu-triage --watch 5 --interval 2 --no-file-stat --append-log /var/tmp/sys-cpu-triage.jsonl
```

### Complete CLI Options

| Flag | Range / Default | Environment Variable | Purpose |
|---|---|---|---|
| `--interval SEC` | `0.2..60.0` (default `2.0`) | `SYS_CPU_TRIAGE_INTERVAL` | Sampling window in seconds between snapshot 1 and snapshot 2. |
| `--top N` | `1..100` (default `10`) | `SYS_CPU_TRIAGE_TOP` | Maximum grouped workloads to display. |
| `--min-cpu PCT` | `0.5..100.0` (default `5.0`) | — | Minimum per-PID instantaneous `%CPU` to include in grouped workloads. |
| `--json` | flag (mutually exclusive with `--markdown`) | — | Emit deterministic JSON (`sort_keys=True`) to `stdout`. |
| `--markdown` | flag (mutually exclusive with `--json`) | — | Emit GitHub-flavored Markdown report to `stdout`. |
| `--watch [COUNT]` | `>= 0` (`0` or omitted = infinite until Ctrl-C) | — | Repeat triage `COUNT` times. |
| `--no-file-stat` | flag | — | Skip `os.stat()` and tail reads on process `stdout`/`stderr` log files. |
| `--append-log PATH` | file path | — | Append each report as a compact JSONL line to `PATH` (creates parent dirs automatically). |
| `--exit-on-issue` | flag | — | Exit with code `3` when an issue (`SUSPICIOUS`, `THRASHING`, `STALLED`, or I/O/memory saturation) is detected. |
| `--verbose` | flag | — | Print effective configuration to `stderr`. |
| `--version` | flag | — | Print `sys-cpu-triage 0.6.0` and exit. |

**Exit codes:** `0` ok / healthy, `1` validation or OS/runtime error, `2` `argparse` usage error, `3` issue detected with `--exit-on-issue`, `130` interrupted (`SIGINT` / Ctrl-C).

---

## 3. Workload Normalization & Launcher Grouping

Raw `ps` or `top` views scatter related batch workers across dozens of lines like `python3 /opt/repo/scripts/worker.py`. `sys-cpu-triage` collapses them into meaningful operational units:

### Interpreter Normalization

For `python*`, `node`, `bun`, `deno`, `ruby`, `perl`, `php`, `bash`, `sh`, and `zsh`, `sys-cpu-triage` skips value flags (such as `-W`, `-X`, `-r`, `--require`) and resolves:
- **Script paths** into concise 2–3 component labels via `short_script_label` (e.g., `scripts/worker.py`).
- **Module invocations** (`-m <mod>`) as `<interp> -m <mod>` (e.g., `python3 -m pytest`).
- **Inline snippets** (`-c` / `-e <snippet>`) normalized and truncated to 40 characters.

### Parent Launcher & Agent Detection

For each active process, `sys-cpu-triage` walks `ppid` up to **6 hops** to group sibling workers under their shared launcher:
- **`xargs -P N`:** Groups workers launched by the same `xargs` PID. If the launcher command uses `cat <file>` or `< <file>` (up to 5 MiB), it also counts tasks in the input file and reports `N/M tasks logged (%)`.
- **`parallel -j N`:** Groups GNU Parallel worker pools under `parallel -j N`.
- **`make`, `ninja`, `cargo`, `pytest`:** Groups compiler/test workers under their parent build or test runner PID.
- **Parent AI agents:** Detects `cursor-agent` or `claude` in the ancestor chain (`parent_agent`).

---

## 4. Mount-Safe Log/File Evidence & `--no-file-stat`

Unless `--no-file-stat` is passed, `sys-cpu-triage` checks `/proc/<pid>/fd/{0,1,2}` for up to **16 members** per workload group:

1. **TTY & pipe/socket detection:** Recognizes `/dev/pts/*` and `/dev/tty*` (`has_tty`) as interactive sessions, and tracks `socket:` / `pipe:` FDs (`all_sockets_or_pipes`).
2. **Mount-safe local filtering:** Resolves each regular `stdout`/`stderr` target path against `/proc/mounts` via `is_safe_local_path` and skips FUSE, NFS, CIFS, automount, and pseudo paths so hung remote mounts never stall triage.
3. **Growth & freshness:** Measures byte size growth within the `[t0, t1]` sampling window (`grew_in_window`), recent modification counts (`<= 60s` and `<= 600s`), the last non-empty tail line (`<= 48` chars from the last `1 KiB`), and file counts in the parent log directory (capped at `2000` entries).

Pass **`--no-file-stat`** if even local filesystem `stat()`/`open()` calls on worker log files should be avoided (for example, during severe local storage faults); `sys-cpu-triage` then relies purely on `/proc` CPU, I/O, `wchan`, and process turnover.

---

## 5. Productivity & Bottleneck Verdicts

### Per-Workload Productivity Statuses (Priority Order)

| Priority | Status | `is_issue` | Trigger Criteria |
|---|---|---|---|
| 1 | `STALLED` | `True` | `d_threads >= max(4, count)` AND `io_mbs < 1.0` AND `turnover == 0` |
| 2 | `THRASHING` | `True` | (`d_threads >= 4` OR `balance_dirty_pages` in `d_wchans`) AND (`max_disk_util >= 85%` OR `dirty_gib >= 2.0`) |
| 3 | `YES` | `False` | `turnover > 0` OR `grew_in_window > 0` OR `recently_modified_60s > 0` OR (`io_mbs >= 0.5` & `d_threads < 4`) OR active multi-worker compute batch (`count >= 2`, `sys_ratio < 0.5`, `d_threads == 0`, and `regular_log_files > 0` or `oldest_elapsed_sec < 3600` & no TTY) |
| 4 | `SUSPICIOUS` | `True` | Long-running silent group (`count <= 2`, `oldest_elapsed_sec >= 600`, `cpu_pct_max >= 35%`, `io_mbs < 0.05`, no growth/recent write/turnover, not interactive TTY with descendants) matching **memory bloat/churn** (`rss_max >= 1024 MiB` & (`rss_delta >= 10 MiB` OR `oom_score >= 500` OR `all_sockets_or_pipes`)), **single-core spin** (`cpu_pct_max >= 90%`, `wchar_mbs < 0.1`, `regular_log_files == 0`), or **kernel/syscall storm** (`sys_ratio >= 0.65` & `cpu_pct_max >= 50%`) |
| 5 | `LIKELY` | `False` | Active userspace compute or interactive TTY session with descendants without red flags |

### Overall System Bottleneck & Productivity (`verdict`)

| Field | Value | Trigger / Meaning |
|---|---|---|
| `verdict.bottleneck` | `IO_WAIT_SATURATION` | `wa >= 20%` OR `io some10 >= 30%` OR `max_disk_util >= 85%` OR `d_threads >= 16` |
| `verdict.bottleneck` | `MEMORY_PRESSURE` | `memory some10 >= 20%` OR `mem_avail_gib < 1.0` |
| `verdict.bottleneck` | `CPU_COMPUTE_BOUND` | `us+sy+ni >= 70%` OR `cpu some10 >= 30%` |
| `verdict.bottleneck` | `HEALTHY_IDLE` | None of the above thresholds tripped |
| `verdict.productivity` | `THRASHING` / `STALLED` | Any workload group classified `THRASHING` or `STALLED` |
| `verdict.productivity` | `SUSPICIOUS_ACTIVITY` | `SUSPICIOUS` group(s) present and no `YES`/`LIKELY` groups |
| `verdict.productivity` | `PRODUCTIVE_WITH_ISSUES` | Both `YES`/`LIKELY` and `SUSPICIOUS` groups present |
| `verdict.productivity` | `HEALTHY_IDLE` | `HEALTHY_IDLE` bottleneck and (no active groups or busy CPU `< 20%`) |
| `verdict.productivity` | `PRODUCTIVE_COMPUTE` | Active productive compute without `THRASHING`/`STALLED`/`SUSPICIOUS` |
| `verdict.oversubscribed` | `true` / `false` | `r_threads > cpus` OR `load1 > cpus * 1.25` |
| `verdict.is_issue` | `true` / `false` | Any workload has `is_issue == true` OR `bottleneck` in (`IO_WAIT_SATURATION`, `MEMORY_PRESSURE`) |

---

## 6. JSON & Markdown Output Examples

### Markdown Output (`sys-cpu-triage --markdown`)

```markdown
### Verdict
**PRODUCTIVE_COMPUTE** (`CPU_COMPUTE_BOUND`, issue=no) — Productive CPU compute (91.4% busy, 16 runnable on 16 cores).

### System Snapshot (16 cores @ 2026-12-02T14:20:05-05:00, window=2.01s)
- **CPU:** `86.2% us`, `5.2% sy`, `0.4% wa`, `8.2% id` (`ni=0.0%`) | **Load:** `15.84, 12.40, 8.11` | **Runnable:** `16` (`D=0`) | **Turnover:** `+3/-2`
- **PSI (10s):** `cpu some10=8.4%`, `io=0.0%`, `memory=0.0%`
- **Memory / Disk / Thermals:** `42.1 / 64.0 GiB` avail, `Dirty=48.0 MiB`, `Swap=0.0/8.0 GiB`, `Disk max_util=6.2%`, `CPU temp=71.5°C (k10temp)`, `GPUs: none`

### What Is Using CPU
| Workload | Count | Instant CPU | RSS | Productive? | Evidence |
|---|---:|---:|---:|---|---|
| `scripts/eval_shard.py (xargs -P 16)` | 16 | 14.6 cores | 6.4 GiB | **YES** | 42/100 tasks logged (42%); 3 log(s) grew in window; tail: shard 042 complete (acc=0.91) |

### Bottleneck / Next Steps
- No immediate intervention needed.
```

### JSON Output (`sys-cpu-triage --json`)

Top-level JSON keys: `cpu_pct`, `cpu_temps`, `disks`, `gpus`, `load`, `memory`, `nvme_max_temp_c`, `psi`, `sample_sec`, `timestamp`, `turnover`, `verdict`, `version`, `workloads`.

```json
{
  "cpu_pct": {"hi": 0.0, "id": 8.2, "ni": 0.0, "si": 0.1, "st": 0.0, "sy": 5.2, "us": 86.2, "wa": 0.4},
  "cpu_temps": {"source": "k10temp", "temp_c": 71.5},
  "disks": [{"aqu_sz": 0.12, "device": "nvme0n1", "r_await_ms": 0.4, "r_mbs": 1.2, "util_pct": 6.2, "w_await_ms": 1.8, "w_mbs": 4.5}],
  "gpus": [],
  "load": {"cpus": 16, "d_threads": 0, "load1": 15.84, "load15": 8.11, "load5": 12.4, "r_threads": 16},
  "memory": {"dirty_gib": 0.05, "dirty_mib": 48.0, "mem_avail_gib": 42.1, "mem_total_gib": 64.0, "swap_total_gib": 8.0, "swap_used_gib": 0.0},
  "nvme_max_temp_c": 44.0,
  "psi": {"cpu": {"some": {"avg10": 8.4}}, "io": {"some": {"avg10": 0.0}}, "memory": {"some": {"avg10": 0.0}}},
  "sample_sec": 2.01,
  "timestamp": "2026-12-02T14:20:05-05:00",
  "turnover": {"exited": 2, "started": 3, "total_procs": 284},
  "verdict": {
    "bottleneck": "CPU_COMPUTE_BOUND",
    "is_issue": false,
    "next_steps": ["No immediate intervention needed."],
    "oversubscribed": false,
    "productivity": "PRODUCTIVE_COMPUTE",
    "summary": "Productive CPU compute (91.4% busy, 16 runnable on 16 cores)."
  },
  "version": "0.6.0",
  "workloads": [
    {
      "cores_equiv": 14.62,
      "count": 16,
      "cpu_pct_max": 98.4,
      "cpu_pct_total": 1462.0,
      "evidence": "42/100 tasks logged (42%); 3 log(s) grew in window; tail: shard 042 complete (acc=0.91)",
      "is_issue": false,
      "launcher": "xargs -P 16",
      "productivity": "YES",
      "rss_total_mib": 6553.6,
      "sys_ratio": 0.057,
      "workload": "scripts/eval_shard.py (xargs -P 16)",
      "workload_key": "scripts/eval_shard.py"
    }
  ]
}
```

---

**Navigation:** [← Previous: Chapter 7 — Network & Systemd Cgroup Watch](07-network-and-systemd-watch.md) | [↑ Back to User's Guide](README.md) | [↑ Project README](../../README.md)
