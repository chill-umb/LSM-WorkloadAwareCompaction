#!/usr/bin/env python3
"""Research loop: run one machine's part of a batch, from the batch's spec (lib/batch_spec.py).

  10_run_batch.py SPEC MACHINE [--stub] [--no-preflight] [--summaries-only]

  1 preflight   01_preflight.sh, up to two tries (the usual rebuild); --no-preflight (the owner's call for a
                machine whose parity check stays undecided) skips it and lets run_experiment.sh run without a
                marker (PREFLIGHT_SHORT_RUN_MAX_M = the batch's operations)
  2 validate    the whole queue before any run: the machine's sealed calibration of every T (prices, q-bar of
                every workload, c_set), every arm's settings (its base file, the spec's "set" edits, the machine's
                c_set, the arm's "unset" keys removed; written to ~/node_ops/<name>/settings/ and checked to differ
                from the base in those keys only), every block's start K inside the plugin's [k0_min, k0_cap] (the
                spec's action bounds) and
                on each turn_vdn arm's K ladder, every extra check's script. Any problem: EXIT=QUEUE_INVALID
  3 blocks      in order; a block starts only while minutes elapsed + its estimate <= time_limit_min and the
                results disk has disk_floor_gb free. A block (lib/run_block.sh): the setting's tree, each
                workload's native, then per workload and priority the control and the treatments, one seed.
                The native arm's reuse_trees / reuse_runs (batch_spec.py): an earlier batch's tree of the setting
                (hard links: a tree is only read) and its completed natives (copies, without their summaries)
                are put in this batch's folders first, so the block reuses the tree and skips those natives
                (seed_base + 1000 x the block's index). After the first block's natives, the smoke: each smoke
                arm at smoke ops on that tree with the smoke's edits, check_turn_run.py --strict, the command
                equal to the native twin's, the arm's smoke_checks; a failure stops the machine (SMOKE_FAILED)
  4 checks      after every run: its exit code, ttl (command, RocksDB LOG, fingerprint), the command equal to the
                native twin's (paths, tags, plugin flags, op counts, scan stride and multipliers aside), a
                controller run's plugin config against its settings and seed, check_turn_run.py for turn_vdn
                runs (reported), the trainer's lag, the arm's "checks". A failed run is logged; the queue goes on
  5 summaries   after the queue (never between runs: the controller's L3 is shared): lib/run_summary.py on every
                run of this batch on this machine, each T with its calibration (--summaries-only: this step alone,
                as 11_machines.py collect runs it)
Log ~/node_ops/<name>.log; its last lines are SKIPPED=<blocks not started> and EXIT=<failed runs> (or PF_FAIL,
QUEUE_INVALID, SMOKE_FAILED). --stub: steps 2 and 3 without running anything (the commands are logged)."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PIPELINE = Path(__file__).resolve().parent
LIB = PIPELINE / "lib"
REPO = PIPELINE.parents[1]
sys.path.insert(0, str(LIB))
import batch_spec  # noqa: E402

PY = REPO / ".venv-dbbench" / "bin" / "python"
PY = PY if PY.exists() else Path(sys.executable)


class Log:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def say(self, msg: str) -> None:
        with open(self.path, "a") as fh:
            fh.write(f"=== {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} {msg}\n")

    def raw(self, msg: str) -> None:
        with open(self.path, "a") as fh:
            fh.write(msg + "\n")


# --------------------------------------------------------------------------- settings and validation
def set_key(d: dict, dotted: str, value) -> None:
    *path, last = dotted.split(".")
    for p in path:
        d = d.setdefault(p, {})
    d[last] = value


def del_key(d: dict, dotted: str) -> bool:
    *path, last = dotted.split(".")
    try:
        for p in path:
            d = d[p]
        del d[last]
    except (KeyError, TypeError):
        return False
    return True


def flat(d: dict, prefix="") -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out.update(flat(v, f"{prefix}{k}."))
        else:
            out[f"{prefix}{k}"] = v
    return out


def settings_for(spec: dict, arm: dict, cal: Path, smoke: bool = False) -> tuple[dict, list[str]]:
    """The arm's turn settings: its base file, the spec's edits (and the smoke's), the machine's c_set, then the
    arm's "unset" keys removed."""
    base = json.loads((Path(spec["_dir"]) / arm["base"]).read_text())
    out = json.loads(json.dumps(base))
    edits = dict(arm.get("set", {}))
    if smoke:
        edits.update((spec.get("smoke") or {}).get("set", {}))
    c_set = json.loads((cal / "turn_settings.machine.json").read_text())["trainer"]["c_set"]
    edits["trainer.c_set"] = c_set
    if arm.get("online_prices"):
        edits["trainer.online_prices"] = 1      # the arm's own key (zero calibration, 2026-12-15)
    for k, v in edits.items():
        set_key(out, k, v)
    unset = arm.get("unset", [])
    problems = [f"{arm['tag']}: unset {k} is not in {arm['base']}" for k in unset if not del_key(out, k)]
    a, b = flat(base), flat(out)
    changed = {k for k in a.keys() | b.keys() if a.get(k) != b.get(k)}
    stray = {k for k in changed - set(edits) if not any(k == u or k.startswith(u + ".") for u in unset)}
    problems += [f"{arm['tag']}: settings changed {k} beyond the spec's edits" for k in sorted(stray)]
    return out, problems


def bounds(spec: dict) -> dict:
    return json.loads((Path(spec["_dir"]) / spec["action_bounds"]).read_text())


def k_problems(spec: dict, arm: dict, settings: dict | None, block: dict) -> list[str]:
    """The plugin refuses a start K outside [k0_min, k0_cap], and a turn arm a K that is not on its ladder."""
    b, K, out = bounds(spec), block["K"], []
    if not b["k0_min"] <= K <= b["k0_cap"]:
        out.append(f"{arm['tag']} {batch_spec.setting(block)}: start K {K} is outside the plugin's "
                   f"[k0_min, k0_cap] = [{b['k0_min']}, {b['k0_cap']}]")
    if settings is not None:
        ladder = [int(x) for x in str(settings["plugin"].get("turn_k_rungs", "")).split(":") if x]
        if K not in ladder:
            out.append(f"{arm['tag']} {batch_spec.setting(block)}: start K {K} is not on the K ladder {ladder}")
    return out


def cal_problems(spec: dict, cal: Path, T: int) -> list[str]:
    need = ("MACHINE_CALIBRATED", "prices.machine.json", "qbar.json", "turn_settings.machine.json")
    missing = [n for n in need if not (cal / n).exists()]
    if missing:
        return [f"T{T}: calibration {cal} lacks {', '.join(missing)} (02_calibrate_machine.sh)"]
    q = json.loads((cal / "qbar.json").read_text())
    return [f"T{T}: {cal}/qbar.json has no positive q-bar for {w}" for w in spec["workloads"]
            if not (isinstance(q.get(w), (int, float)) and q[w] > 0)]


def check_cmds(cmds: list[str], **kw) -> list[list[str]]:
    return [shlex.split(c.format(**kw)) for c in cmds]


def validate(spec: dict, machine: dict, settings_dir: Path) -> tuple[list[str], dict]:
    """Every problem of this machine's queue, and the settings files written: {(tag, T, smoke): path}."""
    problems, files = [], {}
    for key in ("action_bounds", "controller_rules"):
        if spec.get(key) and not (Path(spec["_dir"]) / spec[key]).exists():
            problems.append(f"{key} {spec[key]} not found beside the spec")
    if problems:
        return problems, files
    smoke_tags = (spec.get("smoke") or {}).get("arms", [])
    for t in smoke_tags:
        if t not in [a["tag"] for a in spec["arms"] if a["arm"] == "turn_vdn"]:
            problems.append(f"smoke arm {t} is not a turn_vdn arm of the spec")
    for T in sorted({b["T"] for b in machine["blocks"]}):
        cal = batch_spec.calibration(machine, T)
        cp = cal_problems(spec, cal, T)
        problems += cp
        for arm in spec["arms"]:
            st = None
            if arm["arm"] == "turn_vdn" and not cp:
                for smoke in ((False, True) if arm["tag"] in smoke_tags else (False,)):
                    st, p = settings_for(spec, arm, cal, smoke)
                    problems += p
                    path = settings_dir / f"{arm['tag']}{'.smoke' if smoke else ''}.T{T}.json"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(st, indent=1))
                    files[(arm["tag"], T, smoke)] = path
            if arm["arm"] in ("hold", "turn_vdn"):
                for b in machine["blocks"]:
                    if b["T"] == T:
                        problems += k_problems(spec, arm, st, b)
            for c in arm.get("checks", []) + arm.get("smoke_checks", []):
                script = shlex.split(c.format(run="RUN", kit=spec["_dir"], py=PY, prices="P", tag=arm["tag"]))
                scripts = [s for s in script if s.endswith((".py", ".sh"))]
                if scripts and not Path(scripts[0]).exists():
                    problems.append(f"{arm['tag']}: check script {scripts[0]} not found")
    return problems, files


# --------------------------------------------------------------------------- runs and checks
def run_dir(spec: dict, tag: str, mode: str, w: str, block: dict, ops: int, arm: str) -> Path:
    return (batch_spec.results_root(spec) / f"{tag}-{mode}-{w}" / batch_spec.setting(block) / f"{ops}M"
            / f"T{block['T']}" / arm)


def norm(text: str, root: Path) -> str:
    """A command with what legitimately differs from its native twin's taken out. A twin reused from an
    earlier batch (reuse_runs) names that batch's folders and the tree checker's path of its day; the tree's
    identity, which the command carries, is still compared."""
    text = re.sub(re.escape(str(root)) + r"/suite-dbs/\S*", "DBDIR", text)
    text = re.sub(r"[^\s=]*/db/[^/\s]+/suite-dbs/\S*", "DBDIR", text)
    text = re.sub(r"[^\s=]*/db/[^/\s]+/suite-trees/", "TREES/", text)
    text = re.sub(r"[^\s=]*/tree_identity\.py", "TREECHECK", text)
    # C5 prewarm (PREWARM_TREE_COPY=1): the reader script and its record, which lives in the run's own folder
    text = re.sub(r"[^\s=]*/prewarm_db\.py", "PREWARMCHECK", text)
    text = re.sub(r"[^\s=]*/prewarm\.json", "PREWARMREC", text)
    text = re.sub(r"[^\s=]*/evict\.json", "EVICTREC", text)
    for pat, rep in ((r"--rl_host_log=\S*", "--rl_host_log=HOSTLOG"), (r"--reads=[0-9]+", "--reads=N"),
                     (r"--mix_phases=\S*", "--mix_phases=P"), (r" --rl_plugin(_config)?=\S*", ""),
                     (r" --ttl_seconds=[0-9]*", ""), (r" --rl_scan_sample_stride=[0-9]*", ""),
                     (r" --rl_cost_sample_stride=[0-9]*", ""),
                     (r" --level_target_multipliers=\S*", "")):
        text = re.sub(pat, rep, text)
    return text


def same_command(run: Path, twin: Path, root: Path) -> bool:
    a, b = run / "command.txt", twin / "command.txt"
    return a.exists() and b.exists() and norm(a.read_text(), root) == norm(b.read_text(), root)


def ttl_ok(run: Path, ttl: int) -> bool:
    try:
        return (f"--ttl_seconds={ttl} " in (run / "command.txt").read_text()
                and re.search(rf"Options\.ttl: {ttl}$", (run / "rocksdb_LOG.txt").read_text(errors="replace"), re.M)
                is not None and f":ttl{ttl}:" in (run / "metadata.env").read_text())
    except OSError:
        return False


def config_problems(run: Path, settings: dict | None, seed: int | None) -> list[str]:
    cfg_path = run / "plugin_config.json"
    if not cfg_path.exists():
        return ["no plugin_config.json"]
    cfg = json.loads(cfg_path.read_text())
    out = []
    if seed is not None and cfg.get("seed") != seed:
        out.append(f"seed {cfg.get('seed')}, want {seed}")
    for k, v in ((settings or {}).get("plugin") or {}).items():
        if k in cfg and cfg[k] != v:
            out.append(f"{k} {cfg[k]!r}, settings {v!r}")
    return out


def trainer_lag(run: Path) -> int | None:
    h, s = run / "host_log.jsonl", run / "turn_trainer_summary.json"
    return round(s.stat().st_mtime - h.stat().st_mtime) if h.exists() and s.exists() else None


class Batch:
    def __init__(self, spec, machine, log, stub):
        self.spec, self.m, self.log, self.stub = spec, machine, log, stub
        self.root = batch_spec.results_root(spec)
        self.env = {k: str(v) for k, v in (spec.get("env") or {}).items()}
        self.fails = 0
        self.files = {}

    def arm_env(self, arm: dict, block: dict, mode: str, w: str, ops: int, seed_base: int, smoke=False) -> dict:
        cal = batch_spec.calibration(self.m, block["T"])
        env = {**self.env, **{k: str(v) for k, v in (arm.get("env") or {}).items()},
               "NVME": str(self.root), "ALLOW_ROOT_DISK": "1", "RESUME": "1",
               "MIN_FREE_GB": str(self.spec["disk_floor_gb"]), "SUITE_RUN_OPERATIONS_M": str(ops),
               "POLICY_SEED_BASE": str(seed_base), "DBBENCH_TTL_SECONDS": str(self.spec["ttl"]),
               "MACHINE_CAL": "off", "PRICES_FILE": str(cal / "prices.machine.json"),
               "RL_QBAR_FILE": str(cal / "qbar.json"), "RL_SCAN_SAMPLE_STRIDE": str(arm.get("scan_stride", 0)),
               "RL_COST_SAMPLE_STRIDE": str(arm.get("cost_stride", 64 if arm.get("online_prices") else 0)),
               "ONLINE_PRICES": str(int(arm.get("online_prices", 0))),
               "RL_TAG": ("s" if smoke else "") + arm["tag"], "RL_T": str(block["T"]),
               "RL_SETTING": f"{block['L1']}:{block['K']}", "RL_MODES": mode, "RL_WORKLOADS": w,
               "RL_ARMS": arm["arm"], "RL_BETA_STAR": str(self.spec["beta_star"])}
        for key, var in (("action_bounds", "ACTION_BOUNDS_FILE"), ("controller_rules", "CONTROLLER_RULES_FILE")):
            if self.spec.get(key):
                env[var] = str(Path(self.spec["_dir"]) / self.spec[key])
        if arm["arm"] == "turn_vdn":
            env["TURN_SETTINGS_FILE"] = str(self.files[(arm["tag"], block["T"], smoke)])
        return env

    def run(self, arm, block, mode, w, ops, seed_base, smoke=False) -> tuple[int, Path]:
        env = self.arm_env(arm, block, mode, w, ops, seed_base, smoke)
        d = run_dir(self.spec, env["RL_TAG"], mode, w, block, ops, arm["arm"])
        what = f"{env['RL_TAG']} [{arm['arm']}] {mode} {w} {batch_spec.setting(block)} {ops}M seed base {seed_base}"
        self.log.say(f"{what} start")
        if self.stub:
            self.log.raw("STUB " + " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(env.items())
                                            if k not in os.environ or os.environ[k] != v)
                         + f" {LIB / 'run_block.sh'}")
            self.log.say(f"{what} rc=0 (stub)")
            return 0, d
        with open(self.log.path, "a") as fh:
            rc = subprocess.run([str(LIB / "run_block.sh")], env={**os.environ, **env}, stdin=subprocess.DEVNULL,
                                stdout=fh, stderr=subprocess.STDOUT).returncode
        self.log.say(f"{what} rc={rc}")
        return rc, d

    def checks(self, arm, d, twin, block, seed_base, ops, smoke=False) -> bool:
        ok = True
        if not ttl_ok(d, self.spec["ttl"]):
            self.log.raw(f"TTLCHECK FAIL ttl {self.spec['ttl']} not in the command, the RocksDB LOG or the fingerprint")
            ok = False
        if arm["arm"] == "native":
            return ok
        if not same_command(d, twin, self.root):
            self.log.say(f"command DIFFERS from the native twin's ({twin.relative_to(self.root)})")
            ok = False
        if arm["arm"] in ("hold", "turn_vdn"):
            st = None
            if arm["arm"] == "turn_vdn":
                st = json.loads(self.files[(arm["tag"], block["T"], smoke)].read_text())
            seed = seed_base + 100000 + ops * 100 + block["T"] if arm["arm"] == "turn_vdn" else None
            cp = config_problems(d, st, seed)
            if cp:
                self.log.raw(f"CONFIGCHECK FAIL {'; '.join(cp)}")
                ok = False
        if arm["arm"] == "turn_vdn":
            prices = batch_spec.calibration(self.m, block["T"]) / "prices.machine.json"
            strict = ["--strict", "--min-pushes", str((self.spec.get("smoke") or {}).get("min_pushes", 3))] if smoke else []
            rc = subprocess.run([str(PY), str(LIB / "check_turn_run.py"), "--result", str(d), "--prices", str(prices),
                                 "--output", str(d / "turn_check.json"), *strict],
                                capture_output=True, text=True).returncode
            if rc:
                self.log.raw(f"TURNCHECK FAIL ({'strict' if smoke else 'reported'}): see {d / 'turn_check.json'}")
                ok = ok and not smoke
            self.log.raw(f"TRAINERLAG {trainer_lag(d)} s ({d.relative_to(self.root)})")
        prices = batch_spec.calibration(self.m, block["T"]) / "prices.machine.json"
        for cmd in check_cmds(arm.get("smoke_checks" if smoke else "checks", []), run=d, kit=self.spec["_dir"],
                              py=PY, prices=prices, tag=arm["tag"]):
            done = subprocess.run(cmd, capture_output=True, text=True)
            self.log.raw((done.stdout + done.stderr).strip()[-2000:])
            if done.returncode:
                self.log.raw(f"CHECK FAIL {' '.join(cmd)[:200]}")
                ok = False
        return ok

    def reuse(self, block) -> None:
        """The native arm's reuse_trees and reuse_runs for this block: the earlier batch's tree of the setting,
        hard-linked into this batch's suite-trees (preload_tree.sh then reuses it), and each workload's
        completed native, copied without its run_summary.json and turn_check.json (priced again here) into
        this batch's native folder (run_experiment.sh then skips it). A native is reused only with its tree:
        a setting whose earlier tree is missing, or whose database was removed (DATABASE_REMOVED, no db/),
        builds its own tree and runs its own natives. Nothing goes over an existing folder; a missing native
        runs here. Each is written beside and renamed into place."""
        native = batch_spec.arms(self.spec, "native")[0]
        if not native.get("reuse_trees"):
            return
        db, name = batch_spec.REPO / "db", batch_spec.setting(block)
        trees = [src for src in sorted((db / native["reuse_trees"]).glob(f"{name}-*"))
                 if (src / "COMPLETED").exists()]
        live = [src for src in trees if (src / "db").is_dir() and not (src / "DATABASE_REMOVED").exists()]
        for src in trees:
            if src not in live:
                self.log.say(f"{name}: not reusing the tree {src}: its database was removed")
        if not live:
            return
        pairs = [(src, self.root / "suite-trees" / src.name, True) for src in live]
        if native.get("reuse_runs"):
            pairs += [(db / native["reuse_runs"].format(W=w, setting=name, T=block["T"]),
                       run_dir(self.spec, native["tag"], self.spec["priorities"][0], w, block, self.spec["ops_m"],
                               "native"), False) for w in self.spec["workloads"]]
        for src, dst, tree in pairs:
            if not (src / "COMPLETED").exists() or dst.exists():
                continue
            what = "tree" if tree else "native"
            self.log.say(f"{name}: reusing the {what} {src}" + (" (stub)" if self.stub else ""))
            if self.stub:
                continue
            tmp = dst.with_name(dst.name + ".reusing")
            shutil.rmtree(tmp, ignore_errors=True)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if tree:
                shutil.copytree(src, tmp, copy_function=os.link)
            else:
                shutil.copytree(src, tmp, ignore=shutil.ignore_patterns("run_summary.json", "turn_check.json"))
            tmp.rename(dst)

    def one(self, arm, block, mode, w, ops, seed_base, twin=None, smoke=False) -> bool:
        rc, d = self.run(arm, block, mode, w, ops, seed_base, smoke)
        if self.stub:
            return True
        good = rc == 0 and self.checks(arm, d, twin, block, seed_base, ops, smoke)
        if not good:
            self.fails += 1
        return good

    def smoke(self, block, seed_base) -> bool:
        sm = self.spec.get("smoke") or {}
        w = sm.get("workload", self.spec["workloads"][0])
        mode = sm.get("priority", self.spec["priorities"][0])
        native = batch_spec.arms(self.spec, "native")[0]
        twin = run_dir(self.spec, native["tag"], self.spec["priorities"][0], w, block, self.spec["ops_m"], "native")
        for tag in sm.get("arms", []):
            arm = next(a for a in self.spec["arms"] if a["tag"] == tag)
            if not self.one(arm, block, mode, w, sm.get("ops_m", 2), seed_base, twin, smoke=True):
                self.log.say(f"smoke {tag} FAILED")
                return False
        if sm.get("arms"):
            self.log.say(f"smoke ok ({', '.join(sm['arms'])})")
        return True

    def blocks(self) -> int:
        t0, skipped, smoked = time.time(), 0, not (self.spec.get("smoke") or {}).get("arms")
        native = batch_spec.arms(self.spec, "native")[0]
        others = batch_spec.arms(self.spec, "control") + batch_spec.arms(self.spec, "treatment")
        blocks = self.m["blocks"]
        for i, b in enumerate(blocks):
            el = (time.time() - t0) / 60
            if not self.stub:
                free = shutil.disk_usage(self.root if self.root.exists() else self.root.parent).free / 2 ** 30
                if free < self.spec["disk_floor_gb"]:
                    self.log.say(f"only {free:.0f} GB free (floor {self.spec['disk_floor_gb']} GB): stopping")
                    skipped += len(blocks) - i
                    break
            if el + b.get("estimate_min", 0) > self.spec["time_limit_min"]:
                self.log.say(f"block {i + 1} {batch_spec.setting(b)} skipped: {el:.0f} min + estimate "
                             f"{b.get('estimate_min', 0)} min > {self.spec['time_limit_min']}")
                skipped += 1
                continue
            sb = self.m["seed_base"] + 1000 * i
            self.log.say(f"block {i + 1} {batch_spec.setting(b)} at {el:.0f} min, seed base {sb}")
            mode0 = self.spec["priorities"][0]
            self.reuse(b)
            for w in self.spec["workloads"]:
                self.one(native, b, mode0, w, self.spec["ops_m"], sb)
            if not smoked:
                if not self.smoke(b, sb):
                    self.log.raw(f"SKIPPED={skipped + len(blocks) - i}")
                    self.log.raw("EXIT=SMOKE_FAILED")
                    raise SystemExit(1)
                smoked = True
            for w in self.spec["workloads"]:
                twin = run_dir(self.spec, native["tag"], mode0, w, b, self.spec["ops_m"], "native")
                for mode in self.spec["priorities"]:
                    for arm in others:
                        self.one(arm, b, mode, w, self.spec["ops_m"], sb, twin)
            self.log.say(f"block {i + 1} {batch_spec.setting(b)} done at {(time.time() - t0) / 60:.0f} min; "
                         f"failed runs so far {self.fails}")
        return skipped


def summaries(spec: dict, machine: dict, log: Log) -> int:
    """lib/run_summary.py on every run of this batch here that has none yet, each T with its calibration."""
    root, bad = batch_spec.results_root(spec), 0
    for T in sorted({b["T"] for b in machine["blocks"]}):
        runs = [p for p in sorted(root.glob(f"*-*-W*/T{T}-l1*-k*/*M/T{T}/*"))
                if p.is_dir() and not (p / "run_summary.json").exists()]
        if not runs:
            continue
        cal = batch_spec.calibration(machine, T)
        done = subprocess.run([str(PY), str(LIB / "run_summary.py"), "--prices", str(cal / "prices.machine.json"),
                               "--q-bar-file", str(cal / "qbar.json"), "--beta-star", str(spec["beta_star"]),
                               "--modes", ",".join(spec["priorities"]), *map(str, runs)],
                              capture_output=True, text=True)
        log.say(f"summaries T{T}: {len(runs)} runs, rc {done.returncode}")
        bad += done.returncode != 0
    return bad


def sweep_db_cache(spec: dict, log: Log) -> None:
    """Release stale page cache under <repo>/db before a batch starts (Fix 1B,
    2026-12-16) so earlier batches' master trees or kept DBs do not shrink
    MemFree for block 1's native arm. Non-destructive and skipped if
    ISOLATE_TREE_COPY=0."""
    iso = str((spec.get("env") or {}).get("ISOLATE_TREE_COPY", os.environ.get("ISOLATE_TREE_COPY", "1")))
    if iso == "0":
        return
    db_root = batch_spec.REPO / "db"
    if not db_root.is_dir():
        return
    done = subprocess.run([str(PY), str(LIB / "prewarm_db.py"), "--sweep", "--min-bytes", str(1 << 20),
                           str(db_root)], capture_output=True, text=True)
    msg = (done.stdout or done.stderr).strip()
    if done.returncode == 0:
        log.say(msg or f"swept db cache under {db_root}")
    else:
        log.say(f"warning: db cache sweep failed (rc {done.returncode}): {msg}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec", type=Path)
    ap.add_argument("machine")
    ap.add_argument("--stub", action="store_true")
    ap.add_argument("--no-preflight", action="store_true")
    ap.add_argument("--summaries-only", action="store_true")
    a = ap.parse_args(argv)
    spec = batch_spec.load(a.spec)
    machine = next((m for m in spec["machines"] if m["name"] == a.machine), None)
    if machine is None:
        raise SystemExit(f"no machine {a.machine} in {a.spec}")
    state = Path.home() / "node_ops" / spec["name"]
    log = Log(state / "stub.log" if a.stub else Path.home() / "node_ops" / f"{spec['name']}.log")
    if a.summaries_only:
        bad = summaries(spec, machine, log)
        log.raw(f"SUMMARIES_EXIT={bad}")
        return 1 if bad else 0
    log.say(f"batch {spec['name']} on {a.machine}: {len(machine['blocks'])} blocks"
            + (" (stub)" if a.stub else ""))
    state.mkdir(parents=True, exist_ok=True)
    if not a.stub and not a.no_preflight:
        ok = False
        for attempt in (1, 2):
            with open(state / f"preflight-try{attempt}.log", "w") as fh:
                rc = subprocess.run([str(PIPELINE / "01_preflight.sh")], cwd=REPO, stdin=subprocess.DEVNULL,
                                    env={**os.environ, "CONFIRM_PREFLIGHT_VERIFICATION": "YES"},
                                    stdout=fh, stderr=subprocess.STDOUT).returncode
            log.say(f"preflight try {attempt}: rc {rc}")
            if rc == 0:
                ok = True
                break
        if not ok:
            log.raw("EXIT=PF_FAIL")
            return 1
    elif a.no_preflight and not a.stub:
        os.environ["PREFLIGHT_SHORT_RUN_MAX_M"] = str(spec["ops_m"])
        log.say("preflight SKIPPED (--no-preflight): runs start without a marker")
    problems, files = validate(spec, machine, state / "settings")
    for p in problems:
        log.raw(f"INVALID {p}")
    if problems:
        log.raw("EXIT=QUEUE_INVALID")
        return 1
    batch = Batch(spec, machine, log, a.stub)
    batch.files = files
    if not a.stub:
        sweep_db_cache(spec, log)
    skipped = batch.blocks()
    if not a.stub:
        summaries(spec, machine, log)
    log.raw(f"SKIPPED={skipped}")
    log.raw(f"EXIT={batch.fails}")
    return 0 if batch.fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
