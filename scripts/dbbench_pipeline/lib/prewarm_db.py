#!/usr/bin/env python3
"""Read a database's tables into the page cache and prove it (C5, 2026-12-14).

    prewarm_db.py <db_dir> [--out prewarm.json] [--min-pct 99.9] [--max-passes 4]

Reads every file of <db_dir> sequentially (1 MiB reads, no Python buffering)
until at least --min-pct of its *.sst pages are resident, by mincore(2) on a
private mapping, checking after each pass; at most --max-passes passes. Exit
1 if residency stays below --min-pct, so a memory cap too small for the copy,
or too little RAM, never yields a run silently read from the SSD. --out gets
one JSON record (written atomically): residency before, after each pass and
at the end, bytes, seconds, and the cgroup's memory.max when readable.

Spec: ~/node_ops/drafts/2026-12-14-calibration-and-l0-prior-fixes-spec.md
(Fix C5); the method is the owner's w2warm driver of 2026-12-13
(~/node_ops/diag/w2warm-20261213/warm.py, observe.py) and Phase 0's
(~/node_ops/diag/2026-12-14-c6-20g-check/driver.py). Standard library only.
"""
from __future__ import annotations

import argparse
import ctypes as ct
import json
import mmap
import os
import sys
import time
from pathlib import Path

PAGE = mmap.PAGESIZE
CHUNK = 1 << 20


def tables(folder: Path) -> list[Path]:
    return sorted(p for p in folder.glob("*.sst") if p.is_file() and not p.is_symlink())


def residency(folder: Path) -> dict:
    """Resident pages of folder's *.sst files (files that vanish are skipped)."""
    libc = ct.CDLL(None, use_errno=True)
    pages = hot = size = files = 0
    for path in tables(folder):
        try:
            handle = path.open("rb")
        except FileNotFoundError:
            continue
        with handle:
            length = os.fstat(handle.fileno()).st_size
            if length == 0:
                continue
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_COPY) as mm:
                n = (len(mm) + PAGE - 1) // PAGE
                vec = (ct.c_ubyte * n)()
                addr = ct.addressof(ct.c_char.from_buffer(mm))
                if libc.mincore(ct.c_void_p(addr), ct.c_size_t(len(mm)), vec):
                    err = ct.get_errno()
                    raise OSError(err, os.strerror(err), str(path))
                files += 1
                pages += n
                hot += sum(b & 1 for b in bytes(vec))
                size += len(mm)
    return {"files": files, "bytes": size, "pages": pages, "resident": hot,
            "pct": 100.0 * hot / pages if pages else 100.0}


def read_all(folder: Path) -> int:
    """Read every regular file of folder once; the bytes read."""
    buf = bytearray(CHUNK)
    total = 0
    for path in sorted(p for p in folder.iterdir() if p.is_file() and not p.is_symlink()):
        try:
            with path.open("rb", buffering=0) as handle:
                while (got := handle.readinto(buf)):
                    total += got
        except FileNotFoundError:
            continue
    return total


def memory_max() -> str | None:
    try:
        rel = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1].lstrip("/")
        return (Path("/sys/fs/cgroup") / rel / "memory.max").read_text().strip()
    except (OSError, IndexError):
        return None


def prewarm(folder: Path, min_pct: float = 99.9, max_passes: int = 4) -> dict:
    if not folder.is_dir():
        raise ValueError(f"{folder} is not a folder")
    if not tables(folder):
        raise ValueError(f"no *.sst in {folder}")
    start = time.time()
    record = {"db": str(folder), "min_pct": min_pct, "max_passes": max_passes,
              "memory_max": memory_max(), "before": residency(folder), "passes": []}
    last = record["before"]
    for n in range(1, max_passes + 1):
        if last["pct"] >= min_pct and n > 1:
            break
        t0 = time.time()
        read = read_all(folder)
        last = residency(folder)
        record["passes"].append({**last, "pass": n, "read_bytes": read,
                                 "seconds": time.time() - t0})
        if last["pct"] >= min_pct:
            break
    record.update(final=last, final_pct=last["pct"], ok=last["pct"] >= min_pct,
                  seconds=time.time() - start)
    return record


def write_atomic(path: Path, record: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, indent=1) + "\n")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("db", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--min-pct", type=float, default=99.9)
    parser.add_argument("--max-passes", type=int, default=4)
    args = parser.parse_args(argv)
    if not (0 < args.min_pct <= 100) or args.max_passes < 1:
        parser.error("--min-pct must be in (0, 100] and --max-passes >= 1")
    try:
        record = prewarm(args.db, args.min_pct, args.max_passes)
    except (ValueError, OSError) as error:
        print(f"[prewarm] {error}", file=sys.stderr)
        return 1
    if args.out:
        write_atomic(args.out, record)
    print(f"[prewarm] {args.db}: {record['before']['pct']:.2f}% -> {record['final_pct']:.3f}% "
          f"resident of {record['final']['bytes'] / 2**30:.2f} GiB in {len(record['passes'])} "
          f"pass(es), {record['seconds']:.1f} s")
    if not record["ok"]:
        print(f"[prewarm] {args.db}: only {record['final_pct']:.3f}% resident after "
              f"{len(record['passes'])} passes (want {args.min_pct}%)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
