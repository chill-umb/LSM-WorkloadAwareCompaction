#!/usr/bin/env python3
"""A batch's spec: the one file that defines a batch, read by 10_run_batch.sh, 11_machines.sh and 12_report.py.

  {"name": "v3b",                      results go to <repo>/db/<name>, the report to ~/node_ops/reports/<name>
   "ops_m": 40, "beta_star": 10, "ttl": 0,
   "workloads": ["W1", "W2"], "priorities": ["write", "read"],
   "time_limit_min": 620, "disk_floor_gb": 100,
   "action_bounds": "action_bounds.json", "controller_rules": "controller_rules.json",
   "env": {"DECAY": 0, "COMPACT_FLOOR": 1, "LEVEL_READS": 1},
   "arms": [
     {"tag": "v3n", "role": "native",    "arm": "native",   "about": "RocksDB as shipped"},
     {"tag": "v3c", "role": "control",   "arm": "turn_vdn", "about": "L0-only controller",
      "base": "base.ctl.json", "env": {"L0_BILL": 1}},
     {"tag": "v3f", "role": "treatment", "arm": "turn_vdn", "about": "v3 read forecast, fixed cut-off",
      "base": "base.b15q4.json", "set": {"trainer.read_model_closed": "fixed"}, "scan_stride": 16,
      "checks": ["smoke_check_v3b.py --light"]}],
   "smoke": {"ops_m": 2, "arms": ["v3f"], "set": {"trainer.read_model_turns": 32}},
   "machines": [{"name": "pr", "ip": "172.20.0.241", "seed_base": 10000,
                 "blocks": [{"T": 2, "L1": 128, "K": 4, "estimate_min": 179}]}]}

action_bounds and controller_rules (files beside the spec) are the plugin's bounds and b_max, required with a
controller arm; env holds run_experiment.sh flags for every run (an arm's own env overrides them). A turn_vdn
arm's "set" edits its base settings (dotted keys); its "unset" (a list of dotted keys) removes keys of the base.
Roles: exactly one native (the twin every arm is compared with), at most one control (the treatments are also
compared with it), any number of treatments. A block is one start setting on one machine: its tree, then each
workload's native, then for each workload and priority the control and the treatments, one seed. A machine's
calibration (optional) is a folder, or {"<T>": folder}; by default the machine's own sealed one. load() fills the defaults and refuses
a malformed spec, naming every problem.

The native arm may reuse an earlier batch's runs (10_run_batch.py Batch.reuse): "reuse_trees", a folder under <repo>/db
holding that batch's trees (e.g. "natives-20261129/suite-trees"), and "reuse_runs", a native run's folder under <repo>/db
with {W}, {setting} and {T} (e.g. "natives-20261129/suite-{W}/{setting}/40M/T{T}/native"). Trees built by another db_bench
are opened only when the spec's env names that build in TREE_ACCEPT_DBBENCH_SHA256 (lib/tree_identity.py)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
ARM = re.compile(r"^(native|hold|turn_vdn|static:[A-Za-z0-9_]+)$")
TAG = re.compile(r"^[a-z][a-z0-9]*$")
PRIORITIES = ("read", "write", "space", "balanced")
DEFAULT_CAL = "~/node_ops/machine-cal/this-machine"


def load(path: Path) -> dict:
    spec = json.loads(Path(path).read_text())
    problems = check(spec)
    if problems:
        raise ValueError(f"{path}: " + "; ".join(problems))
    spec.setdefault("ttl", 0)
    spec.setdefault("time_limit_min", 600)
    spec.setdefault("disk_floor_gb", 100)
    spec.setdefault("smoke", None)
    spec["_dir"] = str(Path(path).resolve().parent)
    return spec


def check(spec: dict) -> list[str]:
    p = []
    for key, kind in (("name", str), ("ops_m", int), ("beta_star", (int, float)), ("workloads", list),
                      ("priorities", list), ("arms", list), ("machines", list)):
        if not isinstance(spec.get(key), kind) or isinstance(spec.get(key), bool):
            p.append(f"{key} missing or not {getattr(kind, '__name__', 'a number')}")
    if p:
        return p
    if not TAG.match(spec["name"].replace("-", "")):
        p.append("name is letters, digits and dashes")
    if not all(isinstance(w, str) and re.fullmatch(r"W[1-5]", w) for w in spec["workloads"]):
        p.append("workloads are W1..W5")
    if not spec["priorities"] or any(x not in PRIORITIES for x in spec["priorities"]):
        p.append(f"priorities are among {PRIORITIES}")
    tags, roles = [], []
    for a in spec["arms"]:
        tags.append(a.get("tag"))
        roles.append(a.get("role"))
        if not TAG.match(str(a.get("tag"))):
            p.append(f"arm tag {a.get('tag')!r} is lower-case letters and digits")
        if a.get("role") not in ("native", "control", "treatment"):
            p.append(f"arm {a.get('tag')}: role is native, control or treatment")
        if not ARM.match(str(a.get("arm"))):
            p.append(f"arm {a.get('tag')}: arm {a.get('arm')!r} is native, hold, turn_vdn or static:<name>")
        if (a.get("role") == "native") != (a.get("arm") == "native"):
            p.append(f"arm {a.get('tag')}: the native role is the native arm and only it")
        for key in ("reuse_trees", "reuse_runs"):
            value = a.get(key)
            if value is None:
                continue
            if a.get("role") != "native":
                p.append(f"arm {a.get('tag')}: {key} is the native arm's")
            elif not isinstance(value, str) or not value or value.startswith("/") or ".." in value.split("/"):
                p.append(f"arm {a.get('tag')}: {key} is a folder under <repo>/db")
            elif key == "reuse_runs" and "{W}" not in value:
                p.append(f"arm {a.get('tag')}: reuse_runs names each workload's run with {{W}}")
            elif key == "reuse_runs" and not a.get("reuse_trees"):
                p.append(f"arm {a.get('tag')}: reuse_runs needs reuse_trees (a native is reused only with its tree)")
        online = a.get("online_prices", 0)
        if isinstance(online, bool) or online not in (0, 1):
            p.append(f"arm {a.get('tag')}: online_prices is 0 or 1")
        elif online and a.get("arm") != "turn_vdn":
            p.append(f"arm {a.get('tag')}: online_prices is for a turn_vdn arm")
        elif online and "trainer.online_prices" in (a.get("set") or {}):
            p.append(f"arm {a.get('tag')}: online_prices sets trainer.online_prices itself")
        elif online and a.get("cost_stride", 64) == 0:
            p.append(f"arm {a.get('tag')}: online_prices needs a cost_stride > 0")
        if a.get("arm") == "turn_vdn" and not a.get("base"):
            p.append(f"arm {a.get('tag')}: a turn_vdn arm needs its base settings file")
        unset = a.get("unset", [])
        if not isinstance(unset, list) or not all(isinstance(k, str) and k for k in unset):
            p.append(f"arm {a.get('tag')}: unset is a list of dotted settings keys")
        elif set(unset) & set(a.get("set") or {}):
            p.append(f"arm {a.get('tag')}: a key both set and unset")
    if any(a.get("arm") in ("hold", "turn_vdn") for a in spec["arms"]):
        for key in ("action_bounds", "controller_rules"):
            if not isinstance(spec.get(key), str):
                p.append(f"{key} (a file beside the spec) is needed with a controller arm")
    if len(set(tags)) != len(tags):
        p.append("arm tags repeat")
    if roles.count("native") != 1 or roles.count("control") > 1:
        p.append("one native arm and at most one control")
    names = [m.get("name") for m in spec["machines"]]
    if len(set(names)) != len(names) or not all(isinstance(n, str) and TAG.match(n) for n in names):
        p.append("machine names are unique lower-case letters and digits")
    for m in spec["machines"]:
        seen = set()
        for b in m.get("blocks", []):
            key = (b.get("T"), b.get("L1"), b.get("K"))
            if not all(isinstance(v, int) and not isinstance(v, bool) for v in key) or key[0] < 2:
                p.append(f"{m.get('name')}: block {b} needs whole T >= 2, L1 (MiB) and K")
            if key in seen:
                p.append(f"{m.get('name')}: block T{key[0]} {key[1]}:{key[2]} twice (one results folder per setting)")
            seen.add(key)
        if not m.get("blocks"):
            p.append(f"{m.get('name')}: no blocks")
    return p


def arms(spec: dict, role: str) -> list[dict]:
    return [a for a in spec["arms"] if a["role"] == role]


def results_root(spec: dict) -> Path:
    return REPO / "db" / spec["name"]


def report_dir(spec: dict) -> Path:
    return Path.home() / "node_ops" / "reports" / spec["name"]


def calibration(machine: dict, T: int) -> Path:
    """The machine's sealed calibration of T: the spec's folder (or {"<T>": folder}), else, on that machine,
    ~/node_ops/machine-cal/this-machine-T<T> where it calibrated several T, else this-machine."""
    cal = machine.get("calibration")
    if isinstance(cal, dict):
        return Path(cal[str(T)]).expanduser()
    if cal:
        return Path(cal).expanduser()
    own = Path(DEFAULT_CAL + f"-T{T}").expanduser()
    return own if own.is_dir() else Path(DEFAULT_CAL).expanduser()


def setting(block: dict) -> str:
    return f"T{block['T']}-l1{block['L1']}-k{block['K']}"


if __name__ == "__main__":
    s = load(Path(sys.argv[1]))
    print(f"{s['name']}: {len(s['arms'])} arms, {sum(len(m['blocks']) for m in s['machines'])} blocks on "
          f"{len(s['machines'])} machines")
