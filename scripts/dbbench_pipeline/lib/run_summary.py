#!/usr/bin/env python3
"""One run's standard summary, run_summary.json beside the run: the numbers 12_report.py compares, so every batch
is read out the same way.

  run_summary.py --prices PRICES --q-bar-file QBAR [--beta-star B] [--modes read,write] RUN_DIR...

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


def summarize(run: Path, prices: dict, qbar: dict, beta_star: float, modes: list[str]) -> dict:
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
    out["priced"] = {}
    for mode in (modes if own is None else [cell["mode"]]):
        cfg = price_config(prices, contract, mode, beta_star, qbar[cell["workload"]])
        res = price(run, cfg, cell["ops_m"])
        if own is not None:
            res["own_prices_match"] = sig(own) == res["sig"]
            if not res["own_prices_match"]:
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
    ap.add_argument("--prices", type=Path, required=True, help="the machine's prices file (schema 6)")
    ap.add_argument("--q-bar-file", type=Path, required=True, help='the machine\'s q-bar per workload {"W1": ops/s}')
    ap.add_argument("--beta-star", type=float, default=10.0)
    ap.add_argument("--modes", default="read,write", help="the priorities a native is priced at, comma-separated")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("runs", nargs="+", type=Path)
    a = ap.parse_args()
    prices, qbar = json.loads(a.prices.read_text()), json.loads(a.q_bar_file.read_text())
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
