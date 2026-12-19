# User systemd Timers for `sysadmin-tools`

Optional low-overhead oneshot samplers (`Nice=10`, `IOSchedulingClass=best-effort`, `TimeoutStartSec=30`, `MemoryMax=128M`) that append JSONL telemetry under `~/.local/state/sysadmin-tools/` every 5 minutes (`OnBootSec=2min`, `OnUnitActiveSec=5min`, `RandomizedDelaySec=15s`, `Persistent=true`) with built-in size-capped log rotation (`--log-max-mib 10 --log-keep 5`, keeping up to `*.1.jsonl`..`*.5.jsonl`).

| Unit Pair | Output JSONL | Notes |
| --- | --- | --- |
| `sys-investigate-sampler.service` / `.timer` | `~/.local/state/sysadmin-tools/investigate.jsonl` | Uses `--no-statvfs` so mounted storage stalls never block sampling |
| `sys-cpu-triage-sampler.service` / `.timer` | `~/.local/state/sysadmin-tools/cpu-triage.jsonl` | Uses `--no-file-stat` to skip stdout/stderr log `stat()` and tail reads |
| `sys-mem-watch-sampler.service` / `.timer` | `~/.local/state/sysadmin-tools/mem-watch.jsonl` | Captures `/proc/meminfo`, PSI, zram, and top memory consumers |

> `sys-investigate --diff-log` works on `investigate*.jsonl`, `cpu-triage*.jsonl`, and `mem-watch*.jsonl` (including rotated archives via glob patterns), as well as `sys-net-watch` and `sys-systemd-watch` JSONL logs.

## Prerequisites

Install standalone CLI copies into `~/.local/bin`:

```bash
./scripts/install.sh
```

## Install & Enable

Copy whichever sampler pair(s) you want (or all three) into `~/.config/systemd/user`:

```bash
mkdir -p ~/.config/systemd/user
cp packaging/systemd/sys-investigate-sampler.service packaging/systemd/sys-investigate-sampler.timer ~/.config/systemd/user/
cp packaging/systemd/sys-cpu-triage-sampler.service packaging/systemd/sys-cpu-triage-sampler.timer ~/.config/systemd/user/
cp packaging/systemd/sys-mem-watch-sampler.service packaging/systemd/sys-mem-watch-sampler.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now \
  sys-investigate-sampler.timer \
  sys-cpu-triage-sampler.timer \
  sys-mem-watch-sampler.timer
```

## Inspect

```bash
systemctl --user status \
  sys-investigate-sampler.timer sys-investigate-sampler.service \
  sys-cpu-triage-sampler.timer sys-cpu-triage-sampler.service \
  sys-mem-watch-sampler.timer sys-mem-watch-sampler.service
systemctl --user list-timers 'sys-*-sampler.timer'
journalctl --user -u sys-investigate-sampler.service -u sys-cpu-triage-sampler.service -u sys-mem-watch-sampler.service -n 50 --no-pager
tail -n 5 ~/.local/state/sysadmin-tools/*.jsonl
```

Compare recent baselines with `sys-investigate --diff-log`:

```bash
sys-investigate --diff-log ~/.local/state/sysadmin-tools/investigate.jsonl
sys-investigate --diff-log '~/.local/state/sysadmin-tools/investigate*.jsonl'
sys-investigate --diff-log ~/.local/state/sysadmin-tools/cpu-triage.jsonl
sys-investigate --diff-log ~/.local/state/sysadmin-tools/mem-watch.jsonl
```

## Disable & Remove

```bash
systemctl --user disable --now \
  sys-investigate-sampler.timer \
  sys-cpu-triage-sampler.timer \
  sys-mem-watch-sampler.timer
rm -f \
  ~/.config/systemd/user/sys-investigate-sampler.service ~/.config/systemd/user/sys-investigate-sampler.timer \
  ~/.config/systemd/user/sys-cpu-triage-sampler.service ~/.config/systemd/user/sys-cpu-triage-sampler.timer \
  ~/.config/systemd/user/sys-mem-watch-sampler.service ~/.config/systemd/user/sys-mem-watch-sampler.timer
systemctl --user daemon-reload
```
