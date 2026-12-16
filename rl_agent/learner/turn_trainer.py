#!/usr/bin/env python3
"""The turn mode's trainer (controller/turn.h; the design is
~/latex/2026-11-07-rl-design/rl-design.tex, §7-§9). Tails the plugin's
decision log ("turn_start", "turn" and "stop" lines) and the fork's host
log, and for each turn line after the first:

* prices the turn it closes, [op0, op1), with cost model 2 on the host log
  exactly as 04 does (learned2.HostLogPricer), so J_t is the evaluator's J;
* builds the transition (s, a) of the line before -> (s', M(s')) of this
  one, with the SetOptions calls it caused (the earlier line's "set" and
  this one's "mid_applies") and both states' owed work (their "owed");
* scores it before learning from it (the prequential 1-step TD error);
* stores it, and takes steps_per_turn steps of 4-step double DQN on
  batches from the whole run once min_replay transitions are stored.

The reward (§7): r_t = (-J_t - c_set n_set - jbar) / spread
+ (gamma Phi(s') - Phi(s)) / spread, with Phi(s) = -sum_i p_i d_i(s), p_i the
run's realised merge price per merge input byte at level i. The input
scaling, jbar, spread and p are frozen between pushes; every
push_every_turns transitions they are refrozen and the weights are written
atomically (RLTW0001, turn_weights.py). Cold start: nothing is read from
another run.

With the plugin config's turn_l0_bill 1 (L0_BILL; L0 alone, turn_acting 1),
J_t in the reward is L0's own bill instead: beta_r times L0's read counts of
the turn (the plugin's "l0_read") at cost model 2's base prices, plus each
L0 merge that finished in the turn at its whole price (merge_prices), with
no shaping. The "turn" lines keep "J", the evaluator's, and add the bill's
parts "bill_read" and "bill_merge".

With the trainer settings' l0_bill_written 1 (needs turn_l0_bill 1) the bill
also holds the three merge steps below L0, charged when the bytes are written
(written_bill.py; ratios over the last written_turns turns, default 32): the
"turn" lines add "bill_written" (their sum) and "bill_cells" (steps 0..3).

With the trainer settings' l0_bill_deep 1 (needs turn_l0_bill 1; not with
l0_bill_written 1, which charges the same merges another way) the bill also
holds every merge out of L1, L2 and L3 that finished in the turn, each at its
whole price, as L0's own merges are (merge_prices): the work K pushes below
L1 is billed to L0 as it is paid. The "turn" lines add "bill_deep" (the sum)
and "bill_deep_levels" (L1, L2, L3).

With the trainer settings' l0_bill_z 1 (bill Z; needs turn_l0_bill 1; not
with l0_bill_written 1, nor with l0_bill_deep 1, whose merges it already
holds) the bill is l0_bill_deep's plus the change over the turn of three
debt ledgers (debt_bill.py): money owed for the bytes L1 and L2 must still
pass down and for the merge input L3 owes, booked at the day's price per
byte as what is owed grows and released at the booked average as it
shrinks, so the bill can be negative. The ledgers start from the first turn
line's tree ("B", "C"; what it owes is never booked) and take each priced
turn in order. The level sizes after a turn are rebuilt from that tree and
every flush and finished job of the host log up to the turn's end (the
pricer's job set, records applied once each in order, a dropped line's
too), not read from the line's "B", which leaves out the bytes of merges in
flight: bytes then move between levels when a job ends, in the turn whose
bill prices it, not when it starts. The targets are each line's "C". The
"turn" lines add, beside "bill_deep" and "bill_deep_levels", "bill_debt"
(the change), "bill_debt_levels" (L1, L2, L3), "debt" (the three balances)
and "tree" (the rebuilt sizes of L0..L4, bytes).

With l0_bill_z_carry 0 too (needs l0_bill_z 1; absent or 1: as above) the
ledgers leave L0's bytes out of what is owed (debt_bill.py, option 1): a
flush books nothing while its bytes wait in L0, and the growth of L1 that
L0's merge causes is booked in the turn that merge finishes. The "turn"
lines then also carry "debt_carry": 0.

With l0_bill_z_l3 0 (needs l0_bill_z 1; absent or 1: as above) there is no
ledger for the merges out of L3: what is owed is E_1 and E_2 only, the third
ledger stays 0, and the merges out of L3 are still charged as paid. The
"turn" lines then also carry "debt_l3": 0.

  python -m learner.turn_trainer --plugin-config CFG --decisions D.jsonl \\
      --host-log H.jsonl --weights W.bin --settings S.json \\
      --log turn_trainer.jsonl --summary turn_trainer_summary.json \\
      [--archive DIR]

Telemetry lines in --log: "turn" (the priced transition), "train" (one
gradient step's loss), "push", "stop". Run from rl_agent/ (or with rl_agent
on PYTHONPATH)."""

from __future__ import annotations

import argparse
import bisect
import copy
import json
import math
import os
import random
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "learner"

from learner import debt_bill as DB  # noqa: E402
from learner import learned2 as L2  # noqa: E402
from learner import turn_weights as TW  # noqa: E402
from learner import written_bill as WB  # noqa: E402
from learner.logs import LogTail  # noqa: E402
from learner.prices import from_plugin_config, l0_read_cost  # noqa: E402

cm = L2.cm

# PyTorch and the nets (turn_model) load only for a trainer with a network:
# turn_l0_target_rungs 1 has none (l0_prior.py) and never imports them.
torch = None
TM = None


def need_torch() -> tuple:
    """(torch, turn_model), imported on first use."""
    global torch, TM
    if torch is None:
        import torch as _torch
        from learner import turn_model as _tm
        torch, TM = _torch, _tm
    return torch, TM

SETTINGS_KEYS = ("gamma", "n_step", "batch", "steps_per_turn", "min_replay",
                 "lr", "grad_clip", "huber", "tau", "push_every_turns", "clip",
                 "hidden_factored", "hidden_vdn", "layers", "c_set", "seed",
                 "torch_threads")
# The start levels whose finished merges l0_bill_deep adds to L0's bill.
DEEP_LEVELS = (1, 2, 3)


# --------------------------------------------------------------- statistics
class Running:
    """Welford's running mean and variance of a vector."""

    def __init__(self, n: int):
        self.n = 0
        self.mean = [0.0] * n
        self.m2 = [0.0] * n

    def add(self, x: list) -> None:
        self.n += 1
        for i, v in enumerate(x):
            if not math.isfinite(v):
                continue
            d = v - self.mean[i]
            self.mean[i] += d / self.n
            self.m2[i] += d * (v - self.mean[i])

    def std(self) -> list:
        return [math.sqrt(m / self.n) if self.n > 1 else 0.0 for m in self.m2]


def frozen_scaling(stats: Running) -> tuple:
    """(mean, scale): an input that has not varied keeps scale 1."""
    return list(stats.mean), [s if s > 1e-12 else 1.0 for s in stats.std()]


def reward_scale(stats: Running) -> tuple:
    """(jbar, spread) of -J: spread is the standard deviation, else |jbar|,
    else 1, so it is always positive."""
    mean = stats.mean[0]
    std = stats.std()[0]
    return mean, std if std > 0 else (abs(mean) if mean != 0 else 1.0)


def merge_prices(pricer: "L2.HostLogPricer", lo: int, hi: int) -> dict:
    """{start level: [price, S + O]} of the merges (trivial moves and flushes
    left out) that end in the window, each priced as cost model 2 prices it
    in J: beta_w (tau_job + its write interference) + beta_r (its read
    interference), with the exact windows HostLogPricer.price uses."""
    p = pricer.p
    recs = pricer.recs
    fl = recs[pricer.ms]
    floor = (fl["op"], cm._counts(fl, pricer.names))
    i0 = bisect.bisect_right(pricer.job_idx, lo)
    i1 = bisect.bisect_left(pricer.job_idx, hi)
    out = {}
    if i0 >= i1:
        return out
    s0 = bisect.bisect_left(pricer.snap_ops, fl["op"])
    s1 = bisect.bisect_right(pricer.snap_ops, recs[hi]["op"])
    snaps = L2._SnapView(pricer.snaps, pricer.snap_ops, s0, s1)
    for job in pricer.jobs[i0:i1]:
        if job.kind not in ("l0", "deep"):
            continue
        counts, length = cm.window(job, snaps, floor, p.v2.n_win)
        read, write = cm.charge(p.v2, p.q_bar, job, cm.rho_of(p.v2, counts, length))
        price = p.beta_w * (cm.job_price(p.v2, job) + write) + p.beta_r * read
        acc = out.setdefault(int(job.level), [0.0, 0.0])
        acc[0] += price
        acc[1] += job.s + job.o
    return out


# --------------------------------------------------------------- transitions
@dataclass
class Turn:
    """One "turn" line: the state at its boundary and what was chosen there."""
    t: int
    op0: int
    op1: int
    final: bool
    x: list
    masks: list      # acting levels, 4 flags each
    actions: list    # acting levels, action indices (empty when final)
    owed: list
    set: int
    mid_applies: int
    explored: int
    eps: float
    # The L0 prior the plugin logged (turn_prior; J per turn, one value per
    # action, lower better); zeros when it was off.
    prior: list = field(default_factory=lambda: [0.0] * TW.N_ACTIONS)
    # Bytes landed per level over the turn ("inflow"; empty in older logs):
    # merge_charge "rate" charges each level's merges per byte landed there.
    inflow: list = field(default_factory=list)
    # L0's raw read counts over the turn (turn_l0_bill's "l0_read"; None
    # when the plugin logged none).
    l0_read: dict | None = None
    # The tree at the line's boundary: bytes per level not being compacted
    # ("B") and the levels' targets ("C"); None when absent (l0_bill_z).
    B: list | None = None
    C: list | None = None


@dataclass
class Transition:
    t: int           # the turn the action governed (the later line's t)
    x0: list
    m0: list
    a: list
    x1: list
    m1: list
    d0: list
    d1: list
    J: float
    changes: int
    p0: list = field(default_factory=lambda: [0.0] * TW.N_ACTIONS)  # L0 prior at s
    p1: list = field(default_factory=lambda: [0.0] * TW.N_ACTIONS)  # and at s'


def parse_prior(value) -> list:
    """A turn line's "prior": four numbers, or zeros (null or absent)."""
    if isinstance(value, list) and len(value) == TW.N_ACTIONS:
        return [float(v) for v in value]
    return [0.0] * TW.N_ACTIONS


def parse_sizes(value) -> list | None:
    """A turn line's "B" or "C": its numbers, or None (absent, or not all
    numbers)."""
    if isinstance(value, list) and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                       for v in value):
        return [float(v) for v in value]
    return None


def parse_turn(r: dict, names: list, acting: int) -> Turn:
    x = [float(r["x"][n]) for n in names]
    masks = [[bool(v) for v in m] for m in r["masks"][:acting]]
    actions = [TW.ACTIONS.index(a) for a in r.get("action", [])[:acting]]
    return Turn(t=int(r["t"]), op0=int(r["op0"]), op1=int(r["op1"]),
                final=int(r.get("final", 0)) == 1, x=x, masks=masks,
                actions=actions, owed=[float(v) for v in r["owed"]],
                set=int(r.get("set", 0)), mid_applies=int(r.get("mid_applies", 0)),
                explored=int(r.get("explored", -1)), eps=float(r.get("eps", 0)),
                prior=parse_prior(r.get("prior")),
                inflow=[float(v) for v in r.get("inflow", [])],
                l0_read=r["l0_read"] if isinstance(r.get("l0_read"), dict) else None,
                B=parse_sizes(r.get("B")), C=parse_sizes(r.get("C")))



class TurnTrainer:
    def __init__(self, args, settings: dict, plugin_cfg: dict):
        self.args = args
        self.s = settings
        self.arch = plugin_cfg["turn_arch"]
        self.acting = int(plugin_cfg["turn_acting"])
        self.names = TW.feature_names(self.acting)
        # Bootstrapped heads for the deep levels (the plugin's turn_heads; absent
        # 1): each level from 1 on gets heads and fixed random priors scaled by
        # the setting head_prior_scale (required then). Only the level-bills
        # trainer (turn_periods) trains them (level_bills.py).
        self.heads = plugin_cfg.get("turn_heads", 1)
        prior_scale = settings.get("head_prior_scale")
        if type(self.heads) is not int or self.heads < 1:
            raise ValueError(f"turn_heads is a whole number >= 1, not {self.heads!r}")
        if self.heads > 1:
            if plugin_cfg.get("turn_periods") is None:
                raise ValueError("turn_heads above 1 are trained by the level bills: they need turn_periods")
            if (isinstance(prior_scale, bool) or not isinstance(prior_scale, (int, float))
                    or not math.isfinite(prior_scale) or prior_scale < 0):
                raise ValueError(f"turn_heads above 1 need head_prior_scale, a number >= 0, not {prior_scale!r}")
        elif prior_scale is not None:
            raise ValueError("head_prior_scale is a setting of turn_heads above 1")
        self.prior_scale = float(prior_scale or 0.0)
        self.target_rungs = int(plugin_cfg.get("turn_target_rungs", 0)) == 1
        if self.target_rungs and plugin_cfg.get("turn_periods") is None:
            raise ValueError("turn_target_rungs 1 needs turn_periods (the level clock)")
        # L0 on target rungs (turn_l0_target_rungs): its weights hold no net,
        # and the deep levels are either absent or on target rungs too, so
        # the trainer has no network at all (zero_mlp) and loads no PyTorch.
        self.l0_target_rungs = int(plugin_cfg.get("turn_l0_target_rungs", 0)) == 1
        if self.l0_target_rungs and plugin_cfg.get("turn_periods") is None:
            raise ValueError("turn_l0_target_rungs 1 needs turn_periods (the level clock)")
        self.zero_mlp = self.l0_target_rungs and (self.acting == 1 or self.target_rungs)
        if self.l0_target_rungs and not self.zero_mlp:
            raise ValueError("turn_l0_target_rungs 1 needs turn_acting 1, or turn_target_rungs 1")
        self.pricer = L2.HostLogPricer(from_plugin_config(plugin_cfg))
        self.decisions = LogTail(args.decisions)
        self.host = LogTail(args.host_log)
        self.log = open(args.log, "a", encoding="ascii")
        if not self.zero_mlp:
            need_torch()
            torch.manual_seed(int(settings["seed"]))
        self.rng = random.Random(int(settings["seed"]))
        # Moves scored against hold (turn_hold_ref): the plugin reads the
        # exported outputs the same way (controller/turn.h TurnScores).
        self.hold_ref = int(plugin_cfg.get("turn_hold_ref", 0)) == 1
        if self.zero_mlp:
            self.model = self.target = self.opt = None
        else:
            self.model = TM.make(self.arch, self.acting, int(settings["hidden_factored"]),
                                 int(settings["hidden_vdn"]), int(settings["layers"]),
                                 hold_ref=self.hold_ref, heads=self.heads,
                                 prior_scale=self.prior_scale)
            self.target = copy.deepcopy(self.model)
            for param in self.target.parameters():
                param.requires_grad_(False)
            self.opt = torch.optim.Adam(self.model.parameters(), lr=float(settings["lr"]))
        self.gamma = float(settings["gamma"])
        self.c_set = float(settings["c_set"])
        # Reward options (optional keys; defaults = the reward as before).
        # shaping 0 drops the owed-work shaping term. merge_charge "rate"
        # charges merges as the L0 prior does, per byte as data lands: each
        # level's merges cost its last rate_turns turns' merge price per byte
        # landed there, times the bytes landed this turn ("done": as each
        # merge finishes, the evaluator's J).
        self.shaping = int(settings.get("shaping", 1)) == 1
        self.merge_charge = str(settings.get("merge_charge", "done"))
        if self.merge_charge not in ("done", "rate"):
            raise ValueError(f"merge_charge is done or rate, not {self.merge_charge!r}")
        self.rate_turns = int(settings.get("rate_turns", 32))
        if self.rate_turns < 1:
            raise ValueError("rate_turns must be >= 1")
        self.rate_hist = []          # (merge price per level, inflow per level), last rate_turns
        # The L0 bill (plugin config turn_l0_bill; absent in older configs: 0):
        # the reward's J is L0's own bill (l0_bill). L0 alone: deeper levels'
        # bills are not built. Each merge is charged whole as it finishes,
        # so merge_charge does not apply ("rate" would contradict it), and
        # there is no owed-work shaping. With turn_prior 1 too, the prior
        # (J per turn) forecasts this same L0 bill's change per move.
        self.l0_bill = int(plugin_cfg.get("turn_l0_bill", 0)) == 1
        if self.l0_bill:
            if self.acting != 1:
                raise ValueError(f"turn_l0_bill 1 is L0's bill alone: it needs turn_acting 1, "
                                 f"not {self.acting}")
            if self.merge_charge == "rate":
                raise ValueError(f"turn_l0_bill 1 charges each L0 merge whole as it finishes; "
                                 f"merge_charge {self.merge_charge!r} contradicts it")
            self.shaping = False
        # The deep steps charged when written (written_bill.py), added to the
        # L0 bill: optional keys l0_bill_written (0) and written_turns (32).
        self.written = None
        if int(settings.get("l0_bill_written", 0)) == 1:
            if not self.l0_bill:
                raise ValueError("l0_bill_written 1 adds to L0's bill: it needs turn_l0_bill 1")
            self.written = WB.WrittenCells(int(settings.get("written_turns", 32)))
        # The merges below L1 as paid, added to the L0 bill: optional key
        # l0_bill_deep (0 or 1, absent 0).
        deep = settings.get("l0_bill_deep", 0)
        if type(deep) is not int or deep not in (0, 1):
            raise ValueError(f"l0_bill_deep is 0 or 1, not {deep!r}")
        self.deep_bill = deep == 1
        if self.deep_bill:
            if not self.l0_bill:
                raise ValueError("l0_bill_deep 1 adds to L0's bill: it needs turn_l0_bill 1")
            if self.written is not None:
                raise ValueError("l0_bill_deep 1 and l0_bill_written 1 charge the same deep merges twice")
        # Bill Z, the merges below L1 as paid plus the debt ledgers' change
        # (debt_bill.py), added to the L0 bill: optional key l0_bill_z (0 or
        # 1, absent 0); one DebtLedger per run.
        z = settings.get("l0_bill_z", 0)
        if type(z) is not int or z not in (0, 1):
            raise ValueError(f"l0_bill_z is 0 or 1, not {z!r}")
        # Option 1: L0's bytes left out of the ledgers; optional key
        # l0_bill_z_carry (0 or 1, absent 1 = L0's bytes carried into L1's).
        carry = settings.get("l0_bill_z_carry", 1)
        if type(carry) is not int or carry not in (0, 1):
            raise ValueError(f"l0_bill_z_carry is 0 or 1, not {carry!r}")
        if carry == 0 and z != 1:
            raise ValueError("l0_bill_z_carry 0 changes bill Z's ledgers: it needs l0_bill_z 1")
        # No ledger for the merges out of L3; optional key l0_bill_z_l3 (0 or 1,
        # absent 1 = the three ledgers as built).
        l3 = settings.get("l0_bill_z_l3", 1)
        if type(l3) is not int or l3 not in (0, 1):
            raise ValueError(f"l0_bill_z_l3 is 0 or 1, not {l3!r}")
        if l3 == 0 and z != 1:
            raise ValueError("l0_bill_z_l3 0 changes bill Z's ledgers: it needs l0_bill_z 1")
        self.debt = None
        if z == 1:
            if not self.l0_bill:
                raise ValueError("l0_bill_z 1 adds to L0's bill: it needs turn_l0_bill 1")
            if self.written is not None:
                raise ValueError("l0_bill_z 1 and l0_bill_written 1 charge the same deep merges twice")
            if self.deep_bill:
                raise ValueError("l0_bill_z 1 already holds l0_bill_deep's merges out of L1-L3: "
                                 "set l0_bill_deep 0")
            self.debt = DB.DebtLedger(carry_l0=carry == 1, l3=l3 == 1)
        self.sizes = None           # bill Z's level sizes (DB.TreeSizes), from the first line
        self.sizes_from = None       # the first line's boundary op: the sizes' start
        self.sizes_upto = None       # the host-log record the sizes have reached
        n = len(self.names)
        self.x_stats = Running(n)
        self.j_stats = Running(1)
        self.merge = {}              # level -> [price, bytes] over the run
        self.mean, self.scale = [0.0] * n, [1.0] * n
        self.jbar, self.spread = 0.0, 1.0
        self.p = []                  # per level, frozen with the rest
        self.pending = []            # turn lines waiting for the host log
        self.prev = None             # the last turn line taken in
        self.replay = []
        self.version = 0
        self.stop_seen = False
        self.started = False
        self.lines = self.priced = self.dropped = self.steps = 0
        self.preq = []

    def emit(self, record: dict) -> None:
        self.log.write(json.dumps(record, separators=(",", ":")) + "\n")
        self.log.flush()

    # ------------------------------------------------------------- reading
    def ingest(self) -> None:
        for r in self.host.read():
            self.pricer.add(r)
        for r in self.decisions.read():
            t = r.get("type")
            if t == "turn_start":
                if list(r.get("features", [])) != self.names:
                    raise SystemExit("the plugin's turn inputs differ from the trainer's")
                if r.get("arch") != self.arch or int(r.get("acting", -1)) != self.acting:
                    raise SystemExit("the plugin's arch or acting levels differ")
                if (int(r.get("hold_ref", 0)) == 1) != self.hold_ref:
                    raise SystemExit("the plugin's turn_hold_ref differs from the trainer's")
                if int(r.get("heads", 1)) != self.heads:
                    raise SystemExit("the plugin's turn_heads differs from the trainer's")
                if (int(r.get("target_rungs", 0)) == 1) != self.target_rungs:
                    raise SystemExit("the plugin's turn_target_rungs differs from the trainer's")
                if (int(r.get("l0_target_rungs", 0)) == 1) != self.l0_target_rungs:
                    raise SystemExit("the plugin's turn_l0_target_rungs differs from the trainer's")
                self.on_turn_start(r)
                self.started = True
            elif t == "turn":
                self.pending.append(parse_turn(r, self.names, self.acting))
                self.on_turn_record(r)
                self.lines += 1
            elif t == "stop":
                self.stop_seen = True

    def on_turn_start(self, record: dict) -> None:
        """The "turn_start" line's raw record, for a subclass that needs it
        (level_bills.py: L0's native trigger k_cfg). Nothing here."""

    def on_turn_record(self, record: dict) -> None:
        """A "turn" line's raw record as it is read, for a subclass that
        needs more of it than the Turn keeps (level_bills.py: the read
        counts per level and the level clock's flags). Nothing here."""

    def take_pending(self) -> list:
        """The turn lines whose turn the host log can price now, in order;
        a line it never will (past the drain, or the run ended) is dropped
        and breaks the chain of transitions."""
        new = []
        while self.pending:
            line = self.pending[0]
            if self.prev is None:          # the first line closes turn 0 (native)
                self.prev = self.pending.pop(0)
                self.observe(self.prev.x)
                if self.debt is not None:  # bill Z's starting tree, never booked
                    self.start_tree(self.prev)
                continue
            if line.op1 <= line.op0:
                self.dropped += 1
                self.prev = self.pending.pop(0)
                continue
            b = self.pricer.bounds(line.op0, line.op1)
            if b is None:
                past_drain = (self.pricer.ds is not None and
                              line.op1 > self.pricer.recs[self.pricer.ds]["op"])
                # After the plugin's stop, the host log has its drain (or,
                # with no measured phase at all, never prices anything).
                if past_drain or (self.stop_seen and (self.pricer.ds is not None or
                                                      self.pricer.ms is None)):
                    self.dropped += 1
                    self.prev = self.pending.pop(0)
                    continue
                break
            self.before_price(b, line)
            price = self.pricer.price(*b)
            merges = merge_prices(self.pricer, *b)
            for level, (cost, nbytes) in merges.items():
                acc = self.merge.setdefault(level, [0.0, 0.0])
                acc[0] += cost
                acc[1] += nbytes
            new.append((self.prev, line, dict(price, merges=merges, bounds=b)))
            self.prev = self.pending.pop(0)
        return new

    def before_price(self, bounds: tuple, line) -> None:
        """Called before each turn's window is priced (online prices update
        the pricer here); nothing by default."""

    def observe(self, x: list) -> None:
        self.x_stats.add(x)

    # ------------------------------------------------------------- reward
    def phi(self, d: list) -> float:
        return -sum(p * v for p, v in zip(self.p, d))

    def reward(self, tr: Transition) -> float:
        cost = (-tr.J - self.c_set * tr.changes - self.jbar) / self.spread
        if not self.shaping:
            return cost
        return cost + (self.gamma * self.phi(tr.d1) - self.phi(tr.d0)) / self.spread

    def charged_j(self, line: Turn, price: dict) -> float:
        """The J the reward uses. "done": the evaluator's J. "rate": J with
        the merges that finished in the turn replaced by, per level, the last
        rate_turns turns' merge price per byte landed there times the bytes
        landed this turn (a level with no landed bytes in that window keeps
        its own merges' price); causal: this turn is added afterwards."""
        J = float(price["J"])
        if self.merge_charge != "rate" or not line.inflow:
            return J
        merges = price.get("merges", {})
        done = sum(v[0] for v in merges.values())
        levels = set(merges) | set(range(len(line.inflow)))
        charge = 0.0
        for lv in levels:
            cost = sum(h[0].get(lv, 0.0) for h in self.rate_hist)
            landed = sum(h[1][lv] for h in self.rate_hist if lv < len(h[1]))
            now = line.inflow[lv] if lv < len(line.inflow) else 0.0
            charge += cost / landed * now if landed > 0 else merges.get(lv, [0.0])[0]
        self.rate_hist.append(({lv: v[0] for lv, v in merges.items()}, list(line.inflow)))
        del self.rate_hist[:-self.rate_turns]
        return J - done + charge

    def l0_bill_parts(self, line: Turn, price: dict) -> tuple:
        """(read part, merge part) of L0's bill over the turn `line` closes,
        in J: beta_r times L0's read counts of the turn at cost model 2's
        base prices (L0's slice of C_R's quiet reads), and the L0 merges that
        finished in the turn, each at its whole price (merge_prices: beta_w
        (job price + write interference) + beta_r read interference)."""
        if line.l0_read is None:
            raise SystemExit(f"turn {line.t} has no l0_read: the plugin ran without turn_l0_bill")
        p = self.pricer.p
        read = p.beta_r * l0_read_cost(p.v2.base, line.l0_read)
        merge = float(price.get("merges", {}).get(0, [0.0, 0.0])[0])
        return read, merge

    def deep_merges(self, price: dict) -> list:
        """[L1, L2, L3]: the merges out of each that finished in the turn, each
        at its whole price, as L0's own in l0_bill_parts (l0_bill_deep)."""
        merges = price.get("merges", {})
        return [float(merges.get(lv, [0.0, 0.0])[0]) for lv in DEEP_LEVELS]

    def start_tree(self, line: Turn) -> None:
        """Bill Z's start (l0_bill_z): the first line's "B" and "C" start the
        ledgers and the rebuilt sizes, at the line's boundary."""
        if line.B is None or line.C is None:
            raise SystemExit(f"turn {line.t} has no B and C: bill Z (l0_bill_z 1) starts from the tree")
        self.debt.start(line.B, line.C)
        self.sizes = DB.TreeSizes(line.B)
        self.sizes_from = line.op1

    def boundary(self, op: int) -> int:
        """The host-log record at which a turn starting at `op` begins, by
        HostLogPricer.bounds' rule for lo: the measure_start stamp when op is
        at or before it, else the first snap after op (the record that
        closes the turn ending at op)."""
        pr = self.pricer
        if op <= pr.recs[pr.ms]["op"]:
            return pr.ms
        k = bisect.bisect_right(pr.snap_ops, op)
        return pr.snap_idx[k] if k < len(pr.snap_idx) else len(pr.recs)

    def debt_change(self, line: Turn, price: dict) -> list:
        """[dD_1, dD_2, dD_3] of the turn `line` closes (debt_bill.py). The
        sizes take every flush and finished job the pricer indexes from the
        last record they reached (at the first priced turn: the first line's
        boundary) up to the turn's end, so a dropped line's jobs are taken
        too; the targets are the line's "C". Per start level 0..3 the merges
        that finished in the turn: their whole price (merge_prices), the
        bytes they took out of the level (written_bill.turn_row's, moves
        without rewriting included) and the bytes fed into them
        (merge_prices': source + overlap, moves left out). Called once per
        priced turn, in order."""
        lo, hi = price["bounds"]
        merges = price.get("merges", {})
        pr = self.pricer
        if line.C is None:
            raise SystemExit(f"turn {line.t} has no C: bill Z (l0_bill_z 1) needs the levels' targets")
        if self.sizes_upto is None:
            self.sizes_upto = self.boundary(self.sizes_from)
        self.sizes.apply(*DB.finished(pr.recs, pr.job_idx, self.sizes_upto, hi))
        self.sizes_upto = max(self.sizes_upto, hi)
        moved = WB.turn_row(pr.recs, pr.job_idx, lo, hi, merges, 0.0).src
        paid = [float(merges.get(i, [0.0, 0.0])[0]) for i in range(DB.STEPS)]
        fed = [float(merges.get(i, [0.0, 0.0])[1]) for i in range(DB.STEPS)]
        return self.debt.add(self.sizes.sizes, line.C, paid, moved, fed)

    def tree_record(self) -> list:
        """The rebuilt sizes of L0..L4 (bytes; a missing level 0), for the
        "turn" line's "tree"."""
        return (list(self.sizes.sizes) + [0.0] * DB.TREE_LEVELS)[:DB.TREE_LEVELS]

    def written_cells(self, line: Turn, price: dict) -> list:
        """[cell_0 .. cell_3] of the turn `line` closes (written_bill.py): each
        merge step charged for the bytes written in the turn. "No room" at a
        level = the line's owed work there is above 0."""
        lo, hi = price["bounds"]
        pr = self.pricer
        puts = (cm._counts(pr.recs[hi], pr.names)["put"] -
                cm._counts(pr.recs[lo], pr.names)["put"])
        row = WB.turn_row(pr.recs, pr.job_idx, lo, hi, price.get("merges", {}), puts)
        return self.written.add(row, [v > 0 for v in line.owed])

    def freeze(self) -> None:
        """The scaling, the reward's centre and spread, and the merge prices
        used from here to the next push."""
        self.mean, self.scale = frozen_scaling(self.x_stats)
        if self.j_stats.n:
            self.jbar, self.spread = reward_scale(self.j_stats)
        pooled = [sum(v[0] for v in self.merge.values()),
                  sum(v[1] for v in self.merge.values())]
        fallback = pooled[0] / pooled[1] if pooled[1] > 0 else 0.0
        n_levels = len(self.replay[-1].d1) if self.replay else len(self.p)
        self.p = [(self.merge[i][0] / self.merge[i][1])
                  if i in self.merge and self.merge[i][1] > 0 else fallback
                  for i in range(n_levels)]

    # ------------------------------------------------------------- tensors
    def tensors(self, xs: list) -> torch.Tensor:
        x = torch.tensor(xs, dtype=torch.float64)
        mean = torch.tensor(self.mean, dtype=torch.float64)
        scale = torch.tensor(self.scale, dtype=torch.float64)
        return TM.scale_inputs(x, mean, scale, float(self.s["clip"]))

    @staticmethod
    def masks(ms: list) -> torch.Tensor:
        return torch.tensor(ms, dtype=torch.bool)

    def prior_q(self, ps: list) -> torch.Tensor:
        """The L0 prior in the reward's units [B, acting, 4]: the plugin's
        values (J per turn) over the frozen spread, as the plugin divides by
        its weights' spread; 0 at every other level. Q = net - prior: the net
        learns the correction (zeros when the prior was off)."""
        out = torch.zeros(len(ps), self.acting, TM.N_ACTIONS, dtype=torch.float64)
        out[:, 0, :] = torch.tensor(ps, dtype=torch.float64) / self.spread
        return out

    def bootstrap(self, xs: torch.Tensor, ms: torch.Tensor,
                  pq: torch.Tensor | None = None) -> torch.Tensor:
        """Q_target(s', a*) with a* the online net's greedy allowed choice,
        both less the L0 prior at s' (pq)."""
        with torch.no_grad():
            a_star = TM.greedy(self.model, xs, ms, pq)
            return TM.joint_prior(self.target, xs, a_star, ms, pq)

    def td_error(self, tr: Transition) -> float:
        x0, x1 = self.tensors([tr.x0]), self.tensors([tr.x1])
        with torch.no_grad():
            q = TM.joint_prior(self.model, x0, torch.tensor([tr.a]), self.masks([tr.m0]),
                               self.prior_q([tr.p0]))
        y = self.reward(tr) + self.gamma * float(
            self.bootstrap(x1, self.masks([tr.m1]), self.prior_q([tr.p1]))[0])
        return y - float(q[0])

    # ------------------------------------------------------------- learning
    def eligible(self, final: bool) -> list:
        """Replay indices with n_step contiguous transitions ahead (fewer at
        the run's end), and how many."""
        n_step = int(self.s["n_step"])
        out = []
        for i in range(len(self.replay)):
            n = 1
            while (n < n_step and i + n < len(self.replay) and
                   self.replay[i + n].t == self.replay[i].t + n):
                n += 1
            if n == n_step or final or i + n < len(self.replay):
                out.append((i, n))
        return out

    def train_step(self, eligible: list) -> dict:
        batch = [eligible[self.rng.randrange(len(eligible))]
                 for _ in range(int(self.s["batch"]))]
        g = self.gamma
        returns, boot_x, boot_m, boot_p, gammas = [], [], [], [], []
        for i, n in batch:
            returns.append(sum(g ** k * self.reward(self.replay[i + k]) for k in range(n)))
            last = self.replay[i + n - 1]
            boot_x.append(last.x1)
            boot_m.append(last.m1)
            boot_p.append(last.p1)
            gammas.append(g ** n)
        first = [self.replay[i] for i, _ in batch]
        x0 = self.tensors([tr.x0 for tr in first])
        a = torch.tensor([tr.a for tr in first], dtype=torch.long)
        m0 = self.masks([tr.m0 for tr in first])
        y = (torch.tensor(returns, dtype=torch.float64) +
             torch.tensor(gammas, dtype=torch.float64) *
             self.bootstrap(self.tensors(boot_x), self.masks(boot_m), self.prior_q(boot_p)))
        q = TM.joint_prior(self.model, x0, a, m0, self.prior_q([tr.p0 for tr in first]))
        loss = torch.nn.functional.huber_loss(q, y, delta=float(self.s["huber"]))
        self.opt.zero_grad()
        loss.backward()
        norm = torch.nn.utils.clip_grad_norm_(self.model.parameters(),
                                              float(self.s["grad_clip"]))
        self.opt.step()
        tau = float(self.s["tau"])
        with torch.no_grad():
            for pt, po in zip(self.target.parameters(), self.model.parameters()):
                pt.mul_(1 - tau).add_(po, alpha=tau)
        self.steps += 1
        return {"loss": loss.item(), "q": q.detach().mean().item(), "y": y.mean().item(),
                "grad_norm": float(norm)}

    def push(self) -> None:
        self.version += 1
        weights = TM.export(self.model, self.version, self.mean, self.scale,
                            float(self.s["clip"]), spread=self.spread)
        TW.write_atomic(weights, self.args.weights)
        # Every version, for the check of the plugin's scores (37's ARCH-6).
        archive = getattr(self.args, "archive", None)
        if archive:
            Path(archive).mkdir(parents=True, exist_ok=True)
            TW.write_atomic(weights, str(Path(archive) / f"turn.v{self.version}.bin"))
        self.emit({"type": "push", "version": self.version, "transitions": len(self.replay),
                   "jbar": self.jbar, "spread": self.spread, "p": self.p})

    def learn(self, prev: Turn, line: Turn, price: dict) -> None:
        bill = self.l0_bill_parts(line, price) if self.l0_bill else None
        J = sum(bill) if bill is not None else self.charged_j(line, price)
        cells = self.written_cells(line, price) if self.written is not None else None
        if cells is not None:
            J += sum(cells[k] for k in WB.DEEP)
        deep = self.deep_merges(price) if self.deep_bill or self.debt is not None else None
        if deep is not None:
            J += sum(deep)
        debt = self.debt_change(line, price) if self.debt is not None else None
        if debt is not None:
            J += sum(debt)
        tr = Transition(t=line.t, x0=prev.x, m0=prev.masks, a=prev.actions,
                        x1=line.x, m1=line.masks, d0=prev.owed, d1=line.owed,
                        J=J, changes=prev.set + line.mid_applies,
                        p0=prev.prior, p1=line.prior)
        self.priced += 1
        if len(tr.a) != self.acting:     # the earlier line chose nothing
            return
        td = self.td_error(tr)
        record = {"type": "turn", "t": line.t, "op0": line.op0, "op1": line.op1,
                  "ops": price["ops"], "secs": price["secs"], "J": price["J"], "J_reward": J,
                  "C_W": price["C_W"], "C_R": price["C_R"], "C_S": price["C_S"],
                  "jobs": price["jobs"], "changes": tr.changes,
                  "phi0": self.phi(tr.d0), "phi1": self.phi(tr.d1),
                  "r": self.reward(tr), "td": td, "actions": tr.a,
                  "explored": prev.explored, "eps": prev.eps, "final": int(line.final)}
        if bill is not None:
            record.update(bill_read=bill[0], bill_merge=bill[1])
        if cells is not None:
            record.update(bill_written=sum(cells[k] for k in WB.DEEP), bill_cells=cells)
        if deep is not None:
            record.update(bill_deep=sum(deep), bill_deep_levels=deep)
        if debt is not None:
            record.update(bill_debt=sum(debt), bill_debt_levels=debt, debt=list(self.debt.balances),
                          tree=self.tree_record())
            if not self.debt.carry_l0:
                record["debt_carry"] = 0
            if not self.debt.l3:
                record["debt_l3"] = 0
        self.emit(record)
        if math.isfinite(td):
            self.preq.append(td)
        self.replay.append(tr)
        self.observe(tr.x1)
        self.j_stats.add([-tr.J])
        if len(self.replay) % int(self.s["push_every_turns"]) == 0:
            self.freeze()
            self.push()
        if len(self.replay) >= int(self.s["min_replay"]):
            eligible = self.eligible(final=False)
            if eligible:
                for _ in range(int(self.s["steps_per_turn"])):
                    r = self.train_step(eligible)
                self.emit({"type": "train", "t": line.t, "n": len(self.replay),
                           "steps": self.steps, **r})

    def step(self) -> None:
        self.ingest()
        for prev, line, price in self.take_pending():
            self.learn(prev, line, price)

    def done(self) -> bool:
        return self.stop_seen and not self.pending

    def finish(self, why: str) -> int:
        recent = self.preq[-50:]
        rms = math.sqrt(sum(e * e for e in recent) / len(recent)) if recent else math.nan
        self.emit({"type": "stop", "why": why, "lines": self.lines, "priced": self.priced,
                   "dropped": self.dropped, "transitions": len(self.replay),
                   "steps": self.steps, "version": self.version})
        summary = {"arch": self.arch, "lines": self.lines, "priced": self.priced,
                   "dropped": self.dropped, "transitions": len(self.replay),
                   "steps": self.steps, "weights_version": self.version,
                   "preq_rms_last50": rms, "why": why}
        Path(self.args.summary).write_text(json.dumps(summary, indent=1) + "\n")
        self.log.close()
        return 0


def load_settings(path: str) -> dict:
    raw = json.loads(Path(path).read_text())
    s = raw.get("trainer", raw)
    missing = [k for k in SETTINGS_KEYS if k not in s]
    if missing:
        raise ValueError(f"turn trainer settings lack {missing}")
    return s


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for name in ("plugin-config", "decisions", "host-log", "weights", "settings",
                 "log", "summary"):
        ap.add_argument(f"--{name}", required=True)
    ap.add_argument("--archive", help="a folder for every pushed version")
    ap.add_argument("--poll-s", type=float, default=0.25)
    ap.add_argument("--max-idle-s", type=float, default=600.0,
                    help="give up after this long with no new line and no stop")
    args = ap.parse_args(argv)
    settings = load_settings(args.settings)
    plugin_cfg = json.loads(Path(args.plugin_config).read_text())
    if int(plugin_cfg.get("turn_l0_target_rungs", 0)) == 1:
        # No network: BLAS gets the controller's thread budget before NumPy
        # loads (level_bills imports it), and PyTorch never loads.
        for var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                    "NUMEXPR_NUM_THREADS"):
            os.environ.setdefault(var, str(int(settings["torch_threads"])))
    else:
        need_torch()
        torch.set_num_threads(int(settings["torch_threads"]))
    if plugin_cfg.get("mode") != "turn":
        raise SystemExit("turn_trainer needs a turn plugin config")
    if plugin_cfg.get("turn_periods") is not None:
        # The level clock is on: one learner and one bill per level.
        from learner.level_bills import LevelBillsTrainer
        tr = LevelBillsTrainer(args, settings, plugin_cfg)
    else:
        tr = TurnTrainer(args, settings, plugin_cfg)
    stopping = {"why": None}

    def stop(signum, frame):  # noqa: ARG001
        stopping["why"] = f"signal {signum}"

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    idle_since = time.monotonic()
    while stopping["why"] is None:
        before = (tr.decisions.offset, tr.host.offset)
        tr.step()
        if tr.done():
            return tr.finish("plugin stop")
        if (tr.decisions.offset, tr.host.offset) != before:
            idle_since = time.monotonic()
        elif time.monotonic() - idle_since > args.max_idle_s:
            return tr.finish("idle")
        time.sleep(args.poll_s)
    return tr.finish(stopping["why"])


if __name__ == "__main__":
    sys.exit(main())
