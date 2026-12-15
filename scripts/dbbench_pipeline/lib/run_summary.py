#!/usr/bin/env python3
"""One run's standard summary, run_summary.json beside the run: the numbers 12_report.py compares, so every batch
is read out the same way.

  run_summary.py [--prices PRICES --q-bar-file QBAR] [--beta-star B] [--modes read,write] RUN_DIR...

Without --prices and --q-bar-file a run gets no "priced" block, only the rest (metrics, physical, decisions).

For each run directory (<tag>-<priority>-<W>/T<T>-l1<MiB>-k<K>/<ops>M/T<T>/<arm>, the layout run_block.sh writes):
  status      ok, or why the run is not scored: "fallback: <reason>" (the plugin refused its config or weights),
              "plugin check failed: <checks>", "unsettled", "trainer failed", or "missing" (no COMPLETED)
  cell        tag, priority, workload, T, L1 (MiB), K, arm, ops (M), from the path, checked against metadata.env
  metrics     summarize_runs.collect_arm's RA (files checked per Get), WA, SA, scan amplification, Get / Put / Scan
              mean latency, throughput, measured operations, settle
  priced      per priority (a native's every --modes, a controller run its own): the cost the learners minimise,
              priced on the run's host log in 64,000-operation windows with ONE price set per (machine, T,
              priority) composed from the machine's prices file, its q-bar for the workload and the contract's
              weights at --beta-star, as plugin_config.compose gives a turn_vdn arm. Kept: the windows' count,
              operations and seconds, the summed J and its 16 parts (PARTS; they add up to J), each start level's
              merge price and input bytes over the run, and the bytes still owed per start level when the run
              ended (the drain's merges). own_prices_match says whether a controller run was charged the same
              prices (its plugin_config.json) as it is priced with here.
  physical    no calibration needed (a diagnostic, not the learners' cost): the measured phase's wall seconds, the
              background seconds (every flush and merge, clipped to measure_start..drain_end, so the drain's merges
              count), the in-store foreground seconds (Gets and Puts at RocksDB's own timers, scans at db_bench's,
              the write stall taken off), the held byte-
              seconds (H over measure_start..drain_start), and per priority J_phys per operation = beta_R p wall/N +
              beta_W p bg/N + beta_S c_s held/N with the contract's core price p and storage price c_s
              (J_phys_instore the same with the in-store seconds in place of wall)
  pricing     "online" when the run priced itself online (metadata online_prices=1): then its own prices are not
              the calibration's and own_prices_match is None, not a problem; else "calibrated"
  decisions   a turn_vdn run's K per turn (path = most common per 100 turns, end = most common in the last
              quarter), each learning level's multiplier path and end, and the trainer's lag (s from the host
              log's last write to the trainer's summary)
The pricing is the readouts' since lb13 (~/node_ops/diag/2026-11-24-lb13/price_lb2_copy.py), unchanged; the
cross-run sums (clean-up at the pooled price, true cost, time view) are in this module too, for 12_report.py."""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import math
import re
import sys
from collections import Counter
from multiprocessing import Pool
from pathlib import Path

LIB = Path(__file__).resolve().parent
ROOT = LIB.parents[2]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))
if str(ROOT / "rl_agent") not in sys.path:  # appended: its tests package must not shadow the pipeline's
    sys.path.append(str(ROOT / "rl_agent"))
import plugin_config  # noqa: E402
import research_objective  # noqa: E402

TURN = 64000
SCHEMA = 1
PRICE_KEYS = ("c_", "kappa_", "lambda", "n_win", "p_dev", "q_bar", "beta_")
PARTS = ("rows", "fixed_reads", "puts", "flushes", "blocks", "probes", "seeks", "hidden_steps", "read_slowdown",
         "merges_l0", "merges_l1", "merges_l2", "merges_l3plus", "moves", "write_slowdown", "space")
READ_PARTS = (0, 1, 4, 5, 6, 7, 8)
WRITE_PARTS = (2, 3, 9, 10, 11, 12, 13, 14)
FOREGROUND_WRITE, BACKGROUND = (2, 14), (3, 9, 10, 11, 12, 13)
METRICS = ("point_read_amplification", "write_amplification", "space_amplification", "scan_amplification",
           "get_latency_avg_us", "write_latency_avg_us", "scan_latency_avg_us", "throughput_ops_per_second",
           "measured_operations", "settle_ok")
CELL = re.compile(r"(?P<tag>[a-z][a-z0-9]*)-(?P<mode>[a-z]+)-(?P<w>W\d+)/T(?P<T>\d+)-l1(?P<L1>\d+)-k(?P<K>\d+)/"
                  r"(?P<ops>\d+)M/T\d+/(?P<arm>[a-z_]+(?::[A-Za-z0-9_]+)?)$")


def rows(path: Path) -> list[dict]:
    with open(path, errors="replace") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def sig(cfg: dict) -> str:
    """The price keys' hash; the action bounds kappa_a and kappa_d share the kappa_ prefix and are left out."""
    keys = sorted(k for k in cfg if k.startswith(PRICE_KEYS) and k not in plugin_config.BOUND_KEYS)
    return hashlib.sha256(json.dumps({k: cfg[k] for k in keys}, sort_keys=True).encode()).hexdigest()[:12]


def price_config(prices: dict, contract: dict, mode: str, beta_star: float, q_bar: float) -> dict:
    """The price keys plugin_config.compose gives a turn_vdn arm (cost model 2) for this priority."""
    checked = research_objective.checked_prices(prices, contract, provisional_ok=True)
    cfg = {"cost_model": 2, **{k: checked[k] for k in (*plugin_config.PLUGIN_PRICES, "c_s")}}
    cfg.update(plugin_config.cost_model_2_keys(prices))
    w = research_objective.mode_weights(contract, mode, beta_star)
    cfg.update(beta_w=w[0], beta_r=w[1], beta_s=w[2], q_bar=float(q_bar))
    return cfg


def status(run: Path) -> str:
    if (run / "COMPLETED").exists():
        return "ok"
    if (run / "FAILED_PLUGIN_CHECK").exists():
        pc = json.loads((run / "plugin_check.json").read_text()) if (run / "plugin_check.json").exists() else {}
        fb = pc.get("checks", {}).get("fallback", {})
        if fb and not fb.get("passed", True):
            return "fallback: " + "; ".join(fb.get("problems", []))
        return "plugin check failed: " + ", ".join(pc.get("failed_checks", []) or ["unknown"])
    if (run / "UNSETTLED").exists():
        return "unsettled"
    if (run / "FAILED_TRAINER").exists():
        return "trainer failed"
    return "missing"


def drain_bytes(recs: list[dict], ops_m: int) -> dict:
    """Input bytes per start level of the merges that ran after the last operation (the drain), each
    start>output key skipped when all its jobs were trivial moves (readout_ga1_v2.drain_cost's rule)."""
    n = ops_m * 1_000_000 // TURN
    jobs = {}
    for x in recs:
        if x.get("type") != "job_end" or min(n, x["op"] // TURN) != n:
            continue
        j = jobs.setdefault(f'{x["start_level"]}>{x["output_level"]}', [0, 0, 0, 0, 0, 0])
        tr = x.get("trivial") in (True, 1, "true", "1")
        j[0] += 1; j[1] += x.get("s", 0); j[2] += x.get("o", 0); j[3] += x.get("x", 0)
        j[4] += 1 if tr else 0; j[5] += x.get("s", 0) if tr else 0
    out = {}
    for k, v in jobs.items():
        if v[4] == v[0]:
            continue
        lv = k.split(">")[0]
        out[lv] = out.get(lv, 0) + v[1] + v[2] - v[5]
    return out


def price(run: Path, cfg: dict, ops_m: int) -> dict:
    """price_lb2_copy._job's windows and parts, summed over the run."""
    from learner import learned2 as L2
    from learner import turn_trainer as TT
    from learner.prices import from_plugin_config
    cm = L2.cm
    pr = L2.HostLogPricer(from_plugin_config(cfg))
    recs = rows(run / "host_log.jsonl")
    for r in recs:
        pr.add(r)
    P = pr.p
    v2 = P.v2
    br, bw, bs = P.beta_r, P.beta_w, P.beta_s
    parts, merge = [0.0] * 16, {}
    n = ops = 0
    J = secs = 0.0
    op0 = 0
    while op0 < ops_m * 1_000_000:
        b = pr.bounds(op0, op0 + TURN)
        if b is None:
            break
        lo, hi = b
        p = pr.price(lo, hi)
        for lv, (pm, by) in TT.merge_prices(pr, lo, hi).items():
            t = merge.setdefault(str(lv), [0.0, 0.0])
            t[0] += pm
            t[1] += by
        raw = lambda rec: dict(zip(pr.names, rec["fg"])) if "fg" in rec else rec["tickers"]  # noqa: E731
        ra, rb = raw(pr.recs[lo]), raw(pr.recs[hi])
        dd = lambda k: rb[k] - ra[k]  # noqa: E731
        cnt = cm.difference(cm._counts(pr.recs[lo], pr.names), cm._counts(pr.recs[hi], pr.names))
        returned = v2.base["step"] * dd("rocksdb.number.db.next.found")
        hidden = v2.base["step"] * dd("rocksdb.number.iter.skip")
        fixed_r = v2.base["memtable"] * cnt["memtable"] + v2.base["get0"] * cnt["get0"] + v2.base["scan0"] * cnt["scan0"]
        block = v2.base["block"] * cnt["block"]
        probe = v2.base["probe"] * cnt["probe"]
        seek = v2.base["seek"] * cnt["seek"] + v2.base["reopen"] * cnt["reopen"]
        put = v2.base["put"] * cnt["put"]
        i0 = bisect.bisect_right(pr.job_idx, lo)
        i1 = bisect.bisect_left(pr.job_idx, hi)
        jbm = {"flush": 0.0, "move": 0.0, 0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}
        for j in pr.jobs[i0:i1]:
            k = "flush" if j.kind == "flush" else ("move" if j.kind == "move" else min(3, int(j.level)))
            jbm[k] += cm.job_price(v2, j)
        quiet_r = returned + hidden + fixed_r + block + probe + seek
        x = [br * returned, br * fixed_r, bw * put, bw * jbm["flush"], br * block, br * probe, br * seek,
             br * hidden, br * (p["C_R"] - quiet_r), bw * jbm[0], bw * jbm[1], bw * jbm[2], bw * jbm[3],
             bw * jbm["move"], bw * (p["C_W"] - put - sum(jbm.values())), bs * p["C_S"]]
        parts = [a + v for a, v in zip(parts, x)]
        J += p["J"]
        n += 1
        ops += p["ops"]
        secs += p["secs"]
        op0 += TURN
    return dict(sig=sig(cfg), beta=[bw, br, bs], windows=n, ops=ops, secs=secs, J=J, parts=parts, merge=merge,
                drain_bytes=drain_bytes(recs, ops_m))


def physical(recs: list[dict], row: dict, contract: dict, modes: list[str], beta_star: float) -> dict | None:
    """The run's cost from measured time and bytes alone (no machine calibration): see the module's docstring.
    None when the host log lacks a measure_start, drain_start or drain_end stamp."""
    at = {}
    for r in recs:
        if r.get("type") == "stamp" and r.get("name") in ("measure_start", "drain_start", "drain_end"):
            at.setdefault(r["name"], r)
    if len(at) != 3:
        return None
    t0, t1, t2 = (at[k]["t_us"] for k in ("measure_start", "drain_start", "drain_end"))
    n = at["drain_start"]["op"] - at["measure_start"]["op"]
    if n <= 0 or t1 <= t0:
        return None
    begin, bg, bg_drain, jobs = {}, 0.0, 0.0, 0
    for r in recs:
        kind = r.get("type")
        if kind in ("flush_begin", "job_begin"):
            begin[(kind[:-6], r.get("job"))] = r["t_us"]
        elif kind in ("flush_end", "job_end"):
            if kind == "job_end" and r.get("ok") not in (True, 1, "true", "1"):
                continue
            b = begin.pop((kind[:-4], r.get("job")), None)
            if b is None:
                continue
            lo, hi = max(b, t0), min(r["t_us"], t2)
            if hi > lo:
                bg += (hi - lo) / 1e6
                bg_drain += max(0, hi - max(lo, t1)) / 1e6
                jobs += 1
    samples = sorted((r["t_us"], r["h"]) for r in recs if "h" in r and "t_us" in r
                     and r.get("type") in ("h", "stamp") and isinstance(r["h"], (int, float)))
    held, h_now, t_prev = 0.0, None, t0   # H is a step function: each sample holds until the next
    for t, h in samples:
        if t <= t0:
            h_now = h
            continue
        if t >= t1:
            break
        if h_now is not None:
            held += h_now * (t - t_prev) / 1e6
        h_now, t_prev = h, t
    if h_now is not None:
        held += h_now * (t1 - t_prev) / 1e6
    def num(key):
        x = row.get(key)
        return float(x) if isinstance(x, (int, float)) and math.isfinite(x) else None
    # RocksDB's own Get and Write timers (a Write's includes its stall, taken off), a scan at db_bench's latency
    # (RocksDB times only its Seek, not its Nexts); None when a timer an operation needs is missing.
    terms = [(num("get_operations"), num("get_latency_internal_avg_us")),
             (num("put_operations"), num("write_latency_internal_avg_us")),
             (num("scan_operations"), num("scan_latency_avg_us"))]
    stall = num("stall_seconds") or 0.0
    instore = None
    if all(n_ is not None and (n_ == 0 or us is not None) for n_, us in terms):
        instore = max(0.0, sum(n_ * us for n_, us in terms if n_) / 1e6 - stall)
    p, cs = contract["prices"]["price_per_core_second"], contract["prices"]["storage_price_per_byte_second"]
    wall = (t1 - t0) / 1e6
    out = dict(ops=n, wall_s=wall, bg_s=bg, bg_drain_s=bg_drain, jobs=jobs, fg_in_store_s=instore, stall_s=stall,
               held_byte_s=held, p_dev=p, c_s=cs, J_phys_per_op={}, J_phys_instore_per_op={}, parts={})
    for mode in modes:
        bw, br, bs = research_objective.mode_weights(contract, mode, beta_star)
        parts = dict(foreground=br * p * wall / n, background=bw * p * bg / n, space=bs * cs * held / n)
        out["parts"][mode] = parts
        out["J_phys_per_op"][mode] = sum(parts.values())
        out["J_phys_instore_per_op"][mode] = (None if instore is None
                                              else br * p * instore / n + parts["background"] + parts["space"])
    return out


def decisions(run: Path) -> dict:
    cfg = json.loads((run / "plugin_config.json").read_text())
    acting = int(cfg.get("turn_acting") or 1)
    turns = [r for r in rows(run / "decisions.jsonl") if r.get("type") == "turn" and not r.get("final")]
    common = lambda xs: Counter(xs).most_common(1)[0][0] if xs else None  # noqa: E731
    path = lambda xs: [common(xs[i:i + 100]) for i in range(0, len(xs), 100)]  # noqa: E731
    ks = [r["rung_k"] for r in turns if r.get("rung_k") is not None]
    out = dict(turns=len(turns), k_path=path(ks), k_end=common(ks[3 * len(ks) // 4:]), levels={})
    for j in range(1, acting):
        ms = [r["rung_m"][j] for r in turns if r.get("rung_m")]
        out["levels"][str(j)] = dict(m_path=path(ms), m_end=common(ms[3 * len(ms) // 4:]))
    host, summ = run / "host_log.jsonl", run / "turn_trainer_summary.json"
    out["trainer_lag_s"] = (round(summ.stat().st_mtime - host.stat().st_mtime)
                            if host.exists() and summ.exists() else None)
    return out


def summarize(run: Path, prices: dict | None, qbar: dict | None, beta_star: float, modes: list[str]) -> dict:
    m = CELL.search(run.as_posix())
    if not m:
        raise ValueError(f"{run}: not <tag>-<priority>-<W>/T<T>-l1<MiB>-k<K>/<ops>M/T<T>/<arm>")
    cell = dict(tag=m["tag"], mode=m["mode"], workload=m["w"], T=int(m["T"]), L1=int(m["L1"]), K=int(m["K"]),
                arm=m["arm"], ops_m=int(m["ops"]))
    out = {"schema": SCHEMA, "run": str(run), "cell": cell, "status": status(run)}
    if out["status"] != "ok":
        return out
    import summarize_runs
    meta = summarize_runs.read_env(run / "metadata.env")
    problems = []
    if meta.get("arm") != cell["arm"] or meta.get("size_ratio") != str(cell["T"]):
        problems.append(f"metadata says arm {meta.get('arm')} T {meta.get('size_ratio')}")
    if int(meta.get("max_bytes_for_level_base", 0)) != cell["L1"] * 2 ** 20 or \
            meta.get("level0_file_num_compaction_trigger") != str(cell["K"]):
        problems.append("metadata's L1 base or L0 trigger differs from the path")
    row = summarize_runs.collect_arm(run) or {}
    out["metrics"] = {k: row.get(k) for k in METRICS}
    out["identity"] = {k: meta.get(k) for k in ("dbbench_sha256", "plugin_sha256", "dbbench_seed", "learner_seed",
                                               "session_id", "suite_workload")}
    for key, name in (("root_commit", "git_revision.txt"), ("fork_commit", "rocksdb_revision.txt")):
        f = run / name
        out["identity"][key] = f.read_text().strip() if f.exists() else None
    contract, _ = research_objective.load_contract()
    own = json.loads((run / "plugin_config.json").read_text()) if (run / "plugin_config.json").exists() else None
    online = meta.get("online_prices") == "1"
    out["pricing"] = "online" if online else "calibrated"
    own_modes = modes if own is None else [cell["mode"]]
    out["physical"] = physical(rows(run / "host_log.jsonl"), row, contract, own_modes, beta_star) \
        if (run / "host_log.jsonl").exists() else None
    if prices is not None and qbar is not None:
        out["priced"] = {}
        for mode in own_modes:
            cfg = price_config(prices, contract, mode, beta_star, qbar[cell["workload"]])
            res = price(run, cfg, cell["ops_m"])
            if own is not None:
                res["own_prices_match"] = None if online else sig(own) == res["sig"]
                if res["own_prices_match"] is False:
                    problems.append(f"{mode}: charged prices {sig(own)}, priced with {res['sig']}")
            out["priced"][mode] = res
    if own is not None and own.get("mode") == "turn":
        out["decisions"] = decisions(run)
    out["problems"] = problems
    return out


# ------------------------------------------------------------------ cross-run sums (12_report.py)
def clean_up(run: dict, other: dict) -> float:
    """The drain's merge bytes priced at the run's own price per input byte of that start level, else the pooled
    price of the run and its comparator, else the nearest level above (readout_ga1_v2.drain_cost v2)."""
    def per_byte(level: int) -> float:
        for j in range(level, -1, -1):
            a, b = run["merge"].get(str(j)), other["merge"].get(str(j))
            if a and a[1]:
                return a[0] / a[1]
            pooled = [x for x in (a, b) if x]
            if pooled and sum(x[1] for x in pooled):
                return sum(x[0] for x in pooled) / sum(x[1] for x in pooled)
        return 0.0
    return sum(per_byte(int(lv)) * by for lv, by in run["drain_bytes"].items())


def true_cost(run: dict, other: dict, windows: int) -> float:
    """Run + priced clean-up per window (readout_bo1.true_cost, which divides both runs of a pair by the native
    twin's window count): the cost the learners minimise."""
    return (run["J"] + clean_up(run, other)) / windows * 1e6


def cost_split(run: dict, other: dict, windows: int) -> dict:
    """The true cost in parts: read work, write work (merges, flushes, puts, slowdowns), space, clean-up."""
    f = 1e6 / windows
    p = run["parts"]
    return {"read": sum(p[i] for i in READ_PARTS) * f, "write": sum(p[i] for i in WRITE_PARTS) * f,
            "space": p[15] * f, "clean-up": clean_up(run, other) * f}


def time_view(run: dict, price_per_core_second: float) -> dict:
    """Weights removed (time_view_lb11.per_op): core-µs per operation on the client thread (foreground) and in
    the background (flushes, merges, moves, the drain's merges at the run's own price per byte), and measured
    wall µs per operation."""
    bw, br, _ = run["beta"]
    p, ops = run["parts"], run["ops"]
    fg = sum(p[i] for i in READ_PARTS) / br + sum(p[i] for i in FOREGROUND_WRITE) / bw
    bg = sum(p[i] for i in BACKGROUND) / bw
    level_part = {0: p[9], 1: p[10], 2: p[11], 3: p[12]}
    clean = 0.0
    for lv, by in run["drain_bytes"].items():
        for j in range(min(int(lv), 3), -1, -1):
            t = run["merge"].get(str(j))
            if t and t[1]:
                clean += by * (level_part[j] / bw) / t[1]
                break
    us = lambda c: c / price_per_core_second / ops * 1e6  # noqa: E731
    return {"foreground": us(fg), "background": us(bg) + us(clean), "wall": run["secs"] / ops * 1e6}


def _one(job):
    run, prices, qbar, beta_star, modes = job
    try:
        out = summarize(Path(run), prices, qbar, beta_star, modes)
    except Exception as error:  # a broken run is reported, the others go on
        out = {"schema": SCHEMA, "run": run, "status": f"summary failed: {error!r}"[:500]}
    Path(run, "run_summary.json").write_text(json.dumps(out))
    return run, out["status"]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--prices", type=Path, help="the machine's prices file (schema 6); without it no priced block")
    ap.add_argument("--q-bar-file", type=Path, help='the machine\'s q-bar per workload {"W1": ops/s}')
    ap.add_argument("--beta-star", type=float, default=10.0)
    ap.add_argument("--modes", default="read,write", help="the priorities a native is priced at, comma-separated")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("runs", nargs="+", type=Path)
    a = ap.parse_args()
    if (a.prices is None) != (a.q_bar_file is None):
        ap.error("--prices and --q-bar-file go together")
    prices = json.loads(a.prices.read_text()) if a.prices else None
    qbar = json.loads(a.q_bar_file.read_text()) if a.q_bar_file else None
    modes = [m for m in a.modes.split(",") if m]
    jobs = [(str(r.resolve()), prices, qbar, a.beta_star, modes) for r in a.runs]
    bad = 0
    with Pool(max(1, a.jobs)) as pool:
        for run, st in pool.imap(_one, jobs):
            print(f"[run_summary] {st}: {run}", flush=True)
            bad += st.startswith("summary failed")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
