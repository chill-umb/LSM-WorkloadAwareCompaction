#!/usr/bin/env python3
"""The calibration's closed-loop check of kappa (C6-1, 2026-12-14).

From a warm native run's 1-second statistics dumps (rocksdb_LOG.txt, written
with STATS_DUMP_PERIOD_SECONDS=1) and its host log's job spans, the observed
extra in-store Get time per Get for each L0 merge running is fitted over the
measured phase:

    get_us(interval) = a + o_l0 busy_l0 + o_deep busy_deep + o_flush busy_flush
                       + b_p probes_per_get + b_b blocks_per_get

(busy_* = the mean number of such jobs running over the interval, from the
host log; probes and blocks per Get from the dumps' tickers). The model's
prediction for one L0 merge is sum_x rho_x kappa^J_x,l0 over the Get's step
types, rho in microseconds per Get at the machine's prices and the run's own
counts: probe = probes x c_f, block = blocks x c_blk, memtable = c_mt, get0 =
c_get0 (kappa^B, per byte, is left out: the check is per job, as kappa^J).
The ratio predicted / observed is reported, with a warning outside
[RATIO_LOW, RATIO_HIGH] (spec ~/node_ops/drafts/2026-12-14-calibration-and-
l0-prior-fixes-spec.md, Fix C6 Branch C6-1 item 3; Phase 0:
~/node_ops/diag/2026-12-14-c6-20g-check).

    slowdown_check.py --run DIR --prices prices.machine.json
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

import calibration_v2 as c2

RATIO_LOW, RATIO_HIGH = 0.75, 1.35
SKIP_FRACTION = 0.1          # the measured phase's first tenth is left out
MIN_GETS = 1000              # an interval needs this many Gets
MIN_INTERVALS = 30
STAMP = re.compile(r"^(\d{4}/\d\d/\d\d-\d\d:\d\d:\d\d\.\d+) \S+ \[[^\]]*\] STATISTICS:")
ENTRY = re.compile(r"^\d{4}/\d\d/\d\d-\d\d:\d\d:\d\d\.\d+ ")
TICK = re.compile(r"^\s*(rocksdb\.[\w.\-]+) COUNT : (\d+)\s*$")
HIST = re.compile(r"^\s*(rocksdb\.[\w.\-]+) P50 : .*COUNT : (\d+) SUM : (\d+)")
GET_US = "rocksdb.db.get.micros"
GETS = "rocksdb.number.keys.read"
PROBES = "rocksdb.point.sst.probe"
BLOCKS = "rocksdb.bloom.filter.full.positive"


def wall_us(stamp: str) -> float:
    """A LOG time (the machine's local time) in epoch microseconds."""
    dt = datetime.strptime(stamp, "%Y/%m/%d-%H:%M:%S.%f")
    return time.mktime(dt.timetuple()) * 1e6 + dt.microsecond


def stat_dumps(log_text: str) -> list[dict]:
    """Every STATISTICS dump: its wall time, tickers and histograms (cumulative)."""
    dumps, cur = [], None
    for line in log_text.splitlines():
        m = STAMP.match(line)
        if m:
            cur = {"wall_us": wall_us(m.group(1)), "tick": {}, "hist": {}}
            dumps.append(cur)
            continue
        if cur is None:
            continue
        if ENTRY.match(line):
            cur = None
            continue
        h = HIST.match(line)
        if h:
            cur["hist"][h.group(1)] = (int(h.group(2)), int(h.group(3)))
            continue
        t = TICK.match(line)
        if t:
            cur["tick"][t.group(1)] = int(t.group(2))
    return dumps


def phase(records: list[dict]) -> tuple[float, float]:
    """The measured phase in wall microseconds (measure_start to drain_start)."""
    head = records[0]
    offset = head["wall_us"] - head["t_us"]
    at = {r["name"]: r["t_us"] + offset for r in records if r.get("type") == "stamp"}
    if "measure_start" not in at or "drain_start" not in at:
        raise ValueError("no measure_start / drain_start stamps")
    return at["measure_start"], at["drain_start"]


def intervals(dumps: list[dict], records: list[dict]) -> list[dict]:
    start, end = phase(records)
    start += SKIP_FRACTION * (end - start)
    out = []
    for a, b in zip(dumps, dumps[1:]):
        if a["wall_us"] < start or b["wall_us"] > end:
            continue
        ga, gb = a["hist"].get(GET_US), b["hist"].get(GET_US)
        if not ga or not gb:
            continue
        n, us = gb[0] - ga[0], gb[1] - ga[1]
        gets = b["tick"].get(GETS, 0) - a["tick"].get(GETS, 0)
        if n < MIN_GETS or us < 0 or gets <= 0:
            continue
        load = c2.neighbour_load(records, a["wall_us"], b["wall_us"])
        out.append({"get_us": us / n, "gets": n,
                    "probes": (b["tick"].get(PROBES, 0) - a["tick"].get(PROBES, 0)) / gets,
                    "blocks": (b["tick"].get(BLOCKS, 0) - a["tick"].get(BLOCKS, 0)) / gets,
                    "busy_l0": load["busy_l0"], "busy_deep": load["busy_deep"],
                    "busy_flush": load["busy_flush"]})
    return out


def observed(rows: list[dict]) -> dict:
    x = np.array([[1.0, r["busy_l0"], r["busy_deep"], r["busy_flush"], r["probes"], r["blocks"]]
                  for r in rows])
    y = np.array([r["get_us"] for r in rows])
    coef, se, _ = c2.ols(x, y)
    return {"us_per_l0_job": float(coef[1]), "se": float(se[1]),
            "us_per_deep_job": float(coef[2]), "us_per_flush": float(coef[3])}


def predicted(prices: dict, probes: float, blocks: float) -> float:
    core = prices["core_seconds_per_unit"]
    kj = prices["kappa"]["J"]
    rho = {"probe": probes * core["c_f"], "block": blocks * core["c_blk"],
           "memtable": core["c_mt"], "get0": core["c_get0"]}
    return 1e6 * sum(rho[x] * float(kj[x]["l0"]) for x in rho)


def check(run: Path, prices: dict) -> dict:
    records = [json.loads(l) for l in (run / "host_log.jsonl").read_text().splitlines() if l.strip()]
    rows = intervals(stat_dumps((run / "rocksdb_LOG.txt").read_text(errors="replace")), records)
    if len(rows) < MIN_INTERVALS:
        return {"run": str(run), "intervals": len(rows),
                "note": f"fewer than {MIN_INTERVALS} usable 1 s intervals: not measured"}
    busy = np.array([r["busy_l0"] for r in rows])
    if busy.std() < 0.05:
        return {"run": str(run), "intervals": len(rows),
                "note": "L0 merges' share hardly varies: not measured"}
    obs = observed(rows)
    w = np.array([r["gets"] for r in rows], dtype=float)
    probes = float(np.average([r["probes"] for r in rows], weights=w))
    blocks = float(np.average([r["blocks"] for r in rows], weights=w))
    pred = predicted(prices, probes, blocks)
    out = {"run": str(run), "intervals": len(rows), "probes_per_get": probes,
           "blocks_per_get": blocks, "observed_us_per_l0_job": obs["us_per_l0_job"],
           "observed_se": obs["se"], "predicted_us_per_l0_job": pred,
           "mean_busy_l0": float(busy.mean())}
    if obs["us_per_l0_job"] > 0:
        out["ratio"] = pred / obs["us_per_l0_job"]
        out["warning"] = not (RATIO_LOW <= out["ratio"] <= RATIO_HIGH)
    else:
        out["warning"] = True
        out["note"] = "no positive observed slowdown"
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--run", type=Path, action="append", required=True)
    p.add_argument("--prices", type=Path, required=True)
    a = p.parse_args(argv)
    prices = json.loads(a.prices.read_text())
    for run in a.run:
        print(json.dumps(check(run, prices), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
