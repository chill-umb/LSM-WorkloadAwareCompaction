#!/usr/bin/env python3
"""The calibration spec of `02_calibrate_machine.sh workers SPEC` (owner, 2026-12-05): which machines of
worker_private_ip.txt calibrate which T, and which workloads. A machine may have several T; it runs them one
after another, each a calibration of its own.

  {
    "workloads": ["W1", "W2", "W3", "W4", "W5"],
    "machines": {"1": [2, 3], "2": [4, 5], "3": [6, 7], "4": [8]},

    optional:
    "ops_m": 40,                      millions of operations per native run (the suite's run)
    "name": "this-machine",           T's calibration goes to ~/node_ops/machine-cal/<name>-T<T> (a batch finds
                                      this-machine-T<T> unnamed; another name, its spec names it), CAL_TAG
                                      <name's letters and digits>t<T>
    "setting": "128:4",               CAL_SETTING, <L1 MiB>:<K>
    "base_prices": "~/node_ops/prices/prices.base.v5.json",
    "prices": "~/node_ops/prices/prices.provisional.v5.json",
    "preflight": 1                    0: the machines have no preflight marker, and the calibration's tree and
                                      natives run as short runs (a batch spec's "preflight": false)
  }

The machines' keys are the indexes of worker_private_ip.txt; a listed machine the spec does not name is not
calibrated.

  calibration_spec.py SPEC < "<index> <ip>" lines

prints the plan: "set <key> <value>" lines (ops, name, tag, setting, base_prices, prices, preflight), then one
"machine <index> <ip> <T> [<T> ...]" line per machine, in the list's order. A bad spec exits 2 with the reason.
"""
from __future__ import annotations

import difflib
import json
import re
import sys

WORKLOADS = ("W1", "W2", "W3", "W4", "W5")
DEFAULTS = {
    "ops_m": 40,
    "name": "this-machine",
    "setting": "128:4",
    "base_prices": "~/node_ops/prices/prices.base.v5.json",
    "prices": "~/node_ops/prices/prices.provisional.v5.json",
    "preflight": 1,
}
KEYS = ("workloads", "machines", *DEFAULTS)


class SpecError(ValueError):
    pass


def _whole(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def plan(spec, listed: list[tuple[str, str]]) -> list[str]:
    """The plan's lines for SPEC (a parsed JSON value) and the worker list's (index, ip) pairs."""
    if not isinstance(spec, dict):
        raise SpecError("the spec is not a JSON object")
    for key in spec:
        if key not in KEYS:
            near = difflib.get_close_matches(key, KEYS, n=1)
            raise SpecError(f"unknown key {key!r}" + (f"; did you mean {near[0]!r}?" if near else
                                                      f"; the keys are {', '.join(KEYS)}"))
    for key in ("workloads", "machines"):
        if key not in spec:
            raise SpecError(f"{key!r} is missing")
    s = {**DEFAULTS, **spec}

    workloads = s["workloads"]
    if (not isinstance(workloads, list) or not workloads or len(set(map(str, workloads))) != len(workloads)
            or any(w not in WORKLOADS for w in workloads)):
        raise SpecError(f"'workloads' is a list of distinct workloads from {', '.join(WORKLOADS)}")
    if not _whole(s["ops_m"]) or s["ops_m"] < 1:
        raise SpecError("'ops_m' is a whole number of millions of operations, 1 or more")
    name = s["name"]
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise SpecError("'name' is letters, digits, '.', '_' and '-', starting with a letter or digit")
    tag = re.sub(r"[^a-z0-9]", "", name.lower())
    if not tag[:1].isalpha():
        tag = "cal" + tag
    if not isinstance(s["setting"], str) or not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", s["setting"]):
        raise SpecError("'setting' is \"<L1 MiB>:<K>\", e.g. \"128:4\"")
    for key in ("base_prices", "prices"):
        if not isinstance(s[key], str) or not s[key] or any(c.isspace() for c in s[key]):
            raise SpecError(f"{key!r} is a path without spaces")
    if s["preflight"] not in (0, 1, True, False):
        raise SpecError("'preflight' is 1 or 0")

    machines = s["machines"]
    if not isinstance(machines, dict) or not machines:
        raise SpecError("'machines' maps a machine's index to its T values, e.g. {\"1\": [2, 3]}")
    ips = dict(listed)
    for index, ts in machines.items():
        if index not in ips:
            raise SpecError(f"machine {index!r} is not in the worker list (its indexes: {', '.join(ips)})")
        if (not isinstance(ts, list) or not ts or any(not _whole(t) or t < 2 for t in ts)
                or len(set(ts)) != len(ts)):
            raise SpecError(f"machine {index}'s T values are distinct whole numbers of 2 or more, e.g. [2, 3]")

    ops = " ".join(f"{w}:{s['ops_m']}" for w in workloads)
    lines = [
        f"set ops {ops}",
        f"set name {name}",
        f"set tag {tag}",
        f"set setting {s['setting']}",
        f"set base_prices {s['base_prices']}",
        f"set prices {s['prices']}",
        f"set preflight {int(bool(s['preflight']))}",
    ]
    lines += [f"machine {index} {ip} {' '.join(map(str, machines[index]))}"
              for index, ip in listed if index in machines]
    return lines


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: calibration_spec.py SPEC < \"<index> <ip>\" lines", file=sys.stderr)
        return 2
    try:
        with open(argv[0]) as fh:
            spec = json.load(fh)
    except (OSError, ValueError) as e:
        print(f"[02] cannot read the calibration spec {argv[0]}: {e}", file=sys.stderr)
        return 2
    listed = [tuple(line.split()) for line in sys.stdin if line.strip()]
    try:
        print("\n".join(plan(spec, listed)))
    except SpecError as e:
        print(f"[02] calibration spec {argv[0]}: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
