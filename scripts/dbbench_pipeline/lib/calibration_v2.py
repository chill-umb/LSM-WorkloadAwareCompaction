#!/usr/bin/env python3
"""Cost model 2's one-session calibrations (PREREGISTRATION D-24 §2, the
exploratory track; designs from D-23 §4 and D-24 §1 items 1, 10, 11): the
fits that turn calibration runs into a calibration file for stage 30
(provisional_prices_v2.py). The runs come from the operator's runner
(~/node_ops/diag/calib_v2.sh); every price here is core-seconds.

    calibration_v2.py jobs --run DIR [--run DIR ...] --out cal_jobs.json
        Job prices from host-log spans (A11, D-23 §4(c)): span = c_job(kind)
        + c_cr (S + O) + c_w X. c_cr is kept only when identified (positive
        and at least twice its standard error, which the garbage-heavy
        neighbour's jobs make possible, D-24 item 11); otherwise the
        combined fit is written, c_cr = 0, with c_cr_combined. Also the L0
        merges' spans in operations (n_win, D-23 §7 A) and the reference
        compaction traffic (D-24 §4).

    calibration_v2.py foreground --runs DIR --base prices.json --out cal_fg.json
        The quiet foreground prices and kappa from the runner's table
        (DIR/rows.jsonl, one row per run, written by `rows`).

    calibration_v2.py rows --runs DIR
        Parses every run directory below DIR (its stdout.txt, run.env and,
        for a neighbour arm, the neighbour's host log) into DIR/rows.jsonl.

Foreground (D-23 §4(b), (d); all tables open, so no reopens):
- c_put: the in-store Put (rocksdb.db.write.micros) of a Put-only run with
  compactions off and the write-ahead log off;
- c_mt: perf context get_from_memtable_time per Get of a run that reads
  over a populated memtable; c0_get: a quiet Get's in-store time
  (rocksdb.db.get.micros) less its memtable search and its filter probes and
  block reads at stage 18's prices;
- c_st and c_ib: seekrandom at several seek_nexts on trees of two data-block
  sizes, per-scan time = a + c_st steps + c_ib iterator blocks (the data
  blocks a scan touches beyond those of its seek at seek_nexts 0);
- c0_sc: the scan set-up timer (set-up plus teardown per iterator) plus the
  seek's in-store time (rocksdb.db.seek.micros) less its run seeks at c_sk,
  at seek_nexts 0.
kappa (A10): each loaded run's slowdown against its quiet twin,
s = t / t_quiet - 1, is fitted per step type to kappaB v + kappaJ busy,
with v the neighbour's job bytes per second, Y = X + lambda (S + O), and
busy its mean number of running jobs, over the reader's window. lambda is
chosen on a grid by the pooled residual. A coefficient is kept only when
identified (two standard errors); the basis is reported. The step types the
runs measure are probe (readmissing), block (readrandom), seek (seekrandom,
seek_nexts 0), step (seekrandom, seek_nexts > 0) and put (Put-only); the
others take a stated stand-in.

Fixes of 2026-12-14 (spec ~/node_ops/drafts/2026-12-14-calibration-and-l0-
prior-fixes-spec.md; Phase 0 in ~/node_ops/diag/2026-12-14-c6-20g-check):
- C1: ols fits on unit-norm columns (bytes/s ~1e8 next to busy ~1 had left
  x'x near singular), and a term that is not identified is dropped and the
  fit redone without it, so the kept term is not the two-term partial slope.
  lambda is 0 unless some step type keeps a byte term at some lambda.
- C2: c_mt comes from the mtfill timer run (perf level 4, the suite's write
  buffer half full), not the 1 GiB memtable run (kept as a fallback).
- C3: a scan's steps are priced apart from its seek: a loaded seek_nexts > 0
  run's time less its paired seek_nexts 0 run (same repeat, arm and tree,
  similar busy), over the quiet advance time; unpaired runs subtract the
  seek fit's prediction instead.
- C6-1: when the runs record the neighbour's foreground write rate
  (writer_bps) and a writer-only arm (nbwriter, no jobs) exists, the rate is
  a nuisance column: its slowdown is reported (writer_nuisance), never
  charged to the jobs.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

import numpy as np

import cost_model_v2 as cm

RESULT = re.compile(r"^(\w+)\s+:\s+([\d.]+) micros/op .*? ([\d.]+) seconds (\d+) operations;", re.M)
TICKER = re.compile(r"^(rocksdb\.[\w.\-]+) COUNT : (\d+)", re.M)
HIST = re.compile(r"^(rocksdb\.db\.(?:get|seek|write)\.micros) .*?COUNT : (\d+) SUM : (\d+)", re.M)
PERF_PAIR = re.compile(r"\b(\w+) = (\d+)(?![\d@])")
EVENT = re.compile(r"EVENT_LOG_v1 (\{.*\})\s*$")
LAMBDA_GRID = (0.0, 0.25, 0.5, 1.0)
# Step types without their own runs take a stand-in, stated in the output.
STAND_INS = {"reopen": "block", "iblock": "step", "memtable": "block",
             "get0": "block", "scan0": "seek"}
DATA_BLOCKS = ("rocksdb.block.cache.data.hit", "rocksdb.block.cache.data.miss")


# --- least squares --------------------------------------------------------

def ols(x: np.ndarray, y: np.ndarray):
    """Coefficients, standard errors and the residual sum of squares, fitted
    on unit-norm columns (C1): scaling changes neither the fitted values nor
    the residuals, but keeps x'x well conditioned when one column is bytes
    per second (~1e8) and another a job count (~1)."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    norms = np.linalg.norm(x, axis=0)
    scale = np.where(norms > 0, norms, 1.0)
    xs = x / scale
    coef_s, *_ = np.linalg.lstsq(xs, y, rcond=None)
    resid = y - xs @ coef_s
    rss = float(resid @ resid)
    dof = max(len(y) - xs.shape[1], 1)
    cov_s = np.linalg.pinv(xs.T @ xs) * rss / dof
    return coef_s / scale, np.sqrt(np.maximum(np.diag(cov_s), 0.0)) / scale, rss


def identified(value: float, se: float) -> bool:
    return value > 0 and value >= 2 * se


def refit(cols: dict, y: np.ndarray, main: list, nuisance: list = ()) -> dict:
    """C1's refit rule over the main terms; nuisance columns are always in
    the fit and kept whatever their sign. Fit all main terms; if only some
    are identified, fit again with those alone (each kept only if still
    identified); if none is, take the one-term fit with the lowest residual
    among those whose term is identified; else no main term. The coefficients,
    errors and residual returned are those of the final fit."""
    def fit(names):
        use = list(names) + list(nuisance)
        if not use:
            return {}, {}, float(np.dot(y, y))
        c, se, rss = ols(np.column_stack([cols[n] for n in use]), y)
        return dict(zip(use, map(float, c))), dict(zip(use, map(float, se))), rss

    c, se, _ = fit(main)
    ok = [n for n in main if identified(c[n], se[n])]
    # Columns that cannot be told apart (rank-deficient once scaled) give a
    # minimum-norm split and meaningless errors: then no term counts as
    # identified jointly, and the one-term fits decide.
    xs = np.column_stack([cols[n] for n in list(main) + list(nuisance)]).astype(float)
    norms = np.linalg.norm(xs, axis=0)
    xs = xs / np.where(norms > 0, norms, 1.0)
    if len(main) > 1 and np.linalg.matrix_rank(xs, tol=1e-9) < xs.shape[1]:
        ok = []
    if ok and len(ok) < len(main):
        c, se, _ = fit(ok)
        ok = [n for n in ok if identified(c[n], se[n])]
    elif not ok:
        best = None
        for n in main:
            c1, se1, rss1 = fit([n])
            if identified(c1[n], se1[n]) and (best is None or rss1 < best[1]):
                best = (n, rss1)
        ok = [best[0]] if best else []
    c, se, rss = fit(ok)
    coef = {n: (c[n] if n in ok else 0.0) for n in main}
    coef.update({n: c[n] for n in nuisance})
    return {"coef": coef, "se": {n: se.get(n, math.nan) for n in list(main) + list(nuisance)},
            "rss": rss, "kept": ok}


# --- job prices -----------------------------------------------------------

def events_of(log: Path) -> list[dict]:
    out = []
    with open(log, errors="replace") as handle:
        for line in handle:
            match = EVENT.search(line)
            if match:
                try:
                    out.append(json.loads(match.group(1)))
                except json.JSONDecodeError:
                    pass
    return out


def run_jobs(run: Path) -> tuple[list, dict]:
    """A run's measured-phase jobs (cost_model_v2.Job) and its phase."""
    records = [json.loads(line) for line in
               (run / "host_log.jsonl").read_text().splitlines() if line.strip()]
    at = {r["name"]: i for i, r in enumerate(records) if r.get("type") == "stamp"}
    sizes, spans = {}, {}
    if records[0].get("schema", 0) < 3:
        started, finished = {}, {}
        flush_jobs = set()
        for e in events_of(run / "rocksdb_LOG.txt"):
            kind = e.get("event")
            if kind == "flush_started":
                started[e["job"]] = e["time_micros"]
                flush_jobs.add(e["job"])
            elif kind == "flush_finished":
                finished[e["job"]] = e["time_micros"]
            elif kind == "table_file_creation" and e.get("job") in flush_jobs:
                sizes[e["job"]] = sizes.get(e["job"], 0) + e.get("file_size", 0)
        spans = {j: (finished[j] - started[j]) / 1e6 for j in finished
                 if j in started}
    jobs = cm.jobs_from_host_log(records, at["measure_start"], at["drain_end"],
                                 sizes, spans)
    start, end = records[at["measure_start"]], records[at["drain_end"]]
    phase = {"seconds": (end["t_us"] - start["t_us"]) / 1e6,
             "mix_end_op": records[at["drain_start"]]["op"]}
    return jobs, phase


def fit_jobs(jobs: list) -> dict:
    """Separate and combined fits over jobs with a span; the chosen one."""
    rows = [j for j in jobs if j.span_s is not None]
    if not rows:
        raise ValueError("no job has a span")
    kinds = list(cm.KINDS)

    def design(combined):
        x = np.zeros((len(rows), len(kinds) + (1 if combined else 2)))
        for i, j in enumerate(rows):
            x[i, kinds.index(j.kind)] = 1
            if j.kind != "move":
                if combined:
                    x[i, -1] = j.x / 1e6
                else:
                    x[i, -2] = (j.s + j.o) / 1e6
                    x[i, -1] = j.x / 1e6
        return x

    y = np.array([j.span_s for j in rows])
    out = {}
    # Bytes read exactly proportional to bytes written leave the separate
    # fit rank-deficient; its pseudo-inverse errors would hide that.
    separate = design(False)
    full_rank = (np.linalg.matrix_rank(separate,
                                       tol=1e-9 * np.linalg.norm(separate, 2))
                 == separate.shape[1])
    for name, combined in (("separate", False), ("combined", True)):
        coef, se, rss = ols(design(combined), y)
        names = kinds + (["c_w"] if combined else ["c_cr", "c_w"])
        scale = [1.0] * len(kinds) + [1e-6] * (1 if combined else 2)
        out[name] = {n: float(c * s) for n, c, s in zip(names, coef, scale)}
        out[name + "_se"] = {n: float(e * s) for n, e, s in zip(names, se, scale)}
        out[name + "_rmse_s"] = math.sqrt(rss / len(y))
    sep, sep_se = out["separate"], out["separate_se"]
    use_separate = full_rank and identified(sep["c_cr"], sep_se["c_cr"])
    chosen = out["separate" if use_separate else "combined"]
    out["c_cr_combined"] = not use_separate
    out["core_seconds"] = {
        **{f"job_{k}": chosen[k] for k in kinds},
        "c_w": chosen["c_w"], "c_cr": chosen.get("c_cr", 0.0) if use_separate else 0.0}
    out["counts"] = {k: sum(j.kind == k for j in rows) for k in kinds}
    bad = [k for k in kinds if out["counts"][k] and chosen[k] <= 0]
    if bad or chosen["c_w"] <= 0:
        raise ValueError(f"non-positive job prices for {bad or ['c_w']}: "
                         "the fit does not identify them")
    return out


def jobs_command(args) -> int:
    jobs, l0_ops, traffic = [], [], []
    # D-24 item 11: a garbage-heavy neighbour's jobs, whose merges read far
    # more than they write, identify c_cr. Its whole host log counts.
    for log in args.neighbour_log or []:
        records = [json.loads(line) for line in log.read_text().splitlines()
                   if line.strip()]
        jobs += cm.jobs_from_host_log(records, 0, len(records), {}, {})
    for run in args.run:
        run_jobs_, phase = run_jobs(run)
        jobs += run_jobs_
        l0_ops += [j.n_end - j.n_begin for j in run_jobs_
                   if j.kind == "l0" and j.n_begin is not None and
                   j.n_end <= phase["mix_end_op"]]
        written = sum(j.x for j in run_jobs_ if j.kind in ("l0", "deep"))
        traffic.append(written / phase["seconds"] / 1e6)
    fit = fit_jobs(jobs)
    pct = {q: float(np.percentile(l0_ops, q)) for q in (1, 5, 50)} if l0_ops else {}
    result = {"source": "calibration_v2.py jobs: " + ", ".join(map(str, args.run)),
              "core_seconds": fit["core_seconds"],
              "c_cr_combined": fit["c_cr_combined"],
              "reference_traffic_mb_s": float(np.mean(traffic)),
              "fit": {k: v for k, v in fit.items() if k != "core_seconds"},
              "l0_merge_span_ops_percentiles": pct}
    args.out.write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps({k: result[k] for k in ("core_seconds", "c_cr_combined",
                                             "reference_traffic_mb_s",
                                             "l0_merge_span_ops_percentiles")},
                     indent=1))
    return 0


# --- calibration runs -----------------------------------------------------

def parse_stdout(text: str) -> dict:
    """The measured benchmark's result line, tickers, in-store histograms
    and perf context (the last of each in the file)."""
    results = RESULT.findall(text)
    if not results:
        raise ValueError("no benchmark result line")
    bench, micros, seconds, ops = results[-1]
    perf = {}
    if "PERF_CONTEXT:" in text:
        line = text.rsplit("PERF_CONTEXT:", 1)[1].lstrip("\n").split("\n", 1)[0]
        perf = {k: int(v) for k, v in PERF_PAIR.findall(line)}
    return {"bench": bench, "micros_per_op": float(micros),
            "seconds": float(seconds), "ops": int(ops),
            "tickers": {k: int(v) for k, v in TICKER.findall(text)},
            "hist": {k: (int(c), int(s)) for k, c, s in HIST.findall(text)},
            "perf": perf}


def neighbour_load(records: list[dict], t0_wall_us: float,
                   t1_wall_us: float) -> dict:
    """The neighbour's jobs over the reader's window [t0, t1] (wall µs): the
    mean number running, by kind, and the bytes per second they write (X)
    and read (S + O), each job's bytes spread evenly over its span. Host-log
    times are steady-clock µs, mapped to wall µs by the header's pair."""
    header = records[0]
    offset = header["wall_us"] - header["t_us"]
    begins = {}
    length = (t1_wall_us - t0_wall_us) / 1e6
    out = {"busy_" + k: 0.0 for k in cm.KINDS}
    out.update(x_rate=0.0, read_rate=0.0, window_s=length)
    if length <= 0:
        return out
    for r in records:
        kind = r.get("type")
        if kind in ("job_begin", "flush_begin"):
            begins[(kind, r["job"])] = r
            continue
        if kind == "job_end" and r.get("ok") == 1:
            b = begins.get(("job_begin", r["job"]))
            k = ("move" if r["trivial"] else
                 "l0" if r["start_level"] == 0 else "deep")
            x = 0 if r["trivial"] else r["x"]
            read = 0 if r["trivial"] else r["s"] + r["o"]
        elif kind == "flush_end":
            b = begins.get(("flush_begin", r["job"]))
            k, x, read = "flush", r["x"], 0
        else:
            continue
        if b is None:
            continue
        a, z = b["t_us"] + offset, r["t_us"] + offset
        overlap = max(0.0, min(z, t1_wall_us) - max(a, t0_wall_us)) / 1e6
        if overlap <= 0:
            continue
        span = max((z - a) / 1e6, 1e-9)
        out["busy_" + k] += overlap / length
        out["x_rate"] += x * overlap / span / length
        out["read_rate"] += read * overlap / span / length
    return out


def per_op(row: dict) -> dict:
    """A row's per-operation measurements (core-seconds and counts)."""
    t = row["tickers"]
    ops = max(row["ops"], 1)

    def hist(name):
        count, total = row["hist"].get(name, (0, 0))
        return total / count / 1e6 if count else math.nan

    blocks = sum(t.get(n, 0) for n in DATA_BLOCKS)
    seeks = max(t.get("rocksdb.number.db.seek", 0), 1)
    gets = max(t.get("rocksdb.number.keys.read", 0), 1)
    setups = t.get("rocksdb.rl.scan.setup.count", 0)
    return {
        "wall": row["micros_per_op"] / 1e6,
        "get": hist("rocksdb.db.get.micros"),
        "seek": hist("rocksdb.db.seek.micros"),
        "put": hist("rocksdb.db.write.micros"),
        "probes": t.get("rocksdb.point.sst.probe", 0) / gets,
        "blocks_get": t.get("rocksdb.bloom.filter.full.positive", 0) / gets,
        "run_seeks": t.get("rocksdb.sorted.run.seek", 0) / seeks,
        "steps": (t.get("rocksdb.number.db.next.found", 0) +
                  t.get("rocksdb.number.iter.skip", 0)) / seeks,
        "data_blocks": blocks / ops,
        "setup": ((t.get("rocksdb.rl.scan.setup.nanos", 0) +
                   t.get("rocksdb.rl.scan.teardown.nanos", 0)) / setups / 1e9
                  if setups else math.nan),
        "memtable": (row["perf"].get("get_from_memtable_time", 0) /
                     max(row["perf"].get("get_from_memtable_count", 0), 1) / 1e9
                     if row["perf"].get("get_from_memtable_count") else math.nan),
    }


def rows_command(args) -> int:
    """run.env holds: label, kind (miss, hit, seek, put, memtable), arm
    (quiet or a neighbour arm), tree, nexts, perf_level, end_wall_us (and
    optionally start_wall_us), and for a neighbour arm neighbour_host_log."""
    rows = []
    for env in sorted(args.runs.glob("**/run.env")):
        meta = dict(line.split("=", 1) for line in env.read_text().splitlines()
                    if "=" in line)
        stdout = env.parent / "stdout.txt"
        try:
            row = parse_stdout(stdout.read_text(errors="replace"))
        except (OSError, ValueError) as error:
            print(f"[rows] {env.parent}: {error}", file=sys.stderr)
            continue
        row.update(meta)
        log = meta.get("neighbour_host_log")
        if log:
            records = [json.loads(line) for line in Path(log).read_text()
                       .splitlines() if line.strip()]
            # The reader's benchmark window: it ends as the process ends
            # (closing is short) and lasts its reported seconds, so the
            # database's opening is left out.
            end = float(meta["end_wall_us"])
            start = float(meta.get("start_wall_us",
                                   end - row["seconds"] * 1e6))
            row["neighbour"] = neighbour_load(records, start, end)
        rows.append(row)
    (args.runs / "rows.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows))
    print(f"[rows] {len(rows)} runs -> {args.runs / 'rows.jsonl'}")
    return 0


# --- foreground prices and kappa ------------------------------------------

# C6-1 (2026-12-14): a run whose device read more than this while the reader
# ran (20 MiB; a DB open reads a few MB of MANIFEST and OPTIONS) read from
# the SSD, not RAM: it is left out of every fit.
DISK_LIMIT_SECTORS = 40960


def warm_enough(row: dict) -> bool:
    try:
        return float(row.get("disk_sectors_read", 0)) <= DISK_LIMIT_SECTORS
    except (TypeError, ValueError):
        return True


def timed(row: dict) -> bool:
    """A perf-level-4 run: its per-step timers are on, which slows it, so
    it gives timers (the memtable search) and never times."""
    return row.get("perf_level", "1") != "1"


# The experiments' data-block tree in 38b's runs (the shared flags' block size).
FOLD_TREE = "b4k"


def fit_foreground(rows: list[dict], base_core: dict,
                   fold_iblock: bool | None = None) -> dict:
    """The quiet foreground prices (core-seconds) from quiet rows.

    fold_iblock (default: the binary counts no iterator blocks, i.e.
    cost_model_v2.TYPE_TICKERS["iblock"] is empty): c_ib is folded into c_st
    and set to 0 (owner, 2026-10-05, as in v5; applied in the fit 2026-11-08).
    A price whose count is always 0 adds nothing to J, so a split fit would
    price scans' block loads at zero: c_st takes c_ib times the iterator
    blocks per step of the FOLD_TREE scans instead."""
    if fold_iblock is None:
        fold_iblock = not cm.TYPE_TICKERS["iblock"]
    quiet = [r for r in rows if r.get("arm") == "quiet" and warm_enough(r)]
    m = {id(r): per_op(r) for r in quiet}
    out, notes = {}, {}
    puts = [m[id(r)]["put"] for r in quiet if r.get("kind") == "put"]
    if puts:
        out["c_put"] = float(np.nanmean(puts))
    # C2: the memtable search of the suite's write buffer, half full (mtfill
    # at perf level 4); the 1 GiB memtable run only when there is none.
    fills = [m[id(r)]["memtable"] for r in quiet
             if r.get("kind") == "mtfill" and timed(r)
             and not math.isnan(m[id(r)]["memtable"])]
    mts = [m[id(r)]["memtable"] for r in quiet
           if r.get("kind") == "memtable" and not math.isnan(m[id(r)]["memtable"])]
    if fills:
        out["c_mt"] = float(np.mean(fills))
        notes["c_mt"] = ("get_from_memtable_time per Get, mtfill timer runs "
                         "(perf level 4, the suite's write buffer half full)")
    elif mts:
        out["c_mt"] = float(np.mean(mts))
        notes["c_mt"] = ("fallback: get_from_memtable_time per Get of the 1 GiB "
                         "memtable run (no mtfill timer run)")
    gets = [m[id(r)] for r in quiet
            if r.get("kind") in ("hit", "miss") and not timed(r)]
    if gets:
        residual = [g["get"] - base_core["c_f"] * g["probes"] -
                    base_core["c_blk"] * g["blocks_get"] for g in gets]
        # The quiet tree's memtable is empty: its search is the part of the
        # residual the timer runs (perf level 4) attribute to the memtable.
        empty = [m[id(r)]["memtable"] for r in quiet
                 if r.get("kind") in ("hit", "miss") and
                 not math.isnan(m[id(r)]["memtable"])]
        out["c_get0"] = float(np.mean(residual) - (np.mean(empty) if empty else 0.0))
        notes["c_get0"] = ("Get time less filter probes and block reads at "
                           "stage 18's prices" + (" and the empty memtable's "
                                                  "search" if empty else ""))
    scans = [(r, m[id(r)]) for r in quiet
             if r.get("kind") == "seek" and not timed(r)]
    if scans:
        # c_st and c_ib: per-scan wall time on steps and iterator blocks.
        base_blocks = {}
        for r, s in scans:
            if int(r.get("nexts", 0)) == 0:
                base_blocks.setdefault(r.get("tree"), []).append(s["data_blocks"])
        x, y = [], []
        for r, s in scans:
            seek_blocks = np.mean(base_blocks.get(r.get("tree"), [0.0]))
            x.append([1.0, s["steps"], max(s["data_blocks"] - seek_blocks, 0.0)])
            y.append(s["wall"])
        x, y = np.array(x), np.array(y)
        if len({row[1] for row in x.tolist()}) >= 2:
            coef, se, _ = ols(x, y)
            out["c_st"] = float(coef[1])
            ib_ok = identified(float(coef[2]), float(se[2]))
            out["c_ib"] = float(coef[2]) if ib_ok else 0.0
            notes["c_ib"] = ("identified" if ib_ok else
                             "not identified (two block sizes needed): 0")
            notes["c_st"] = f"slope {coef[1]:.3e} ± {se[1]:.3e} s per step"
            if fold_iblock and out["c_ib"] > 0:
                seek_blocks = np.mean(base_blocks.get(FOLD_TREE, [0.0]))
                pairs = [(max(s["data_blocks"] - seek_blocks, 0.0), s["steps"])
                         for r, s in scans if r.get("tree") == FOLD_TREE
                         and int(r.get("nexts", 0)) > 0]
                steps = sum(p[1] for p in pairs)
                if not steps:
                    raise ValueError(f"no {FOLD_TREE} scan with steps: cannot fold c_ib")
                per_step = sum(p[0] for p in pairs) / steps
                split = (out["c_st"], out["c_ib"])
                out["c_st"] = split[0] + split[1] * per_step
                out["c_ib"] = 0.0
                notes["c_st"] += (f"; c_ib folded in (no iterator-block counter): "
                                  f"{split[0]:.4e} + {split[1]:.4e} x {per_step:.4f} "
                                  f"blocks per step ({FOLD_TREE}) = {out['c_st']:.4e}")
                notes["c_ib"] = (f"0: folded into c_st (split fit {split[1]:.4e} s per "
                                 f"iterator block; the binary counts none)")
        at0 = [s for r, s in scans if int(r.get("nexts", 0)) == 0]
        if at0:
            seek_part = np.nanmean([s["seek"] - base_core["c_sk"] * s["run_seeks"]
                                    for s in at0])
            setup = np.nanmean([s["setup"] for s in at0])
            out["c_sc0"] = float(max(seek_part, 0.0) +
                                 (setup if not math.isnan(setup) else 0.0))
    for key, value in out.items():
        if not (math.isfinite(value) and value >= 0):
            raise ValueError(f"{key} = {value}: not a price")
    return {"core_seconds": out, "notes": notes}


def quiet_time(rows: list[dict], row: dict) -> float:
    """The in-store time per operation of the row's quiet twins."""
    key = lambda r: (r.get("kind"), r.get("tree"), r.get("nexts", "0"))
    twins = [per_op(r) for r in rows
             if r.get("arm") == "quiet" and key(r) == key(row) and not timed(r)
             and warm_enough(r)]
    return float(np.nanmean([time_of(row.get("kind"), t) for t in twins])) \
        if twins else math.nan


def time_of(kind: str, measured: dict) -> float:
    return {"hit": measured["get"], "miss": measured["get"],
            "put": measured["put"]}.get(kind, measured["wall"])


KIND_TYPE = {"miss": "probe", "hit": "block", "put": "put"}
REPEAT_TAG = re.compile(r"^(r\d+)-")
# C3: a loaded scan and its seek_nexts 0 twin are paired when their
# neighbours ran about as many jobs (within a quarter, or 0.05 when idle).
PAIR_BUSY = 0.25


def repeat_tag(row: dict) -> str:
    """The repeat of a run's label (r1-nb16-hit -> r1), or ''."""
    m = REPEAT_TAG.match(str(row.get("label", "")))
    return m.group(1) if m else ""


def busy_of(neighbour: dict) -> float:
    return sum(neighbour.get("busy_" + k, 0.0) for k in cm.KINDS)


def quiet_wall(rows: list[dict], tree, nexts) -> float:
    twins = [per_op(r)["wall"] for r in rows
             if r.get("arm") == "quiet" and r.get("kind") == "seek" and not timed(r)
             and warm_enough(r)
             and r.get("tree") == tree and str(r.get("nexts", "0")) == str(nexts)]
    return float(np.mean(twins)) if twins else math.nan


def fit_kappa(rows: list[dict]) -> dict:
    """kappa^B and kappa^J per measured step type, and lambda (A10), with the
    fixes C1 (scaled fit, refit), C3 (steps apart from the seek) and, when
    the runs record it, C6-1's writer-rate nuisance column."""
    loaded = []
    for r in rows:
        if r.get("arm") == "quiet" or "neighbour" not in r or timed(r) or not warm_enough(r):
            continue
        kind = r.get("kind")
        nexts = int(r.get("nexts", 0))
        x_type = KIND_TYPE.get(kind) or (
            "seek" if kind == "seek" and nexts == 0 else
            "step" if kind == "seek" else None)
        if x_type is not None:
            loaded.append((x_type, r))
    if not loaded:
        raise ValueError("no loaded run with a quiet twin")
    writer = (all("writer_bps" in r for _, r in loaded) and
              any(r.get("arm") == "nbwriter" and busy_of(r["neighbour"]) < 1e-9
                  for _, r in loaded))
    nuisance = ["w"] if writer else []

    # Plain slowdowns (every type but step).
    plain = {}
    for x_type, r in loaded:
        if x_type == "step":
            continue
        quiet = quiet_time(rows, r)
        if quiet > 0:
            plain.setdefault(x_type, []).append(
                (time_of(r.get("kind"), per_op(r)) / quiet - 1, r))
    # C3: seek_nexts 0 twins by (repeat, arm, tree), and by (arm, tree).
    zeros, zeros_any = {}, {}
    for x_type, r in loaded:
        if x_type == "seek":
            zeros.setdefault((repeat_tag(r), r.get("arm"), r.get("tree")), []).append(r)
            zeros_any.setdefault((r.get("arm"), r.get("tree")), []).append(r)

    def step_rows(seek_fit, lam):
        out, how = [], {"paired": 0, "model": 0}
        for x_type, r in loaded:
            if x_type != "step":
                continue
            tree, n = r.get("tree"), r.get("nexts")
            q0, qn = quiet_wall(rows, tree, 0), quiet_wall(rows, tree, n)
            if not (qn - q0 > 0):
                continue
            wall = per_op(r)["wall"]
            busy = busy_of(r["neighbour"])
            twins = (zeros.get((repeat_tag(r), r.get("arm"), tree)) if repeat_tag(r)
                     else None) or zeros_any.get((r.get("arm"), tree), [])
            r0 = twins[0] if len(twins) == 1 else None
            if r0 is not None and abs(busy - busy_of(r0["neighbour"])) <= \
                    PAIR_BUSY * max(busy, 0.05):
                t0 = per_op(r0)["wall"]
                how["paired"] += 1
            else:
                nb = r["neighbour"]
                v = nb["x_rate"] + lam * nb["read_rate"]
                t0 = q0 * (1 + seek_fit.get("v", 0.0) * v + seek_fit.get("busy", 0.0) * busy
                           + seek_fit.get("w", 0.0) * float(r.get("writer_bps", 0)))
                how["model"] += 1
            out.append(((wall - t0) / (qn - q0) - 1, r))
        return out, how

    def fits_at(lam):
        fits, how = {}, {}
        order = sorted({t for t, _ in loaded}, key=lambda t: (t == "step", t))
        for x_type in order:
            if x_type == "step":
                data, how = step_rows(fits["seek"]["coef"] if "seek" in fits else {}, lam)
            else:
                data = plain.get(x_type, [])
            if not data:
                continue
            nbs = [r["neighbour"] for _, r in data]
            cols = {"v": np.array([n["x_rate"] + lam * n["read_rate"] for n in nbs]),
                    "busy": np.array([busy_of(n) for n in nbs])}
            if writer:
                cols["w"] = np.array([float(r.get("writer_bps", 0)) for _, r in data])
            fits[x_type] = refit(cols, np.array([y for y, _ in data]), ["v", "busy"], nuisance)
        return fits, how

    tried = [(lam, *fits_at(lam)) for lam in LAMBDA_GRID]
    if not any(f["coef"]["v"] > 0 for _, fits, _ in tried for f in fits.values()):
        lam, fits, how = next(t for t in tried if t[0] == 0.0)
    else:
        lam, fits, how = min(tried, key=lambda t: sum(f["rss"] for f in t[1].values()))
    kappa_b, kappa_j, basis = {}, {}, {}
    for x_type, f in fits.items():
        kappa_b[x_type] = f["coef"]["v"]
        kappa_j[x_type] = f["coef"]["busy"]
        basis[x_type] = "+".join({"v": "bytes", "busy": "busy"}[n] for n in f["kept"]) \
            or "neither identified"
    for x_type, stand_in in STAND_INS.items():
        if stand_in in kappa_b:
            kappa_b.setdefault(x_type, kappa_b[stand_in])
            kappa_j.setdefault(x_type, kappa_j[stand_in])
            basis.setdefault(x_type, f"stand-in: {stand_in}")
    missing = [x for x in cm.STEP_TYPES if x not in kappa_b]
    if missing:
        raise ValueError("no kappa for " + ", ".join(missing))
    out = {"lambda": lam, "B": kappa_b,
           "J": {x: {k: kappa_j[x] for k in cm.KINDS} for x in cm.STEP_TYPES},
           "basis": "; ".join(f"{x}: {basis[x]}" for x in cm.STEP_TYPES),
           "refitted": True,
           "step_isolation": {"method": "subtract seek_nexts 0 (C3)", **how}}
    if writer:
        out["writer_nuisance"] = {
            "per_byte_per_second": {x: f["coef"]["w"] for x, f in fits.items()},
            "per_16_MB_s": {x: f["coef"]["w"] * 16e6 for x, f in fits.items()},
            "note": "the neighbour's foreground writes alone (nbwriter); not charged to jobs"}
    return out


def foreground_command(args) -> int:
    rows = [json.loads(line) for line in
            (args.runs / "rows.jsonl").read_text().splitlines() if line.strip()]
    base = json.loads(args.base.read_text())
    core = base["core_seconds_per_unit"]
    fg = fit_foreground(rows, core)
    result = {"source": f"calibration_v2.py foreground: {args.runs}",
              "core_seconds": fg["core_seconds"], "notes": fg["notes"]}
    try:
        result["kappa"] = fit_kappa(rows)
    except ValueError as error:
        print(f"[foreground] kappa not fitted: {error}", file=sys.stderr)
    args.out.write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps(result, indent=1))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("jobs")
    p.add_argument("--run", type=Path, action="append", required=True)
    p.add_argument("--neighbour-log", type=Path, action="append")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("rows")
    p.add_argument("--runs", type=Path, required=True)
    p = sub.add_parser("foreground")
    p.add_argument("--runs", type=Path, required=True)
    p.add_argument("--base", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    return {"jobs": jobs_command, "rows": rows_command,
            "foreground": foreground_command}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
