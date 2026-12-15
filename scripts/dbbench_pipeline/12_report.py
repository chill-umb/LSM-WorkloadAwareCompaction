#!/usr/bin/env python3
"""Research loop, last step: a batch's standard report, the same every time.

  12_report.py SPEC.json [--runs DIR] [--out DIR]

Reads the spec (lib/batch_spec.py) and the run summaries 11_machines.sh collect gathered (lib/run_summary.py's
run_summary.json, under DIR/<machine>/<the results tree>; default ~/node_ops/reports/<name>/runs) and writes
report.md and report.json to --out (default ~/node_ops/reports/<name>). Sections, in this order:
  1 header      batch, commits, binary, machines, arms, operations, beta*, and what every column means
  2 summary     per workload, priority and compared arm: cheaper than its comparator in how many cells, the
                median and range of the difference; cheaper than the native in how many
  3 problems    every run not scored (with why), missing, or charged other prices than it is priced with
  4 tables      per compared arm, workload and priority, one row per T and start setting: start K and L1, end K
                (control / arm), control vs native and arm vs control, each as % differences of RA/WA/SA, cost,
                and Get/Put/Scan latency and throughput (with no control in the spec, the arm vs the native)
  5 appendix    per cell: the arm - control cost split (read, write, space, clean-up; % of the control's cost),
                the time view vs the control (foreground, background, wall), K and level size paths, trainer lag
Cost is the cost the learners minimise: run + priced clean-up (lib/run_summary.true_cost), every run of a cell
priced with one price set. A comparison of two runs is made only on the same machine, setting, workload and seed."""
from __future__ import annotations

import argparse
import json
import math
import statistics as st
import sys
from datetime import datetime, timezone
from pathlib import Path

LIB = Path(__file__).resolve().parent / "lib"
sys.path.insert(0, str(LIB))
import batch_spec  # noqa: E402
import research_objective  # noqa: E402
import run_summary as RS  # noqa: E402

AMP = (("RA", "point_read_amplification"), ("WA", "write_amplification"), ("SA", "space_amplification"))
LAT = (("Get", "get_latency_avg_us"), ("Put", "write_latency_avg_us"), ("Scan", "scan_latency_avg_us"),
       ("Tput", "throughput_ops_per_second"))
DEFINITIONS = [
    "All differences are %: lower is better for amplification, cost and latency; higher is better for "
    "throughput (Tput).",
    "RA = files checked per Get (point-read amplification); WA = write amplification over the measured phase; "
    "SA = space amplification.",
    "Cost = the cost the learners minimise: the run's priced work plus the priced clean-up still owed when it "
    "ended, every run of a cell priced with one price set (that machine's calibration, that priority's weights).",
    "Latency = mean per operation over the measured phase. – = not measured (a workload without scans) or not run.",
    "End K = the L0 trigger most used in the last quarter of the run; sizes = each learning level's multiplier.",
    "Time view (appendix): foreground = core-µs per operation on the client thread, background = flushes, merges "
    "and the clean-up, wall = measured µs per operation; weights removed.",
    "J_phys (last column, a diagnostic with no machine calibration): the priority's weights on measured wall "
    "seconds and background (flush and merge, drain included) seconds at the contract's core price, and on held "
    "byte-seconds at its storage price, per operation (lib/run_summary.physical).",
]


def load_runs(runs: Path) -> dict:
    out = {}
    for f in sorted(runs.glob("*/**/run_summary.json")):
        s = json.loads(f.read_text())
        machine = f.relative_to(runs).parts[0]
        c = s.get("cell") or RS.CELL.search(Path(s["run"]).as_posix()).groupdict()
        key = (machine, c["tag"], c["mode"], c.get("workload") or c.get("w"), int(c["T"]), int(c["L1"]), int(c["K"]))
        out[key] = s
    return out


def pct(a, b):
    if a is None or b is None:
        return None
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(a) or math.isnan(b) or b == 0 else 100 * (a / b - 1)


def fmt(v, d=1):
    return "–" if v is None else f"{v:+.{d}f}"


def find(runs, machine, tag, mode, w, b):
    """A run's summary; a native's under any priority label (it runs once per workload)."""
    if mode is None:
        hits = [s for k, s in runs.items() if k[:2] == (machine, tag) and k[3:] == (w, b["T"], b["L1"], b["K"])]
        return hits[0] if hits else None
    return runs.get((machine, tag, mode, w, b["T"], b["L1"], b["K"]))


def scored(s, mode):
    return s is not None and s.get("status") == "ok" and mode in s.get("priced", {})


def jphys(s, mode):
    """A run's J_phys per operation at this priority (run_summary.physical), else None."""
    return ((s.get("physical") or {}).get("J_phys_per_op") or {}).get(mode) if s else None


def cells(spec, runs, pcs):
    native = batch_spec.arms(spec, "native")[0]
    control = (batch_spec.arms(spec, "control") or [None])[0]
    treatments = batch_spec.arms(spec, "treatment")
    out, problems = [], []
    for m in spec["machines"]:
        for b in m["blocks"]:
            if not any(k[0] == m["name"] and k[4:] == (b["T"], b["L1"], b["K"]) for k in runs):
                problems.append((f"{m['name']} {batch_spec.setting(b)}", "", "", "block not run"))
                continue
            for w in spec["workloads"]:
                nat = find(runs, m["name"], native["tag"], None, w, b)
                for mode in spec["priorities"]:
                    where = (f"{m['name']} {batch_spec.setting(b)}", f"{w} {mode}")
                    arms = {"native": nat}
                    if control:
                        arms["control"] = find(runs, m["name"], control["tag"], mode, w, b)
                    for t in treatments:
                        arms[t["tag"]] = find(runs, m["name"], t["tag"], mode, w, b)
                    for role, s in arms.items():
                        if s is None:
                            problems.append((*where, role, "no run summary"))
                        elif s.get("status") != "ok":
                            problems.append((*where, role, s["status"]))
                        for p in (s or {}).get("problems", []):
                            problems.append((*where, role, p))
                    if not scored(nat, mode):
                        continue
                    np_ = nat["priced"][mode]
                    nw = np_["windows"]
                    ok = {r: s for r, s in arms.items() if r != "native" and scored(s, mode)}
                    other = (ok.get("control") or next(iter(ok.values()), nat))["priced"][mode]
                    cost = {"native": RS.true_cost(np_, other, nw)}
                    for r, s in ok.items():
                        cost[r] = RS.true_cost(s["priced"][mode], np_, nw)
                    cell = dict(machine=m["name"], w=w, mode=mode, T=b["T"], L1=b["L1"], K=b["K"],
                                cost=cost, runs={r: s["run"] for r, s in arms.items() if s}, arms={})
                    base_role = "control" if "control" in ok else "native"
                    for r, s in ok.items():
                        ref = "native" if r == "control" else base_role
                        refs = nat if ref == "native" else ok["control"]
                        a = dict(vs=ref, cost=pct(cost[r], cost[ref]), cost_vs_native=pct(cost[r], cost["native"]),
                                 amp=[pct(s["metrics"][k], refs["metrics"][k]) for _, k in AMP],
                                 lat=[pct(s["metrics"][k], refs["metrics"][k]) for _, k in LAT],
                                 jphys=pct(jphys(s, mode), jphys(refs, mode)),
                                 jphys_vs_native=pct(jphys(s, mode), jphys(nat, mode)),
                                 decisions=s.get("decisions"))
                        if ref == "control":
                            sp, cp = RS.cost_split(s["priced"][mode], np_, nw), RS.cost_split(
                                ok["control"]["priced"][mode], np_, nw)
                            a["split"] = {k: 100 * (sp[k] - cp[k]) / cost["control"] for k in sp}
                            tv, tc = (RS.time_view(x["priced"][mode], pcs) for x in (s, ok["control"]))
                            a["time"] = {k: pct(tv[k], tc[k]) for k in tv}
                        cell["arms"][r] = a
                    out.append(cell)
    return out, grouped(problems)


def grouped(problems):
    """One line per block and problem: which arms, in which workload and priority, how many runs."""
    by = {}
    for where, cell, role, text in problems:
        g = by.setdefault((where, text), [set(), set(), 0])
        g[0].add(role)
        g[1].add(cell)
        g[2] += 1
    out = []
    for (where, text), (roles, cell, n) in by.items():
        roles, cell = sorted(r for r in roles if r), sorted(c for c in cell if c)
        out.append(f"{where}: {text}" + (f" ({n} runs: {', '.join(roles)}; {', '.join(cell)})" if roles else ""))
    return out


def summary_lines(spec, cs):
    lines, rows = [], []
    compared = [t["tag"] for t in batch_spec.arms(spec, "treatment")] or (
        ["control"] if batch_spec.arms(spec, "control") else [])
    for w in spec["workloads"]:
        for mode in spec["priorities"]:
            sel = [c for c in cs if (c["w"], c["mode"]) == (w, mode)]
            for r in compared:
                d = [c["arms"][r]["cost"] for c in sel if r in c["arms"] and c["arms"][r]["cost"] is not None]
                n = [c["arms"][r]["cost_vs_native"] for c in sel if r in c["arms"]]
                if not d:
                    continue
                vs = sel[0]["arms"][r]["vs"] if r in sel[0]["arms"] else "native"
                row = dict(w=w, mode=mode, arm=r, vs=vs, n=len(d), cheaper=sum(x < 0 for x in d),
                           median=st.median(d), lo=min(d), hi=max(d), n_native=len(n),
                           cheaper_than_native=sum(x is not None and x < 0 for x in n))
                if r != "control" and batch_spec.arms(spec, "control"):
                    cn = [c["arms"]["control"]["cost"] for c in sel if "control" in c["arms"]]
                    row["control_cheaper_than_native"] = sum(x is not None and x < 0 for x in cn)
                rows.append(row)
                extra = (f" (control: {row['control_cheaper_than_native']})"
                         if "control_cheaper_than_native" in row else "")
                lines.append(f"| {w} | {mode} | {r} | vs {vs}: cheaper in {row['cheaper']} of {row['n']}, median "
                             f"{fmt(row['median'])}%, range {fmt(row['lo'])} .. {fmt(row['hi'])}% | "
                             f"cheaper than native in {row['cheaper_than_native']} of {row['n_native']}{extra} |")
    return lines, rows


def table(spec, cs, arm, w, mode):
    sel = sorted((c for c in cs if (c["w"], c["mode"]) == (w, mode) and arm in c["arms"]),
                 key=lambda c: (c["T"], c["K"], c["L1"], c["machine"]))
    if not sel:
        return []
    dup = {(c["T"], c["K"], c["L1"]) for c in sel if sum((x["T"], x["K"], x["L1"]) == (c["T"], c["K"], c["L1"])
                                                         for x in sel) > 1}
    has_ctl = arm != "control" and "control" in sel[0]["arms"]
    ref = "control" if has_ctl else "native"
    head = f"| T | start K | start L1 MiB | end K {'control / ' if has_ctl else ''}{arm} | "
    if has_ctl:
        head += "control vs native RA/WA/SA % | cost % | Get/Put/Scan/Tput % | "
    head += f"{arm} vs {ref} RA/WA/SA % | cost % | Get/Put/Scan/Tput % | "
    head += f"J_phys % {'control / ' if has_ctl else ''}{arm} |"
    out = [f"### {w}, {mode} priority: {arm}", "", head, "|" + "---|" * (head.count("|") - 1)]
    for c in sel:
        a = c["arms"][arm]
        t = f"{c['T']} ({c['machine']})" if (c["T"], c["K"], c["L1"]) in dup else str(c["T"])
        k_end = lambda x: "–" if not x or not x.get("decisions") else str(x["decisions"]["k_end"])  # noqa: E731
        ends = f"{k_end(c['arms'].get('control'))} / {k_end(a)}" if has_ctl else k_end(a)
        row = f"| {t} | {c['K']} | {c['L1']} | {ends} | "
        if has_ctl:
            cc = c["arms"]["control"]
            row += f"{'/'.join(map(fmt, cc['amp']))} | {fmt(cc['cost'])} | {'/'.join(map(fmt, cc['lat']))} | "
        row += f"{'/'.join(map(fmt, a['amp']))} | **{fmt(a['cost'])}** | {'/'.join(map(fmt, a['lat']))} | "
        row += (f"{fmt(c['arms']['control'].get('jphys'))} / " if has_ctl else "") + f"{fmt(a.get('jphys'))} |"
        out.append(row)
    return out + [""]


def appendix(spec, cs, arm):
    out = []
    for c in sorted(cs, key=lambda c: (c["w"], c["mode"], c["T"], c["K"], c["L1"], c["machine"])):
        a = c["arms"].get(arm)
        if not a:
            continue
        d = a.get("decisions") or {}
        sizes = "; ".join(f"L{j} " + " ".join(f"{x:.2g}" for x in v["m_path"] if x is not None)
                          for j, v in sorted(d.get("levels", {}).items(), key=lambda kv: int(kv[0])))
        line = f"- {c['w']} {c['mode']} T{c['T']} {c['L1']}:{c['K']} ({c['machine']})"
        if "split" in a:
            line += (" | vs control: read/write/space/clean-up " +
                     "/".join(fmt(a["split"][k]) for k in ("read", "write", "space", "clean-up")) +
                     " % | time fg/bg/wall " + "/".join(fmt(a["time"][k]) for k in ("foreground", "background",
                                                                                      "wall")) + " %")
        if d:
            line += (f" | K path {''.join(str(k) for k in d.get('k_path', []))}"
                     + (f" | sizes {sizes}" if sizes else "") + f" | trainer lag {d.get('trainer_lag_s')} s")
        out.append(line)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec", type=Path)
    ap.add_argument("--runs", type=Path)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    spec = batch_spec.load(a.spec)
    out_dir = a.out or batch_spec.report_dir(spec)
    runs = load_runs(a.runs or out_dir / "runs")
    if not runs:
        print(f"[12] no run summaries under {a.runs or out_dir / 'runs'}; run 11_machines.sh collect", file=sys.stderr)
        return 1
    contract, _ = research_objective.load_contract()
    cs, problems = cells(spec, runs, contract["prices"]["price_per_core_second"])
    ident = {}
    for s in runs.values():
        for k, v in (s.get("identity") or {}).items():
            if k in ("dbbench_sha256", "plugin_sha256", "root_commit", "fork_commit") and v:
                ident.setdefault(k, set()).add(v[:12])
    lines, rows = summary_lines(spec, cs)
    md = [f"# Batch {spec['name']}: standard report", "",
          f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC from {len(runs)} run summaries. "
          f"{spec['ops_m']}M operations per run, beta* {spec['beta_star']}, priorities {', '.join(spec['priorities'])}, "
          f"workloads {', '.join(spec['workloads'])}.", "",
          "Code: " + "; ".join(f"{k} {', '.join(sorted(v))}" for k, v in sorted(ident.items())), "",
          "Machines: " + "; ".join(f"{m['name']} ({', '.join(batch_spec.setting(b) for b in m['blocks'])})"
                                   for m in spec["machines"]), "",
          "Arms: " + "; ".join(f"**{x['tag']}** ({x['role']}) {x.get('about', x['arm'])}" for x in spec["arms"]), ""]
    md += [f"- {d}" for d in DEFINITIONS] + ["", "## Summary", "",
                                             "| workload | priority | arm | cost vs comparator | vs native |",
                                             "|---|---|---|---|---|"] + lines + [""]
    md += ["## Problems", ""] + ([f"- {p}" for p in problems] or ["None."]) + [""]
    compared = [t["tag"] for t in batch_spec.arms(spec, "treatment")] or (
        ["control"] if batch_spec.arms(spec, "control") else [])
    md += ["## Tables", ""]
    for arm in compared:
        for w in spec["workloads"]:
            for mode in spec["priorities"]:
                md += table(spec, cs, arm, w, mode)
    md += ["## Appendix", ""]
    for arm in compared:
        md += [f"### {arm}", ""] + appendix(spec, cs, arm) + [""]
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.md").write_text("\n".join(md) + "\n")
    (out_dir / "report.json").write_text(json.dumps(
        {"batch": spec["name"], "identity": {k: sorted(v) for k, v in ident.items()}, "summary": rows,
         "problems": problems, "cells": cs}, indent=1, default=str))
    print(f"[12] {len(cs)} cells, {len(problems)} problems -> {out_dir / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
