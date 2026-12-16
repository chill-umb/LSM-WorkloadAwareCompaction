#!/usr/bin/env python3
"""Sample the machine while a run starts: memory, page-cache write-back, the
run's memory cgroup, the database device and the CPU clock (2026-12-16).

    sys_sampler.py --out sys_samples.jsonl --db-dir <db dir>
                   [--host-log host_log.jsonl] [--interval 5]
                   [--after-measure 120] [--max-seconds 1800]
                   [--cpus 0-7] [--controller-cpus 8]

One JSON line per sample, from before the tree's copy until --after-measure
seconds after the host log's measure_start stamp:
- /proc/meminfo (kB) and /proc/vmstat: free and cached memory, dirty and
  write-back pages, reclaim scans and steals (kswapd and direct), refaults;
- the run's memory cgroup (memory.current, memory.max, memory.stat): the
  process whose argv holds --db=<db dir> (the copy's shell, then db_bench);
- the database device's /sys/dev/block/<major>:<minor>/stat (sectors read
  and written, I/O time, requests in flight);
- the CPU clock (MHz, /proc/cpuinfo) of --cpus and --controller-cpus.
It stops at the end of that window, when the run's process has gone after
being seen, after --max-seconds, or on SIGTERM/SIGINT; the last line says
why. Read-only except --out. Standard library only.

Why: fullon-20261216 had four W2 runs whose first 30-40 s ran 7-9% slow (all
fcal), with no record of reclaim, dirty pages, disk traffic or clock to say
why (~/node_ops/diag/2026-12-16-fullon/review_of_rd_audit.md).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path

SCHEMA = 1
MEMINFO = ("MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached", "Dirty",
           "Writeback", "Active(file)", "Inactive(file)", "Shmem")
VMSTAT = ("nr_dirty", "nr_writeback", "nr_dirtied", "nr_written", "nr_file_pages",
          "pgpgin", "pgpgout", "pgmajfault", "pgscan_kswapd", "pgscan_direct",
          "pgsteal_kswapd", "pgsteal_direct", "allocstall_normal", "allocstall_movable",
          "workingset_refault_file", "workingset_activate_file")
CGROUP_STAT = ("anon", "file", "file_dirty", "file_writeback", "active_file",
               "inactive_file", "pgscan", "pgsteal", "pgmajfault",
               "workingset_refault_file")
# Documentation/admin-guide/iostats.rst, in order (4.18+ adds discards, 5.5+ flushes).
DISK_FIELDS = ("read_ios", "read_merges", "read_sectors", "read_ticks_ms",
               "write_ios", "write_merges", "write_sectors", "write_ticks_ms",
               "in_flight", "io_ticks_ms", "time_in_queue_ms",
               "discard_ios", "discard_merges", "discard_sectors", "discard_ticks_ms",
               "flush_ios", "flush_ticks_ms")


def expand_cpus(spec: str) -> list[int]:
    """A taskset -c list ("0-7,12") as CPU numbers; empty for ""."""
    out: list[int] = []
    for part in filter(None, (p.strip() for p in (spec or "").split(","))):
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def parse_meminfo(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        if key in MEMINFO and rest.split():
            out[key] = int(rest.split()[0])
    return out


def parse_vmstat(text: str, keep=VMSTAT) -> dict:
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in keep:
            out[parts[0]] = int(parts[1])
    return out


def parse_diskstat(text: str) -> dict:
    return dict(zip(DISK_FIELDS, (int(v) for v in text.split())))


def parse_cpu_mhz(text: str, cpus: list[int]) -> dict:
    """{cpu: MHz} of the listed CPUs from /proc/cpuinfo (x86 and most ARM
    kernels print "cpu MHz"; a CPU without one is left out)."""
    want, out, cpu = set(cpus), {}, None
    for line in text.splitlines():
        key, _, value = line.partition(":")
        key = key.strip()
        if key == "processor":
            cpu = int(value)
        elif key == "cpu MHz" and cpu in want:
            out[str(cpu)] = round(float(value), 1)
    return out


def block_device(path: Path) -> dict | None:
    """The block device holding `path` (or its nearest existing parent):
    name, major:minor and its stat file; None for a filesystem with no block
    device (tmpfs, overlay)."""
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    dev = os.stat(p).st_dev
    node = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}")
    if not (node / "stat").exists():
        return None
    return {"name": node.resolve().name, "dev": f"{os.major(dev)}:{os.minor(dev)}",
            "stat": str(node / "stat")}


def holds_db(pid: int, db_dir: str) -> bool:
    """Whether the process's argv holds --db=<db_dir> exactly; False once it
    has exited (a zombie's argv is empty) or its pid was reused."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return f"--db={db_dir}".encode() in argv


def find_run_pid(db_dir: str, me: int) -> int | None:
    """The lowest pid whose argv holds --db=<db_dir> exactly (never this
    process: its own argv holds the path only as a separate --db-dir value)."""
    found = [int(e.name) for e in os.scandir("/proc")
             if e.name.isdigit() and int(e.name) != me and holds_db(int(e.name), db_dir)]
    return min(found) if found else None


def cgroup_dir(pid: int) -> Path | None:
    """The process's cgroup v2 folder, None without one (v1 or gone)."""
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                d = Path("/sys/fs/cgroup") / line[3:].lstrip("/")
                return d if d.is_dir() else None
    except OSError:
        return None
    return None


def read(path, default=None):
    try:
        return Path(path).read_text()
    except OSError:
        return default


def cgroup_sample(d: Path) -> dict:
    out = {"path": str(d)}
    for name in ("memory.current", "memory.max"):
        v = read(d / name)
        if v is not None:
            v = v.strip()
            out[name] = int(v) if v.isdigit() else v
    stat = read(d / "memory.stat")
    if stat is not None:
        out["stat"] = parse_vmstat(stat, CGROUP_STAT)
    return out


class HostLogTail:
    """Reads the host log as it grows until its measure_start stamp; only
    whole lines are parsed."""

    def __init__(self, path: str | None):
        self.path, self.offset, self.measure_wall_us = path, 0, None

    def poll(self) -> int | None:
        if self.measure_wall_us is not None or not self.path:
            return self.measure_wall_us
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                chunk = f.read()
        except OSError:
            return None
        end = chunk.rfind(b"\n")
        if end < 0:
            return None
        self.offset += end + 1
        for line in chunk[:end].split(b"\n"):
            if b'"measure_start"' in line:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("type") == "stamp" and r.get("name") == "measure_start" and "wall_us" in r:
                    self.measure_wall_us = int(r["wall_us"])
                    break
        return self.measure_wall_us


class _Stop(Exception):
    pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--db-dir", required=True)
    ap.add_argument("--host-log")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--after-measure", type=float, default=120.0)
    ap.add_argument("--max-seconds", type=float, default=1800.0)
    ap.add_argument("--cpus", default="")
    ap.add_argument("--controller-cpus", default="")
    a = ap.parse_args(argv)
    if a.interval <= 0 or a.after_measure < 0 or a.max_seconds <= 0:
        ap.error("--interval and --max-seconds must be positive, --after-measure not negative")

    state = {"sleeping": False, "signal": None}

    def on_signal(signum, _frame):
        state["signal"] = signum
        if state["sleeping"]:
            raise _Stop()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    db_dir = os.path.abspath(a.db_dir)
    cpus, ctl = expand_cpus(a.cpus), expand_cpus(a.controller_cpus)
    device = block_device(Path(db_dir))
    tail = HostLogTail(a.host_log)
    me, pid, cg, seen = os.getpid(), None, None, False
    start = time.monotonic()
    n, reason = 0, None
    with open(a.out, "w", buffering=1) as out:
        out.write(json.dumps({"type": "header", "schema": SCHEMA, "db_dir": db_dir, "device": device,
                              "interval_s": a.interval, "after_measure_s": a.after_measure,
                              "max_seconds": a.max_seconds, "cpus": cpus, "controller_cpus": ctl,
                              "meminfo_unit": "kB", "wall_us": time.time_ns() // 1000}) + "\n")
        while True:
            if pid is None or not holds_db(pid, db_dir):
                if pid is not None:
                    seen = True
                pid = find_run_pid(db_dir, me)
            # Read every time: systemd-run moves the run into its scope just after it starts.
            cg = cgroup_dir(pid) if pid is not None else None
            measure = tail.poll()
            now_us = time.time_ns() // 1000
            rec = {"type": "sample", "wall_us": now_us, "elapsed_s": round(time.monotonic() - start, 3),
                   "since_measure_s": None if measure is None else round((now_us - measure) / 1e6, 3),
                   "pid": pid, "meminfo": parse_meminfo(read("/proc/meminfo", "")),
                   "vmstat": parse_vmstat(read("/proc/vmstat", ""))}
            if device:
                stat = read(device["stat"])
                if stat is not None:
                    rec["disk"] = parse_diskstat(stat)
            if cg is not None:
                rec["cgroup"] = cgroup_sample(cg)
            if cpus or ctl:
                info = read("/proc/cpuinfo", "")
                rec["mhz"] = parse_cpu_mhz(info, cpus)
                rec["controller_mhz"] = parse_cpu_mhz(info, ctl)
            out.write(json.dumps(rec) + "\n")
            n += 1
            if state["signal"] is not None:
                reason = f"signal {state['signal']}"
            elif measure is not None and now_us >= measure + a.after_measure * 1e6:
                reason = "window done"
            elif seen and pid is None:
                reason = "run ended"
            elif time.monotonic() - start >= a.max_seconds:
                reason = "max time"
            if reason:
                break
            delay = a.interval - ((time.monotonic() - start) % a.interval)
            state["sleeping"] = True
            try:
                if state["signal"] is None:
                    time.sleep(delay)
            except _Stop:
                pass
            finally:
                state["sleeping"] = False
        out.write(json.dumps({"type": "end", "reason": reason, "samples": n,
                              "measure_start_wall_us": tail.measure_wall_us,
                              "wall_us": time.time_ns() // 1000}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
