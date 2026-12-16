#!/usr/bin/env python3
"""Read a database's tables into the page cache and prove it (C5, 2026-12-14).

    prewarm_db.py <db_dir> [--out prewarm.json] [--min-pct 99.9] [--max-passes 4]
    prewarm_db.py --evict <dir> [dir ...] [--out evict.json] [--max-pct 1.0] [--allow-no-tables]
    prewarm_db.py --sweep <dir> [dir ...] [--min-bytes N] [--out sweep.json]

Eviction flushes each regular file, asks Linux to release its cached pages
and checks table residency. For log folders without tables, --allow-no-tables
checks all regular files. Neither --evict nor prewarm follows symlinks or
recurses. --sweep walks one or more directory trees without following symlinks,
flushes once via sync(2), and releases cached pages for regular files of at
least --min-bytes bytes (best-effort, non-destructive).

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
import errno
import json
import mmap
import os
import stat
import sys
import time
from pathlib import Path

PAGE = mmap.PAGESIZE
CHUNK = 1 << 20


def tables(folder: Path) -> list[Path]:
    return sorted(p for p in folder.glob("*.sst") if p.is_file() and not p.is_symlink())


def regular_files(folder: Path, exclude: set[Path] | None = None) -> list[Path]:
    return sorted(p for p in folder.iterdir() if not p.is_symlink() and p.is_file()
                  and (not exclude or p.resolve() not in exclude))


def residency(folder: Path) -> dict:
    """Resident pages of folder's *.sst files (files that vanish are skipped)."""
    return residency_of(tables(folder))


def residency_of(paths: list[Path], empty_pct: float = 100.0) -> dict:
    libc = ct.CDLL(None, use_errno=True)
    pages = hot = size = files = 0
    for path in paths:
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
            "pct": 100.0 * hot / pages if pages else empty_pct}


def read_all(folder: Path) -> int:
    """Read every regular file of folder once; the bytes read."""
    buf = bytearray(CHUNK)
    total = 0
    for path in regular_files(folder):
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


def evict_one(folder: Path, max_pct: float = 1.0, allow_no_tables: bool = False,
              exclude: set[Path] | None = None) -> dict:
    if not folder.is_dir():
        raise ValueError(f"{folder} is not a folder")
    paths = regular_files(folder, exclude)
    ssts = [p for p in paths if p.name.endswith(".sst")]
    if not ssts and not allow_no_tables:
        raise ValueError(f"no *.sst in {folder}")
    check_files = ssts or paths
    before = residency_of(check_files, empty_pct=0.0)
    start = time.time()
    files = size = 0
    for path in paths:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        try:
            # DONTNEED may leave dirty pages behind. Some filesystems refuse
            # fsync on a read-only descriptor, so always check residency.
            try:
                os.fsync(fd)
            except OSError as error:
                if error.errno not in (errno.EBADF, errno.EINVAL, errno.EROFS):
                    raise
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            files += 1
            size += os.fstat(fd).st_size
        finally:
            os.close(fd)
    after = residency_of(check_files, empty_pct=0.0)
    return {"dir": str(folder), "scope": "sst" if ssts else "all",
            "evicted_files": files, "evicted_bytes": size, "before": before, "after": after,
            "final_pct": after["pct"], "max_pct": max_pct, "ok": after["pct"] <= max_pct,
            "seconds": time.time() - start}


def evict(folders: list[Path], max_pct: float = 1.0, allow_no_tables: bool = False,
          exclude: set[Path] | None = None) -> dict:
    targets = [evict_one(folder, max_pct, allow_no_tables, exclude) for folder in folders]
    return {"mode": "evict", "max_pct": max_pct, "memory_max": memory_max(),
            "targets": targets, "ok": all(r["ok"] for r in targets),
            "seconds": sum(r["seconds"] for r in targets)}


def sweep_one(folder: Path, min_bytes: int = 0, exclude: set[Path] | None = None) -> dict:
    """Recursively drop page cache for regular files >= min_bytes under folder
    without following symlinks. Callers should flush dirty pages (os.sync) first."""
    if not folder.is_dir():
        raise ValueError(f"{folder} is not a folder")
    start = time.time()
    files = size = skipped = 0
    for root, dirs, names in os.walk(folder, followlinks=False):
        # Never descend into symlinked directories.
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for name in names:
            path = os.path.join(root, name)
            try:
                st = os.lstat(path)
            except OSError:
                skipped += 1
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size < min_bytes:
                continue
            if exclude and Path(path).resolve() in exclude:
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                skipped += 1
                continue
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                files += 1
                size += st.st_size
            except OSError:
                skipped += 1
            finally:
                os.close(fd)
    return {"dir": str(folder), "min_bytes": min_bytes, "evicted_files": files,
            "evicted_bytes": size, "skipped": skipped, "ok": True,
            "seconds": time.time() - start}


def sweep(folders: list[Path], min_bytes: int = 0, exclude: set[Path] | None = None) -> dict:
    for folder in folders:
        if not folder.is_dir():
            raise ValueError(f"{folder} is not a folder")
    os.sync()
    targets = [sweep_one(folder, min_bytes, exclude) for folder in folders]
    return {"mode": "sweep", "min_bytes": min_bytes, "memory_max": memory_max(),
            "targets": targets, "ok": True, "seconds": sum(r["seconds"] for r in targets)}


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
    parser.add_argument("dbs", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--evict", action="store_true")
    parser.add_argument("--sweep", action="store_true")
    parser.add_argument("--min-bytes", type=int, default=0)
    parser.add_argument("--max-pct", type=float, default=1.0)
    parser.add_argument("--allow-no-tables", action="store_true")
    parser.add_argument("--min-pct", type=float, default=99.9)
    parser.add_argument("--max-passes", type=int, default=4)
    args = parser.parse_args(argv)
    if args.evict and args.sweep:
        parser.error("use at most one of --evict and --sweep")
    if args.sweep:
        if args.min_bytes < 0:
            parser.error("--min-bytes must be >= 0")
        try:
            record = sweep(args.dbs, args.min_bytes,
                           {args.out.resolve()} if args.out else None)
            if args.out:
                write_atomic(args.out, record)
        except (ValueError, OSError) as error:
            print(f"[sweep] {error}", file=sys.stderr)
            return 1
        for r in record["targets"]:
            print(f"[sweep] {r['dir']}: released cache for {r['evicted_files']} files "
                  f"({r['evicted_bytes'] / 2**30:.2f} GiB), {r['seconds']:.1f} s")
        return 0
    if args.evict:
        if not 0 <= args.max_pct <= 100:
            parser.error("--max-pct must be in [0, 100]")
        try:
            record = evict(args.dbs, args.max_pct, args.allow_no_tables,
                           {args.out.resolve()} if args.out else None)
            if args.out:
                write_atomic(args.out, record)
        except (ValueError, OSError) as error:
            print(f"[evict] {error}", file=sys.stderr)
            return 1
        for r in record["targets"]:
            print(f"[evict] {r['dir']}: {r['before']['pct']:.2f}% -> {r['final_pct']:.3f}% "
                  f"resident of {r['after']['bytes'] / 2**30:.2f} GiB ({r['scope']}), {r['seconds']:.1f} s")
            if not r["ok"]:
                print(f"[evict] {r['dir']}: still {r['final_pct']:.3f}% resident "
                      f"(want <= {args.max_pct}%)", file=sys.stderr)
        return 0 if record["ok"] else 1
    if len(args.dbs) != 1:
        parser.error("prewarm takes exactly one database folder")
    db = args.dbs[0]
    if not (0 < args.min_pct <= 100) or args.max_passes < 1:
        parser.error("--min-pct must be in (0, 100] and --max-passes >= 1")
    try:
        record = prewarm(db, args.min_pct, args.max_passes)
    except (ValueError, OSError) as error:
        print(f"[prewarm] {error}", file=sys.stderr)
        return 1
    if args.out:
        write_atomic(args.out, record)
    print(f"[prewarm] {db}: {record['before']['pct']:.2f}% -> {record['final_pct']:.3f}% "
          f"resident of {record['final']['bytes'] / 2**30:.2f} GiB in {len(record['passes'])} "
          f"pass(es), {record['seconds']:.1f} s")
    if not record["ok"]:
        print(f"[prewarm] {db}: only {record['final_pct']:.3f}% resident after "
              f"{len(record['passes'])} passes (want {args.min_pct}%)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
