#!/usr/bin/env python3
"""The preflight's online-prices smoke (01_preflight.sh step 5; zero calibration): one turn_vdn
arm run with ONLINE_PRICES=1 must have

  - finished (COMPLETED) with no plugin fallback (plugin_check.json, when present, with no failed check),
  - metadata online_prices=1 and a cost stride > 0,
  - a host log of schema >= 5 with that cost stride, at least one cost record and no host_log.problems,
  - trainer lines of type online_prices, each with every price (prices_us, iblock aside: it is 0 by design,
    no iterator-block counter) finite and > 0,
  - a trainer levels record with online_prices 1.

  check_online_smoke.py ARM_DIR [--output REPORT.json]      exit 0 when every check passes, else 1
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))
import host_log  # noqa: E402


def env(path: Path) -> dict:
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def check(arm: Path) -> tuple[list[str], dict]:
    problems, facts = [], {}
    if not (arm / "COMPLETED").exists():
        problems.append("no COMPLETED marker")
    pc = arm / "plugin_check.json"
    if pc.exists():
        failed = json.loads(pc.read_text()).get("failed_checks") or []
        if failed:
            problems.append(f"plugin check failed: {', '.join(failed)}")
    meta = env(arm / "metadata.env")
    facts["metadata"] = {k: meta.get(k) for k in ("online_prices", "rl_cost_sample_stride")}
    if meta.get("online_prices") != "1":
        problems.append(f"metadata online_prices is {meta.get('online_prices')!r}, not 1")
    if not meta.get("rl_cost_sample_stride", "0").isdigit() or int(meta.get("rl_cost_sample_stride", "0")) <= 0:
        problems.append(f"metadata rl_cost_sample_stride is {meta.get('rl_cost_sample_stride')!r}, not > 0")
    log = arm / "host_log.jsonl"
    head = {}
    if not log.exists():
        problems.append("no host_log.jsonl")
    else:
        recs = host_log.load(log)
        head = recs[0] if recs and recs[0].get("type") == "header" else {}
        cost = sum(1 for r in recs if r.get("type") == "cost")
        facts["host_log"] = {"schema": head.get("schema"), "cost_stride": head.get("cost_stride"), "cost": cost}
        if not isinstance(head.get("schema"), int) or head["schema"] < 5:
            problems.append(f"host log schema {head.get('schema')!r}, not >= 5")
        if not isinstance(head.get("cost_stride"), int) or head["cost_stride"] <= 0:
            problems.append(f"host log cost_stride {head.get('cost_stride')!r}, not > 0")
        if cost == 0:
            problems.append("no cost records in the host log")
        problems += [f"host log: {p}" for p in host_log.check(recs)]
    trainer = arm / "turn_trainer.jsonl"
    lines = []
    if trainer.exists():
        with open(trainer, errors="replace") as fh:
            lines = [json.loads(x) for x in fh if x.strip()]
    online = [r for r in lines if r.get("type") == "online_prices"]
    levels = [r for r in lines if r.get("type") == "levels"]
    facts["trainer"] = {"online_prices_lines": len(online), "levels": len(levels)}
    if not online:
        problems.append("no online_prices lines in turn_trainer.jsonl")
    schema = head.get("schema") if isinstance(head.get("schema"), int) else 0
    for r in online:
        bad = {k: v for k, v in (r.get("prices_us") or {}).items()
               if k != "iblock" and not (isinstance(v, (int, float)) and math.isfinite(v) and v > 0)}
        if bad or not r.get("prices_us"):
            problems.append(f"online_prices line at turn {r.get('t')}: prices not finite and > 0: {bad or 'none'}")
            break
        if schema >= 6 or "c_blk_l0_us" in r or "c_sk_l0_us" in r:
            bad_l0 = {k: r.get(k) for k in ("c_blk_l0_us", "c_sk_l0_us")
                      if not (isinstance(r.get(k), (int, float)) and not isinstance(r.get(k), bool)
                              and math.isfinite(r.get(k)) and r.get(k) > 0)}
            if bad_l0:
                problems.append(f"online_prices line at turn {r.get('t')}: L0 prices not finite and > 0: {bad_l0}")
                break
    if online:
        facts["trainer"]["last_prices_us"] = online[-1].get("prices_us")
        if "c_blk_l0_us" in online[-1] or "c_sk_l0_us" in online[-1]:
            facts["trainer"]["last_l0_prices_us"] = {
                "block": online[-1].get("c_blk_l0_us"),
                "seek": online[-1].get("c_sk_l0_us"),
            }
    if not levels or levels[-1].get("online_prices") != 1:
        problems.append("the trainer's levels record does not say online_prices 1")
    return problems, facts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("arm", type=Path)
    ap.add_argument("--output", type=Path)
    a = ap.parse_args()
    problems, facts = check(a.arm)
    if a.output:
        a.output.write_text(json.dumps({"passed": not problems, "problems": problems, **facts}, indent=1))
    for p in problems:
        print(f"[step 5] FAIL: online smoke: {p}", file=sys.stderr)
    if not problems:
        t = facts.get("trainer", {})
        print(f"[step 5] online smoke: {facts['host_log']['cost']} cost records, "
              f"{t.get('online_prices_lines')} online_prices lines, last prices (us) {t.get('last_prices_us')}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
