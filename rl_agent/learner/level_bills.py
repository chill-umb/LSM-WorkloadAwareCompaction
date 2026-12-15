#!/usr/bin/env python3
"""Independent learners with one bill per level, for a turn run whose plugin
has the level clock (controller/config.h turn_periods; the plan is
docs/INDEPENDENT_LEARNERS_PLAN.md sections 4 and 5).

Each acting level has its own network (the VDN arm's), its own replay, its
own reward centre and spread, its own optimiser and target: a level's loss
moves only its own network.

* L0 (period 1) learns once per turn from L0's own bill, as turn_l0_bill
  does: beta_r times L0's read counts of the turn at cost model 2's base
  prices plus every L0 merge that finished in the turn, whole. The counts
  come from the turn line's "level_reads" block (level_reads 1), so
  turn_l0_bill stays 0.
* A slow level j (period above 1) learns once per hold: the state and its
  action at a decision line d, the bill over the turns d+1 .. d' of the hold
  (d' its next decision line), the state at d'. The bill is the plan's
  three-part bill with the merge parts booked as owed work, bytes counted
  when written (sf_bill):
      B_j = A_{j-1} + A_j + R_j + H_j + H_{j+1}
  Its return runs over slow_n_step holds (1, or 2 to judge a move over two
  holds), discounted by gamma^period per hold.

Trainer settings (optional): slow_n_step 1, slow_batch 16,
slow_steps_per_turn 1, slow_min_replay 4, slow_gamma (the slow levels' discount
per turn, in (0, 1); absent: gamma, as before; a hold is discounted by
slow_gamma^period). L0 keeps gamma.

Telemetry lines in --log, beside the turn trainer's: "hold" (one slow level's
priced hold, with the bill's parts) and "train_level" (one slow level's
gradient step).

With the trainer settings' level_bill2 1 (absent or 0: everything above, as
before) the bills change:
* L0 learns from bill N, as turn_trainer.py's l0_bill_z 1 with
  l0_bill_z_l3 0 builds it (turn_l0_bill 1 there): L0's reads (its counts
  from the turn line's "level_reads" block, the very counts the plugin's
  "l0_read" would carry) and the merges out of L0, the merges out of L1-L3
  as paid, and the change of the debt ledgers E_1, E_2 (debt_bill.py, L0's
  bytes carried, no L3 ledger). The plugin config keeps turn_l0_bill 0 (the
  block would repeat level_reads' L0 entries; the plugin logs it only).
  The "turn" lines carry bill N's fields as turn_trainer writes them
  (bill_read, bill_merge, bill_deep, bill_deep_levels, bill_debt,
  bill_debt_levels, debt, tree, debt_l3 0) and "l0_bill": "N".
* Each slow level j (period above 1; j >= 2) is paid design 2's bill
  (level_bill2.py), summed over the turns of its hold; level_bill2_variant
  picks which parts ("f", the default: R + M + dD + F; "d" R + M; "e"
  R + M + dD; "g" f with L_j's reads priced at target). The targets in force
  during a turn are the line's "C" times the "applied_m" of the line that
  opened the turn. Every priced turn adds a "bill2_tree" line (the rebuilt
  sizes, the targets, the merges' flows and the prices of the day) and one
  "bill2" line per slow level (every part, the ledgers' amounts and
  balances, the re-base at a target change, the fill charge); "hold" lines
  carry the hold's summed parts R, Rg, M, dD, F and its bill.

With the trainer settings' level_bill3 1 (absent or 0: everything above, as
before; not with level_bill2 1) L0 is paid bill N as with level_bill2 1, and
every level j >= 1 whose period is 1 learns: it decides every turn as L0
does and learns from one example per turn (a "hold" of one turn: the state
and its action at a line, the turn's bill, the state at the next line),
paid design 3 repaired (level_bill3.py, Bill3r: R + M + dA1 + dA2 + dA4, the
copies formula, Y = 32). Levels with period 0 never decide. A level with a
period above 1 (2026-11-21, batch lb8) decides at its clock turns and learns
once per hold as a slow level does: Bill3r is still computed every turn, the
hold is paid its sum over the hold's turns, and the return runs over
slow_n_step holds discounted by gamma^period. The decided size C_j* of the turn a line closes is the line's
"C" times its "rung_m" (the rung chosen at the line before or earlier); the
targets in force are design 2's. Every priced turn adds a "bill3_tree" line
(the rebuilt sizes, the targets, the decided sizes, the merges' flows, the
reads, the hidden-step means and the price vectors mixed, merge, push, the
"full" flags and n) and one "bill3" line per learning level (every part,
account, price and input of the bill). With level_bill3_out_floor 1 (only
with level_bill3 1; absent or 0: as before) the read account's spread term
divides by max(out, f) instead of out (level_bill3.py, batch lb4). With
level_bill3_a4 "st" (only with level_bill3 1, not with the floor; absent or
"copies": as before) the read account is the steal / trap form
(level_bill3.py ST_A, batch lb5); it reads each turn's filter hits and seeks.
With level_bill3_a4 "none" (only with level_bill3 1, not with the floor) there is no read account: A4 is 0 on
every turn and the hidden scan steps are paid as they arrive, in R (2026-11-21).
Three more settings of level_bill3 1 (level_bill3.py, after lb5's cause study; each absent: as before):
level_bill3_st_trap w (a number >= 0, only with level_bill3_a4 "st": the trap part's weight, 0 = no credit for a
raise), level_bill3_owed "capped" (the ledgers and the room never count a size above a level's normal x1 target, the
line's "C"; "decided" or absent: as before), level_bill3_probe 1 (only with level_bill3_a4 "st": the probe account A5
at the plugin config's price of one filter probe, beta_r c_f; 0 or absent: none) and level_bill3_a3 1 (the merge account A3; 0 or absent: none). With any of
them the bill3 lines carry the option's keys and bill3_tree the normal targets "Cn".
level_bill3_pay (only with level_bill3 1; 2026-11-21, batch lb9) picks what a level's hold is paid, the reward's bill;
the bill3 lines and every account are computed and logged as before:
  "bill"  (or absent) Bill3r, as before.
  "plain" the level's own R + M: the reads and the merges of its own scope as they were paid, no account.
  "wide"  L1's R + M for every level (the reads of L1 .. L_n and the merges out of L0 .. L_(n-1)): every deep level
          is paid the same money. L1 must be a learning level.
With "plain" or "wide" a "hold" line carries "pay", its "bill" is the paid amount and "bill3r" the Bill3r sum.

l0_deep_baseline_turns tau (an integer >= 1, only with level_bill2 1 or level_bill3 1; absent: as before;
2026-12-02, after the K-dip replay): L0's bill N less the trailing baseline of its deep part. The deep part D_t is
every part of bill N below L0 (the merges out of L1-L3 as paid plus the debt ledgers' change); L0 is charged
read + merge + D_t - b, where b is the mean of D over the earlier L0 turns, a plain mean for the first tau of them and
then an exponential mean of weight 1/tau (b = 0 on the first). L0's choices move the deep work within a few turns; a
slow rise or fall over tens of turns (a deep level draining to a lowered target, the run's phase) is not L0's doing.
The turn line carries "deep_baseline", b: J_reward = bill_read + bill_merge + bill_deep + bill_debt - deep_baseline.

Bootstrapped heads (the plugin config's turn_heads H above 1, with the setting head_prior_scale;
docs/BOOTSTRAPPED_HEADS.md): every level from 1 on has H heads on one body (turn_model.VdnNet). Each stored hold
gets one coin per head (BOOT_P, from a stream of its own seeded from "seed", so the batches' draws are unchanged),
and head k learns only from the holds whose coin k came up: a slow step's batch is drawn as before, each head's
double-DQN target is its own (its online head picks a*, its target head values it), and the loss is the Huber
loss over the (hold, head) pairs whose coin is 1. L0 is unchanged. The "hold" lines carry "boot" (the coins) and
the "levels" line "heads" and "head_prior_scale"."""

from __future__ import annotations

import bisect
import math
import random
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from learner import debt_bill as DB
from learner import deep_prior as DP
from learner import learned2 as L2
from learner import live_read_model as LRM
from learner import read_model as RM
from learner import level_bill2 as LB2
from learner import level_bill3 as LB3
from learner import turn_ledger as TL
from learner import l0_prior as L0P
from learner import turn_weights as TW
from learner.prices import l0_read_cost
from learner.turn_trainer import (Running, Transition, TurnTrainer, frozen_scaling, need_torch,
                                  reward_scale)

cm = L2.cm
# Loaded by LevelBillsTrainer unless it has no network (turn_l0_target_rungs).
torch = None
TM = None
# L0 on target rungs (turn_l0_target_rungs 1, l0_prior.py): the trainer's
# keys, (default, kind, check, what the check says), each refused otherwise.
L0_TS_KEYS = {
    "l0_prior_half_life": (16.0, float, lambda v: v > 0, "> 0"),
    "l0_prior_cap": (3.0, float, lambda v: v >= 0, ">= 0"),
    "l0_hold_turns": (8, int, lambda v: v >= 1, ">= 1"),
    "l0_refresh_turns": (16, int, lambda v: v >= 1, ">= 1"),
    "l0_warmup_turns": (16, int, lambda v: v >= 0, ">= 0"),
    "l0_ts_scale": (0.25, float, lambda v: v >= 0, ">= 0"),
    "l0_ts_slope_prec": (1.0, float, lambda v: v > 0, "> 0"),
    "l0_ts_obs_std": (1.0, float, lambda v: v > 0, "> 0"),
    "l0_ts_eff_turns": (16.0, float, lambda v: v > 0, "> 0"),
    "l0_ts_decay_turns": (48.0, float, lambda v: v > 0, "> 0"),
    "l0_ts_require_signal": (1, int, lambda v: v in (0, 1), "0 or 1"),
    "l0_res_stay_only": (1, int, lambda v: v in (0, 1), "0 or 1"),
}


# Added after 93b876d: reach the returned dict (and the `levels` record) only
# when not at their default, so a legacy kit's log is unchanged.
L0_NEW_DEFAULTS = {"l0_prior_cap_anchor": "zero", "l0_ts_huber_delta": 0.0}


def l0_ts_settings(settings: dict, on: bool) -> dict:
    """The L0 learner's settings with their defaults, checked (ValueError);
    any of them without turn_l0_target_rungs 1 is refused."""
    if not on:
        stray = sorted(k for k in (*L0_TS_KEYS, *L0_NEW_DEFAULTS) if k in settings)
        if stray:
            raise ValueError(f"{stray} require turn_l0_target_rungs 1")
        return {}
    out = {}
    for key, (default, kind, ok, what) in L0_TS_KEYS.items():
        v = settings.get(key, default)
        good = not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
        if good and kind is int:
            good = float(v).is_integer()
        if not good or not ok(kind(v)):
            raise ValueError(f"{key} is a finite {'integer' if kind is int else 'number'} {what}, not {v!r}")
        out[key] = kind(v)
    anchor = settings.get("l0_prior_cap_anchor", "zero")
    if anchor not in ("zero", "best"):
        raise ValueError(f"l0_prior_cap_anchor is 'zero' or 'best', not {anchor!r}")
    hd = settings.get("l0_ts_huber_delta", 0.0)
    if isinstance(hd, bool) or not isinstance(hd, (int, float)) or not math.isfinite(hd) or hd < 0:
        raise ValueError(f"l0_ts_huber_delta is a finite number >= 0, not {hd!r}")
    if anchor != "zero":
        out["l0_prior_cap_anchor"] = anchor
    if float(hd) != 0.0:
        out["l0_ts_huber_delta"] = float(hd)
    return out


PAY_FORMS = ("bill", "plain", "wide")      # level_bill3_pay: what a level's hold is paid
SLOW_LOSSES = ("huber", "mse")             # slow_loss: deep-level TD loss (Stage 1)
BOOT_P = 0.5                               # a head's chance to learn from a hold (turn_heads)


# --------------------------------------------------------------- the rows
@dataclass
class Row:
    """One turn's ledger and byte flows; lists are per level."""
    F: float        # bytes the flushes wrote
    P: float        # keys written (puts)
    s_out: list     # bytes that left level k downward
    g_in: list      # bytes dropped by the jobs whose output level is k
    M: list         # merges from level k that finished, as paid (betas applied)
    R: list         # reads at level k
    H: list         # hidden scan steps at level k


def l0_record(record: dict) -> tuple:
    """(applied_k, rung_k, n0, applied_m) of a "turn" line for L0's learner:
    the K sent at the line, its rung, L0's file count at the line, and the
    multipliers sent (L1's sets the overlap an L0 merge rewrites)."""
    def num(v):
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        return float(v) if ok else None
    x = record.get("x")
    frac = num(x.get("l0_files_k")) if isinstance(x, dict) else None
    base = num(record.get("base_k"))
    m = record.get("applied_m")
    return (num(record.get("applied_k")), num(record.get("rung_k")),
            frac * base if frac is not None and base is not None else None,
            [float(v) for v in m] if isinstance(m, list) else None)


def window_row(pricer: "L2.HostLogPricer", lo: int, hi: int, block: dict) -> Row:
    """The row of the window whose host-log records are (lo, hi)
    (HostLogPricer.bounds) and whose read counters are `block`."""
    R, H = TL.read_cells(pricer.p, block)
    n = len(R)
    M = TL.merge_cells(pricer, lo, hi, n)
    jobs, _, _ = TL._job_windows(pricer, lo, hi)
    i0 = bisect.bisect_right(pricer.job_idx, lo)
    F, s_out, g_in = 0.0, [0.0] * n, [0.0] * n
    for i, job in enumerate(jobs):
        rec = pricer.recs[pricer.job_idx[i0 + i]]
        if job.kind == "flush":
            F += float(rec["x"])
            continue
        a, b = int(rec["start_level"]), int(rec["output_level"])
        trivial = bool(rec["trivial"])
        s = float(rec["s"])
        o = 0.0 if trivial else float(rec["o"])
        x = s if trivial else float(rec["x"])
        for k in range(a, min(b, n)):
            s_out[k] += s
        if 0 <= b < n:
            g_in[b] += s + o - x
    counts = lambda i: cm._counts(pricer.recs[i], pricer.names)["put"]  # noqa: E731
    return Row(F=F, P=float(counts(hi) - counts(lo)), s_out=s_out, g_in=g_in, M=M, R=R, H=H)


# --------------------------------------------------------------- the bill
def _sum(rows: dict, a: int, b: int, value) -> float:
    return sum(value(rows[t]) for t in range(a, b) if t in rows)


def sf_cell(rows: dict, k: int, a: int, b: int) -> float:
    """The owed cell of merge step k (L_k to L_k+1) over the turns [a, b),
    bytes counted when written. `rows` maps a turn to its Row; every turn of
    [a, b) must be there (the look-backs use the turns that are)."""
    n_levels = len(rows[a].M)
    if not 0 <= k < n_levels:
        return 0.0
    n = b - a
    first = min(rows)
    t0 = max(first, b - 4 * n)
    puts = _sum(rows, t0, b, lambda r: r.P)
    written = (_sum(rows, a, b, lambda r: r.P) * _sum(rows, t0, b, lambda r: r.F) / puts
               if puts > 0 else 0.0)
    owed = written - _sum(rows, a, b, lambda r: sum(r.g_in[:k + 1]))
    moved = _sum(rows, a, b, lambda r: r.s_out[k])
    paid = _sum(rows, a, b, lambda r: r.M[k])
    if moved >= owed:
        return paid * max(owed, 0.0) / moved if moved > 0 else 0.0
    hi, price = a, 0.0
    while hi > first:
        lo = max(first, hi - n)
        before = _sum(rows, lo, hi, lambda r: r.s_out[k])
        if before > 0:
            price = _sum(rows, lo, hi, lambda r: r.M[k]) / before
            break
        hi = lo
    return paid + price * (owed - moved)


def level_flows(pricer: "L2.HostLogPricer", lo: int, hi: int, merges: dict, n: int) -> tuple:
    """(paid, moved, fed) per start level 0 .. n-1 of the turn whose host-log
    records lie strictly between lo and hi: the merges' whole price and the
    bytes fed into them (merge_prices' map `merges`: source + overlap, moves
    left out), and the bytes every job that ended took out of its start level
    (moves without rewriting included; written_bill.turn_row's rule, over
    every level)."""
    paid = [float(merges.get(i, [0.0, 0.0])[0]) for i in range(n)]
    fed = [float(merges.get(i, [0.0, 0.0])[1]) for i in range(n)]
    moved = [0.0] * n
    i0 = bisect.bisect_right(pricer.job_idx, lo)
    i1 = bisect.bisect_left(pricer.job_idx, hi)
    for i in pricer.job_idx[i0:i1]:
        r = pricer.recs[i]
        if r.get("type") != "job_end":
            continue
        a = int(r["start_level"])
        b = int(r.get("output_level", a + 1))
        if b <= a or not 0 <= a < n:
            continue
        moved[a] += float(r["s"])
    return paid, moved, fed


def merge_sources(pricer: "L2.HostLogPricer", lo: int, hi: int, n: int) -> list:
    """Per start level 0 .. n-1: the source bytes of the merges that end in
    the window (merge_prices' job set: trivial moves and flushes left out),
    the denominator of Bill3r's merge price."""
    out = [0.0] * n
    i0 = bisect.bisect_right(pricer.job_idx, lo)
    i1 = bisect.bisect_left(pricer.job_idx, hi)
    for job in pricer.jobs[i0:i1]:
        if job.kind in ("l0", "deep") and 0 <= int(job.level) < n:
            out[int(job.level)] += float(job.s)
    return out


def own_dA1(parts: dict, j: int) -> float:
    """Level j's own ledger change in one turn's Bill3r parts (its own entry of
    dA1_levels; ledger_levels(j) orders them)."""
    return float(parts["dA1_levels"][LB3.ledger_levels(j).index(j)])


def targets(C: list, m: list) -> list:
    """The targets in force: the line's "C" (L0's 0) times the multipliers."""
    return [float(c) * (float(m[i]) if i >= 1 and i < len(m) else 1.0) for i, c in enumerate(C)]


def sf_bill(rows: dict, j: int, a: int, b: int) -> dict | None:
    """Level j's bill over the turns [a, b) and its parts; None when a turn
    of the span was not priced."""
    if b <= a or any(t not in rows for t in range(a, b)):
        return None
    n_levels = len(rows[a].M)
    cell = lambda v, k: _sum(rows, a, b, lambda r: v(r)[k]) if 0 <= k < n_levels else 0.0  # noqa: E731
    parts = {"A_in": sf_cell(rows, j - 1, a, b), "A_out": sf_cell(rows, j, a, b),
             "R": cell(lambda r: r.R, j), "H": cell(lambda r: r.H, j),
             "H_below": cell(lambda r: r.H, j + 1)}
    parts["bill"] = sum(parts.values())
    return parts


# --------------------------------------------------------------- the trainer
@dataclass
class Hold:
    """One slow level's macro transition."""
    t0: int          # the decision line
    t1: int          # the next decision line; the hold is the turns t0+1 .. t1
    x0: list
    m0: list         # the level's own mask at t0
    a: int
    x1: list
    m1: list
    bill: float
    boot: list | None = None   # with heads: per head, whether it learns from this hold


def parse_periods(value) -> list:
    return [int(v) for v in str(value).split(":")]


class LevelBillsTrainer(TurnTrainer):
    def __init__(self, args, settings: dict, plugin_cfg: dict):
        super().__init__(args, settings, plugin_cfg)
        self.periods = parse_periods(plugin_cfg["turn_periods"])
        problem = None
        if self.arch != "vdn":
            problem = "the level bills need turn_arch vdn (one network per level)"
        elif self.l0_bill:
            problem = "the level bills build L0's bill themselves: turn_l0_bill must be 0"
        elif int(plugin_cfg.get("level_reads", 0)) != 1:
            problem = "the level bills need level_reads 1 (every level's read counts)"
        elif self.merge_charge != "done":
            problem = "the level bills charge each merge as it finishes: merge_charge done"
        elif len(self.periods) != self.acting or self.periods[0] != 1:
            problem = (f"turn_periods {self.periods} does not fit {self.acting} acting "
                       "levels with L0's period 1")
        if problem:
            self.log.close()
            raise ValueError(problem)
        self.shaping = False
        self.slow_n = int(settings.get("slow_n_step", 1))
        self.slow_batch = int(settings.get("slow_batch", 16))
        self.slow_steps = int(settings.get("slow_steps_per_turn", 1))
        self.slow_min = int(settings.get("slow_min_replay", 4))
        if min(self.slow_n, self.slow_batch, self.slow_min) < 1 or self.slow_steps < 0:
            self.log.close()
            raise ValueError("slow_n_step, slow_batch, slow_min_replay >= 1; slow_steps_per_turn >= 0")
        # The slow levels' own discount per turn (slow_gamma; absent: gamma). Their effects arrive over a level's
        # fill (80-200 turns after a raise), beyond gamma 0.99's ~100 turns.
        sg = settings.get("slow_gamma")
        if sg is not None and (isinstance(sg, bool) or not isinstance(sg, (int, float)) or not 0 < sg < 1):
            self.log.close()
            raise ValueError(f"slow_gamma is a discount per turn in (0, 1), not {sg!r}")
        self.slow_gamma = self.gamma if sg is None else float(sg)
        slow_loss = settings.get("slow_loss", "huber")
        if not isinstance(slow_loss, str) or slow_loss not in SLOW_LOSSES:
            self.log.close()
            raise ValueError(f"slow_loss is one of {SLOW_LOSSES}, not {slow_loss!r}")
        self.slow_loss = slow_loss
        lr = float(settings["lr"])
        if self.zero_mlp:
            self.opts = []
        else:
            global torch, TM
            torch, TM = need_torch()
            self.opts = [torch.optim.Adam(net.parameters(), lr=lr) for net in self.model.nets]
        self.rows = {}                                     # turn -> Row
        self.extra = {}                                    # turn -> (level_reads, decided)
        self.open = [None] * self.acting                   # a slow level's open decision line
        self.holds = [[] for _ in range(self.acting)]      # each slow level's replay
        self.b_stats = [Running(1) for _ in range(self.acting)]
        self.centre = [0.0] * self.acting
        self.lspread = [1.0] * self.acting
        self.level_steps = [0] * self.acting
        # Design 2 (level_bill2 1): L0 on bill N, the slow levels on design 2.
        self.b2 = None
        on = settings.get("level_bill2", 0)
        variant = settings.get("level_bill2_variant")
        problem = None
        if type(on) is not int or on not in (0, 1):
            problem = f"level_bill2 is 0 or 1, not {on!r}"
        elif variant is not None and on != 1:
            problem = "level_bill2_variant picks design 2's parts: it needs level_bill2 1"
        elif on == 1 and (variant or LB2.DEFAULT_VARIANT) not in LB2.VARIANTS:
            problem = f"level_bill2_variant is d, e, f or g, not {variant!r}"
        elif on == 1:
            slow = [j for j in range(1, self.acting) if self.periods[j] > 1]
            if any(j < 2 for j in slow):
                problem = "design 2 bills levels 2 and deeper: L1 cannot be a slow level with level_bill2 1"
            elif not slow:
                problem = "level_bill2 1 needs a slow level (a period above 1)"
        if problem:
            self.log.close()
            raise ValueError(problem)
        if on == 1:
            self.b2_variant = variant or LB2.DEFAULT_VARIANT
            self.b2 = LB2.Bill2Run(slow, self.b2_variant)
            self.b2_turns = {j: {} for j in slow}           # level -> turn -> parts
            self.applied = {}                               # turn -> the line's applied_m
            # Bill N for L0: bill Z's ledgers without the L3 ledger, L0's bytes carried.
            self.debt = DB.DebtLedger(carry_l0=True, l3=False)
        # Design 3 repaired (level_bill3 1): L0 on bill N, every level j >= 1 with period 1 on Bill3r.
        self.b3 = None
        on3 = settings.get("level_bill3", 0)
        floor3 = settings.get("level_bill3_out_floor", 0)
        a4 = settings.get("level_bill3_a4", "copies")
        owed3 = settings.get("level_bill3_owed", "decided")
        a3 = settings.get("level_bill3_a3", 0)
        trap3 = settings.get("level_bill3_st_trap")
        probe3 = settings.get("level_bill3_probe", 0)
        pay3 = settings.get("level_bill3_pay", "bill")
        m_scope3 = settings.get("level_bill3_m_scope", "all")
        m0_tau3 = settings.get("level_bill3_l1_m0_baseline_turns")
        rm_bundle = settings.get("read_model_bundle")
        rm_turns = settings.get("read_model_turns")
        rm_every = settings.get("read_model_every", 4)
        rm_live = settings.get("read_model_live", 0)
        rm_closed = settings.get("read_model_closed")
        rm_window = settings.get("read_model_window")
        problem = None
        if type(on3) is not int or on3 not in (0, 1):
            problem = f"level_bill3 is 0 or 1, not {on3!r}"
        elif type(floor3) is not int or floor3 not in (0, 1):
            problem = f"level_bill3_out_floor is 0 or 1, not {floor3!r}"
        elif floor3 == 1 and on3 != 1:
            problem = "level_bill3_out_floor 1 is a setting of level_bill3 1"
        elif not isinstance(a4, str) or a4 not in LB3.A4_FORMS:
            problem = f"level_bill3_a4 is one of {LB3.A4_FORMS}, not {a4!r}"
        elif a4 != "copies" and on3 != 1:
            problem = f"level_bill3_a4 {a4!r} is a setting of level_bill3 1"
        elif a4 != "copies" and floor3 == 1:
            problem = f"level_bill3_a4 {a4!r} has no spread half: level_bill3_out_floor 1 does not apply"
        elif not isinstance(owed3, str) or owed3 not in LB3.OWED_FORMS:
            problem = f"level_bill3_owed is one of {LB3.OWED_FORMS}, not {owed3!r}"
        elif type(a3) is not int or a3 not in (0, 1):
            problem = f"level_bill3_a3 is 0 or 1, not {a3!r}"
        elif type(probe3) is not int or probe3 not in (0, 1):
            problem = f"level_bill3_probe is 0 or 1, not {probe3!r}"
        elif probe3 == 1 and (on3 != 1 or a4 != "st"):
            problem = "level_bill3_probe 1 is a setting of level_bill3 1 with level_bill3_a4 'st'"
        elif (owed3 != "decided" or a3 == 1 or trap3 is not None) and on3 != 1:
            problem = "level_bill3_owed, level_bill3_a3 and level_bill3_st_trap are settings of level_bill3 1"
        elif trap3 is not None and (isinstance(trap3, bool) or not isinstance(trap3, (int, float))
                                    or not math.isfinite(trap3) or trap3 < 0 or a4 != "st"):
            problem = f"level_bill3_st_trap is a number >= 0 with level_bill3_a4 'st', not {trap3!r}"
        elif type(rm_live) is not int or rm_live not in (0, 1):
            problem = f"read_model_live is 0 or 1, not {rm_live!r}"
        elif (rm_bundle is not None or rm_turns is not None or rm_live == 1) and a4 != "model":
            problem = "read_model_bundle, read_model_live and read_model_turns are settings of level_bill3_a4 'model'"
        elif rm_closed is not None and (rm_live != 1 or rm_closed not in LRM.CF3_VARIANTS):
            problem = (f"read_model_closed is one of {sorted(LRM.CF3_VARIANTS)} with read_model_live 1 (the closed "
                       f"form in place of the read model's simulation), not {rm_closed!r}")
        elif rm_window is not None and (type(rm_window) is not int or rm_window < 1 or a4 != "model"):
            problem = (f"read_model_window is the turns after a move the read model books (an integer >= 1), a setting "
                       f"of level_bill3_a4 'model', not {rm_window!r}")
        elif rm_live == 1 and rm_bundle is not None:
            problem = "read_model_live 1 builds the read model from the run's own host log: drop read_model_bundle"
        elif rm_live == 1 and "read_model_every" in settings:
            problem = "read_model_every is a setting of the bundle read model; read_model_live 1 forecasts every turn"
        elif a4 == "model" and rm_live == 0 and (not isinstance(rm_bundle, str) or not rm_bundle):
            problem = (f"level_bill3_a4 'model' needs read_model_bundle, the read model's bundle file, or "
                       f"read_model_live 1, not {rm_bundle!r}")
        elif a4 == "model" and (type(rm_turns) is not int or rm_turns < 1):
            problem = f"level_bill3_a4 'model' needs read_model_turns, the run's turns (an integer >= 1), not {rm_turns!r}"
        elif type(rm_every) is not int or rm_every < 1:
            problem = f"read_model_every is an integer >= 1, not {rm_every!r}"
        elif not isinstance(pay3, str) or pay3 not in PAY_FORMS:
            problem = f"level_bill3_pay is one of {PAY_FORMS}, not {pay3!r}"
        elif pay3 != "bill" and on3 != 1:
            problem = f"level_bill3_pay {pay3!r} is a setting of level_bill3 1"
        elif not isinstance(m_scope3, str) or m_scope3 not in LB3.M_SCOPES:
            problem = f"level_bill3_m_scope is one of {LB3.M_SCOPES}, not {m_scope3!r}"
        elif m_scope3 != "all" and on3 != 1:
            problem = f"level_bill3_m_scope {m_scope3!r} is a setting of level_bill3 1"
        elif m0_tau3 is not None and (type(m0_tau3) is not int or m0_tau3 < 1 or on3 != 1):
            problem = f"level_bill3_l1_m0_baseline_turns is an integer >= 1 with level_bill3 1, not {m0_tau3!r}"
        elif on3 == 1 and self.b2 is not None:
            problem = "level_bill2 1 and level_bill3 1 are two bills for the same levels: pick one"
        elif on3 == 1:
            learning = [j for j in range(1, self.acting) if self.periods[j] >= 1]
            if not learning:
                problem = "level_bill3 1 needs a level j >= 1 that decides (a period of 1 or more)"
            elif pay3 == "wide" and 1 not in learning:
                problem = "level_bill3_pay 'wide' pays L1's reads and merges: L1 must be a learning level"
        if problem:
            self.log.close()
            raise ValueError(problem)
        if on3 == 1:
            # the replay of online prices (deep_reprice) builds a fresh run with the same arguments
            self.b3_args = dict(out_floor=floor3 == 1, a4_form=a4, owed=owed3, a3=a3 == 1,
                                st_trap=None if trap3 is None else float(trap3),
                                m_scope=m_scope3, l1_m0_baseline_turns=m0_tau3)
            self.b3_probe = probe3 == 1
            self.b3 = LB3.Bill3Run(learning, **self.b3_args,
                                   probe_price=(self.pricer.p.beta_r * self.pricer.p.v2.base["probe"]
                                                if probe3 == 1 else None))
            self.b3_new = owed3 != "decided" or a3 == 1 or trap3 is not None or probe3 == 1
            # the read model (level_bill3_a4 "model"): follows the real tree, forecasts a level's size change
            # (read_model_live 1: built from the run's own host log, live_read_model.py)
            self.rm_live = rm_live == 1
            self.rm_cursor = 0                              # host-log records the live read model has been given
            if a4 != "model":
                self.rm = None
            elif self.rm_live:
                self.rm = LRM.LiveReadModel(rm_turns, closed=rm_closed)
            else:
                self.rm = RM.ReadModel.load(rm_bundle, rm_turns, rm_every)
            self.rm_bundle = rm_bundle
            self.rm_window = rm_window                      # None: every turn left in the run
            self.applied_k = {}                             # turn -> the line's applied_k
            self.b3_levels = learning
            self.b3_pay = pay3
            self.b3_turns = {j: {} for j in learning}      # level -> turn -> parts
            self.applied = {}                               # turn -> the line's applied_m
            self.rungs = {}                                 # turn -> the line's rung_m
            self.debt = DB.DebtLedger(carry_l0=True, l3=False)
        # l0_deep_baseline_turns: L0's bill N less the trailing mean of its deep part.
        tau = settings.get("l0_deep_baseline_turns")
        if tau is not None and (type(tau) is not int or tau < 1 or (self.b2 is None and self.b3 is None)):
            self.log.close()
            raise ValueError(f"l0_deep_baseline_turns is an integer >= 1 with level_bill2 1 or level_bill3 1 "
                             f"(bill N), not {tau!r}")
        self.deep_tau = tau
        self.deep_base = 0.0                 # b: the mean of the deep part over the earlier L0 turns
        self.deep_turns = 0
        # The heads' coins (turn_heads above 1): a stream of their own.
        self.boot_rng = random.Random(f"heads-{int(settings['seed'])}")
        # Stage 2: direct target-rung action space + calibrated physics prior +
        # Bayesian linear (Thompson Sampling) residual learner (RLTW0003).
        stage2_keys = ("deep_prior_horizon", "deep_prior_merge", "deep_prior_read_model",
                       "deep_ts_turns", "deep_ts_scale", "deep_ts_obs_std",
                       "deep_ts_prior_prec", "deep_ts_slope_prec",
                       "deep_spread_mode", "deep_res_bill", "deep_res_stay_only",
                       "deep_ts_use_slow_features", "deep_slow_min_scale",
                       "deep_ts_eff_turns", "deep_ts_decay_turns",
                       "deep_refresh_turns", "deep_prior_merge_mode", "deep_prior_cap",
                       "deep_warmup_turns", "deep_ts_require_signal", "deep_ts_joint",
                       "deep_prior_cap_anchor", "deep_prior_read_closed")
        if not self.target_rungs:
            stray = [k for k in stage2_keys if k in settings]
            if stray:
                self.log.close()
                raise ValueError(f"{stray} require turn_target_rungs 1")
            self.prior_rm = None
            self.merge_tracker = None
            self.deep_learners = None
        else:
            problem = None
            dp_h = settings.get("deep_prior_horizon", DP.DEFAULT_HORIZON)
            dp_merge = settings.get("deep_prior_merge", 1)
            dp_rm = settings.get("deep_prior_read_model", 0)
            ts_turns = settings.get("deep_ts_turns", 32)
            ts_scale = settings.get("deep_ts_scale", 1.0)
            ts_obs = settings.get("deep_ts_obs_std", 1.0)
            ts_pprec = settings.get("deep_ts_prior_prec", 4.0)
            ts_sprec = settings.get("deep_ts_slope_prec", 16.0)
            sp_mode = settings.get("deep_spread_mode", "global")
            res_bill = settings.get("deep_res_bill", "bill")
            res_stay = settings.get("deep_res_stay_only", 0)
            ts_slow = settings.get("deep_ts_use_slow_features", 1)
            slow_min_sc = settings.get("deep_slow_min_scale", 0.0)
            ts_eff = settings.get("deep_ts_eff_turns", 0)
            ts_decay = settings.get("deep_ts_decay_turns", 0)
            ref_turns = settings.get("deep_refresh_turns", 0)
            merge_mode = settings.get("deep_prior_merge_mode", "v1")
            p_cap = settings.get("deep_prior_cap", 0)
            warm_turns = settings.get("deep_warmup_turns", 0)
            ts_signal = settings.get("deep_ts_require_signal", 0)
            ts_joint = settings.get("deep_ts_joint", 0)
            dp_anchor = settings.get("deep_prior_cap_anchor", "zero")
            dp_rm_closed = settings.get("deep_prior_read_closed", "fixed")
            if self.acting < 2 or self.heads != 1 or int(plugin_cfg.get("turn_decay", 1)) != 0:
                problem = "turn_target_rungs 1 needs turn_acting >= 2, turn_heads 1 and turn_decay 0"
            elif self.b3 is None:
                problem = "turn_target_rungs 1 needs level_bill3 1 (Bill_clean)"
            elif type(dp_h) is not int or dp_h < 1:
                problem = f"deep_prior_horizon is an integer >= 1, not {dp_h!r}"
            elif type(dp_merge) is not int or dp_merge not in (0, 1):
                problem = f"deep_prior_merge is 0 or 1, not {dp_merge!r}"
            elif type(dp_rm) is not int or dp_rm not in (0, 1):
                problem = f"deep_prior_read_model is 0 or 1, not {dp_rm!r}"
            elif "deep_prior_read_closed" in settings and dp_rm != 1:
                problem = "deep_prior_read_closed requires deep_prior_read_model 1"
            elif not isinstance(dp_rm_closed, str) or dp_rm_closed not in LRM.CF3_VARIANTS:
                problem = (f"deep_prior_read_closed is one of {sorted(LRM.CF3_VARIANTS)}, "
                           f"not {dp_rm_closed!r}")
            elif not isinstance(dp_anchor, str) or dp_anchor not in ("zero", "best"):
                problem = f"deep_prior_cap_anchor is 'zero' or 'best', not {dp_anchor!r}"
            elif dp_rm == 1 and self.rm is not None:
                problem = "deep_prior_read_model 1 cannot be combined with level_bill3_a4 'model'"
            elif type(ts_turns) is not int or ts_turns < 1:
                problem = f"deep_ts_turns is an integer >= 1, not {ts_turns!r}"
            elif isinstance(ts_scale, bool) or not isinstance(ts_scale, (int, float)) or not math.isfinite(ts_scale) or ts_scale < 0:
                problem = f"deep_ts_scale is a finite number >= 0, not {ts_scale!r}"
            elif any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0
                     for v in (ts_obs, ts_pprec, ts_sprec)):
                problem = "deep_ts_obs_std, deep_ts_prior_prec and deep_ts_slope_prec must be finite > 0"
            elif sp_mode not in ("global", "local"):
                problem = f"deep_spread_mode is 'global' or 'local', not {sp_mode!r}"
            elif res_bill not in ("bill", "flow", "flow_own_owed"):
                problem = f"deep_res_bill is 'bill', 'flow' or 'flow_own_owed', not {res_bill!r}"
            elif res_bill == "flow_own_owed" and owed3 != "capped":
                problem = "deep_res_bill 'flow_own_owed' needs level_bill3_owed 'capped'"
            elif merge_mode not in ("v1", "v2"):
                problem = f"deep_prior_merge_mode is 'v1' or 'v2', not {merge_mode!r}"
            elif (isinstance(p_cap, bool) or not isinstance(p_cap, (int, float))
                  or not math.isfinite(p_cap) or p_cap < 0):
                problem = f"deep_prior_cap is a finite number >= 0 (0: no cap), not {p_cap!r}"
            elif type(warm_turns) is not int or warm_turns < 0:
                problem = f"deep_warmup_turns is an integer >= 0, not {warm_turns!r}"
            elif type(ts_signal) is not int or ts_signal not in (0, 1):
                problem = f"deep_ts_require_signal is 0 or 1, not {ts_signal!r}"
            elif type(ts_joint) is not int or ts_joint not in (0, 1):
                problem = f"deep_ts_joint is 0 or 1, not {ts_joint!r}"
            elif ts_joint == 1 and ts_slow != 0:
                problem = "deep_ts_joint 1 is intercept-only: it needs deep_ts_use_slow_features 0"
            elif type(res_stay) is not int or res_stay not in (0, 1):
                problem = f"deep_res_stay_only is 0 or 1, not {res_stay!r}"
            elif type(ts_slow) is not int or ts_slow not in (0, 1):
                problem = f"deep_ts_use_slow_features is 0 or 1, not {ts_slow!r}"
            elif any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
                     for v in (slow_min_sc, ts_eff, ts_decay)):
                problem = "deep_slow_min_scale, deep_ts_eff_turns and deep_ts_decay_turns must be finite >= 0"
            elif type(ref_turns) is not int or ref_turns < 0:
                problem = f"deep_refresh_turns is an integer >= 0, not {ref_turns!r}"
            else:
                try:
                    m_rungs = [float(v) for v in str(plugin_cfg.get("turn_m_rungs", "")).split(":")]
                except ValueError:
                    m_rungs = []
                if (not m_rungs or any(not (math.isfinite(v) and v > 0) for v in m_rungs)
                        or any(b <= a for a, b in zip(m_rungs, m_rungs[1:]))
                        or not any(abs(v - 1.0) <= 1e-9 for v in m_rungs)):
                    problem = f"turn_m_rungs must be ascending positive rungs containing 1.0, not {plugin_cfg.get('turn_m_rungs')!r}"
            if problem:
                self.log.close()
                raise ValueError(problem)
            self.m_rungs = m_rungs
            self.deep_prior_horizon = dp_h
            self.deep_prior_merge = dp_merge == 1
            self.deep_prior_read_model = dp_rm == 1
            self.deep_ts_turns = ts_turns
            self.deep_ts_scale = float(ts_scale)
            self.deep_spread_mode = sp_mode
            self.deep_res_bill = res_bill
            self.deep_res_stay_only = res_stay == 1
            self.deep_ts_use_slow_features = ts_slow == 1
            self.deep_slow_min_scale = float(slow_min_sc)
            self.deep_ts_eff_turns = float(ts_eff)
            self.deep_ts_decay_turns = float(ts_decay)
            self.deep_refresh_turns = ref_turns
            self.deep_prior_merge_mode = merge_mode
            self.deep_prior_cap = float(p_cap)
            self.deep_prior_cap_anchor = dp_anchor
            self.deep_prior_read_closed = dp_rm_closed
            self.deep_warmup_turns = warm_turns
            self.deep_ts_require_signal = ts_signal == 1
            self.deep_ts_joint = ts_joint == 1
            self.native_rung = DP.rung_index(m_rungs, 1.0)
            self.prior_raw = {j: [0.0] * len(m_rungs) for j in range(1, self.acting)}
            self.deep_prior_ready = False
            self.prior_rm = LRM.LiveReadModel(10 ** 9, closed=self.deep_prior_read_closed) if self.deep_prior_read_model else None
            self.prior_rm_cursor = 0
            self.merge_tracker = None
            self.last_prior_ctx = None
            self.deep_learners = {
                j: DP.RungThompsonLearner(
                    len(m_rungs), TW.N_SLOW, obs_std=float(ts_obs),
                    prior_prec=float(ts_pprec), slope_prec=float(ts_sprec),
                    ts_scale=float(ts_scale),
                    use_slow_features=self.deep_ts_use_slow_features,
                    eff_turns=self.deep_ts_eff_turns,
                    decay_half_life=self.deep_ts_decay_turns,
                    joint=self.deep_ts_joint, native=self.native_rung,
                )
                for j in range(1, self.acting)
            }
            self.ts_rng = np.random.default_rng(int(settings["seed"]) ^ 0x54534D50)
            self.slow_stats = [Running(TW.N_SLOW) for _ in range(self.acting)]
            self.slow_mean = [[0.0] * TW.N_SLOW for _ in range(self.acting)]
            self.slow_scale = [[1.0] * TW.N_SLOW for _ in range(self.acting)]
            self.turn_b_stats = [Running(1) for _ in range(self.acting)]
            self.turn_diff_spread = [DP.LocalDiffSpread() for _ in range(self.acting)]
            self.hold_diff_spread = [DP.LocalDiffSpread() for _ in range(self.acting)]
            self.slow_x = {}
            self.prior_delta_merge = {j: [0.0] * len(m_rungs) for j in range(1, self.acting)}
            self.prior_delta_read = {j: [0.0] * len(m_rungs) for j in range(1, self.acting)}
            self.prior_money_pt = {j: [0.0] * len(m_rungs) for j in range(1, self.acting)}
            self.prior_score = {j: [0.0] * len(m_rungs) for j in range(1, self.acting)}
        # L0 on target rungs (turn_l0_target_rungs 1): the cost curve, L0's
        # own bill and the Bayesian correction (l0_prior.py), no network.
        try:
            self.l0s = l0_ts_settings(settings, self.l0_target_rungs)
        except ValueError:
            self.log.close()
            raise
        if self.l0_target_rungs:
            if int(plugin_cfg.get("level_reads", 0)) != 1:
                self.log.close()
                raise ValueError("turn_l0_target_rungs 1 needs level_reads 1 (L0's read counts)")
            try:
                k_rungs = [float(v) for v in str(plugin_cfg.get("turn_k_rungs", "")).split(":")]
            except ValueError:
                k_rungs = []
            if not k_rungs or any(not (k > 0) for k in k_rungs) or k_rungs != sorted(set(k_rungs)):
                self.log.close()
                raise ValueError(f"turn_l0_target_rungs 1 needs turn_k_rungs, ascending positive rungs, "
                                 f"not {plugin_cfg.get('turn_k_rungs')!r}")
            self.k_rungs = k_rungs
            self.l0_prior = L0P.L0PriorV2(self.pricer.p, half_life=self.l0s["l0_prior_half_life"])
            self.l0_learner = L0P.StructuredL0Bayes(
                k_rungs, slope_prec=self.l0s["l0_ts_slope_prec"], obs_std=self.l0s["l0_ts_obs_std"],
                ts_scale=self.l0s["l0_ts_scale"], eff_turns=self.l0s["l0_ts_eff_turns"],
                decay_turns=self.l0s["l0_ts_decay_turns"], seed=int(settings["seed"]),
                huber_delta=self.l0s.get("l0_ts_huber_delta", 0.0))
            self.l0_c1_base = 0.0                # nominal C[1], bytes: the live K cap's numerator
            self.l0_spread = L0P.L0Spread(self.l0s["l0_hold_turns"])
            self.l0_bill = None                  # L0P.L0OwedCleanBill, from the first priced turn
            self.l0_upto = None                  # host-log record its sizes have taken up to
            self.l0_rec = {}                     # turn -> (applied_k, rung_k, n0, applied_m)
            self.l0_buf = []                     # the open hold: (k, bill, forecast) per turn
            self.l0_holds = 0
            self.l0_bias = [0.0] * len(k_rungs)
            self.l0_prior_raw = [0.0] * len(k_rungs)
            self.l0_prior_score = [0.0] * len(k_rungs)
            self.l0_lspread = 1.0
        # Online prices (zero calibration, phase 2; spec 2026-12-15 with its
        # changes after gate zcgate-20261215): opt-in. Every turn's prices come
        # from the run's own host log (online_prices.py); L0's curve keeps
        # counts, and its stored turns and holds are repriced at each L0
        # refresh. The deep levels (turn_target_rungs 1 on Bill3r): every
        # priced turn's inputs are kept and,
        # at each deep refresh, Bill3r, the merge prior's tracker, every
        # stored hold, the spreads and the prior at each earlier refresh are
        # replayed from the start at the current prices (deep_reprice).
        # Refused: the read model's bill (level_bill3_a4 'model'). Deep levels
        # that learn without target rungs, and design 2, cannot meet L0 on
        # target rungs (TurnTrainer: acting 1 or turn_target_rungs 1, which
        # needs Bill3r).
        op = settings.get("online_prices", 0)
        if isinstance(op, bool) or op not in (0, 1):
            self.log.close()
            raise ValueError(f"online_prices must be 0 or 1, not {op!r}")
        self.online = None
        self.l0_raw = []         # online: each priced L0 turn's raw inputs, in order
        self.l0_raw_holds = []   # online: (first index, turns, k_held, is_stay, may use, t_end)
        self.deep_raw = []       # online, deep: each priced turn's inputs to Bill3r and the holds, in order
        self.deep_refreshes = {}  # online, deep: refresh turn -> (L0's spread then, {level: read prior / step price})
        self.b3_start = None     # online, deep: Bill3Run.start's arguments
        self.quiet = False       # a replay: nothing logged, the live read models not fed
        if op == 1:
            deep = [j for j in range(1, self.acting) if self.learns(j)]
            problem = None
            if not self.l0_target_rungs:
                problem = "online_prices 1 needs L0's learner on target rungs (turn_l0_target_rungs 1)"
            elif self.b2 is not None or (deep and not self.target_rungs):   # unreachable today, kept as a guard
                problem = (f"online_prices 1 reprices the deep levels on target rungs with Bill3r only; "
                           f"learning deep levels {deep} would learn from holds priced at earlier prices")
            elif self.b3 is not None and self.rm is not None:
                problem = "online_prices 1 does not reprice the read model's bill (level_bill3_a4 'model')"
            if problem:
                self.log.close()
                raise ValueError(problem)
            from learner.online_prices import OnlinePriceEstimator
            p0 = self.pricer.p
            self.online = OnlinePriceEstimator(p_dev=p0.v2.p_dev, c_s=p0.c_s, beta_w=p0.beta_w,
                                               beta_r=p0.beta_r, beta_s=p0.beta_s,
                                               n_win=p0.v2.n_win)
            self.l0_prior = L0P.L0PriorV2(self.pricer.p, half_life=self.l0s["l0_prior_half_life"],
                                          raw_counts=True, duty_cap=True)

    def before_price(self, bounds: tuple, line) -> None:
        """Online prices: the turn's records feed the estimator, and its
        prices price this window and everything after it."""
        if self.online is None:
            return
        pr = self.pricer
        if pr.schema is None or int(pr.schema) < 5 or pr.cost_stride <= 0:
            raise SystemExit("online_prices 1 needs host log schema >= 5 with "
                             "--rl_cost_sample_stride > 0")
        if self.online.fg.clk_ns <= 0:
            self.online.fg.clk_ns = float(pr.cost_clk_ns)
        new_p = self.online.update_turn(pr.recs, pr.names, bounds[0], bounds[1])
        pr.set_pricing(new_p)
        if self.l0_target_rungs:
            self.l0_prior.p = new_p
        self.c_set = self.online.current_c_set()
        if self.b3 is not None and self.b3_probe:
            self.set_probe_price()

    def set_probe_price(self) -> None:
        """Bill3r's probe account (level_bill3_probe 1) at the current prices."""
        pp = self.pricer.p.beta_r * self.pricer.p.v2.base["probe"]
        self.b3.probe_price = pp
        for bill in self.b3.bills.values():
            bill.probe_price = pp

    def l0_reprice(self) -> None:
        """Online prices: every stored L0 turn's bill and forecast at the
        current prices (its merges re-priced from the host log, its reads from
        their counts, its forecast from the curve's state at that turn), then
        the holds, the spread and the bill's running price per merged byte
        rebuilt from them, so the fit sees one price vector."""
        from learner.turn_trainer import merge_prices
        p = self.pricer.p
        base, br = p.v2.base, p.beta_r
        p_l0, init = 0.0, False
        for r in self.l0_raw:
            m0 = float(merge_prices(self.pricer, r["lo"], r["hi"]).get(0, [0.0, 0.0])[0])
            c = r["l0c"]
            r_lin = br * sum(base[x] * c[x] for x in ("probe", "block", "seek", "reopen"))
            r_hst = br * base["step"] * c["step"]
            snap = r["snap"]
            snap.p = p
            if r["s0"] > 0:
                cur = m0 / r["s0"]
                p_l0 = cur if not init else 0.85 * p_l0 + 0.15 * cur
                init = True
                p_use = p_l0
            elif not init and snap.has_flush and snap.i0 > 0:
                _, _, direct, interf = snap.predict_turn_cost(r["k"])
                p_use = (direct + interf) / snap.i0
            else:
                p_use = p_l0
            r["bill"] = r_lin + r_hst + m0 + r["db0"] * p_use
            r["pred"] = snap.predict_turn_cost(r["k"])[0]
        lr = self.l0_learner
        lr.holds = []
        spread = L0P.L0Spread(self.l0s["l0_hold_turns"])
        for r in self.l0_raw:
            spread.add_turn(r["bill"])
        for i0, n, k_held, is_stay, may_use, t_end in self.l0_raw_holds:
            seg = self.l0_raw[i0:i0 + n]
            b_bar = sum(r["bill"] for r in seg) / n
            pred_bar = sum(r["pred"] for r in seg) / n
            spread.add_hold(b_bar, int(round(k_held)), is_stay)
            if may_use and math.isfinite(b_bar) and math.isfinite(pred_bar):
                lr.add_hold(k_held, b_bar, n, t_end, -pred_bar)
        self.l0_spread = spread
        if self.l0_bill is not None:
            self.l0_bill.p_l0_per_s, self.l0_bill.p_l0_init = p_l0, init
        nb = len(self.l0_buf)
        if nb:
            self.l0_buf = [(k, dict(q, bill=r["bill"]), r["pred"])
                           for (k, q, _), r in zip(self.l0_buf, self.l0_raw[-nb:])]

    def emit(self, record: dict) -> None:
        if not self.quiet:
            super().emit(record)

    def learns(self, j: int) -> bool:
        """Level j learns from holds: a slow level, or (level_bill3 1) a level
        j >= 1 that decides every turn (one-turn holds)."""
        return self.periods[j] > 1 or (self.b3 is not None and self.periods[j] == 1)

    def on_turn_start(self, record: dict) -> None:
        if self.l0_target_rungs:
            k = record.get("k_cfg")
            if isinstance(k, bool) or not isinstance(k, (int, float)) or not k > 0:
                raise SystemExit(f"turn_start lacks k_cfg (L0's native trigger): {k!r}")
            self.l0_learner.set_k_nat(float(k))

    def on_turn_record(self, record: dict) -> None:
        reads, decided = record.get("level_reads"), record.get("decided")
        self.extra[int(record["t"])] = (reads if isinstance(reads, dict) else None,
                                        [bool(v) for v in decided]
                                        if isinstance(decided, list) else None)
        if self.b2 is not None:
            m = record.get("applied_m")
            self.applied[int(record["t"])] = ([float(v) for v in m] if isinstance(m, list) else None)
        if self.b3 is not None:
            m, r = record.get("applied_m"), record.get("rung_m")
            self.applied[int(record["t"])] = ([float(v) for v in m] if isinstance(m, list) else None)
            self.rungs[int(record["t"])] = ([float(v) for v in r] if isinstance(r, list) else None)
            k = record.get("applied_k")
            self.applied_k[int(record["t"])] = (int(k) if isinstance(k, (int, float)) and not isinstance(k, bool)
                                                else None)
        if self.target_rungs:
            sx = record.get("slow_x")
            self.slow_x[int(record["t"])] = ([[float(v) for v in row] for row in sx]
                                             if isinstance(sx, list) else None)
        if self.l0_target_rungs:
            self.l0_rec[int(record["t"])] = l0_record(record)

    # ------------------------------------------------------------- design 2
    def line_targets(self, line) -> list:
        """The targets in force from `line` on: its "C" times its applied_m."""
        m = self.applied.get(line.t)
        if m is None or line.C is None:
            raise SystemExit(f"turn {line.t} lacks applied_m or C: design 2 (level_bill2 1) "
                             "needs the targets in force")
        return targets(line.C, m)

    def start_tree(self, line) -> None:
        super().start_tree(line)
        if self.b2 is not None:
            C = line.C
            if len(C) < 3 or not C[1] > 0:
                raise SystemExit(f"turn {line.t}'s C has no L1 and L2 targets: design 2 needs T")
            self.b2.start(line.B, self.line_targets(line), C[2] / C[1])
        if self.b3 is not None:
            C = line.C
            if len(C) < 3 or not C[1] > 0:
                raise SystemExit(f"turn {line.t}'s C has no L1 and L2 targets: Bill3r needs T")
            self.b3.start(line.B, self.line_targets(line), self.decided_sizes(line), C[2] / C[1],
                          Cn=[float(v) for v in C])
            if self.online is not None:
                self.b3_start = (list(line.B), self.line_targets(line), self.decided_sizes(line),
                                 C[2] / C[1], [float(v) for v in C])
            if self.target_rungs:
                self.merge_tracker = DP.MergePriorTracker(self.b3_levels, len(line.B), C[2] / C[1])
                sx = self.slow_x.get(line.t)
                if sx is not None:
                    for j in range(1, self.acting):
                        if j < len(sx) and len(sx[j]) == TW.N_SLOW:
                            self.slow_stats[j].add(sx[j])

    # ------------------------------------------------------------- design 3 repaired
    def decided_sizes(self, line) -> dict:
        """C_j* of each learning level for the turn `line` closes: the line's
        "C" times its "rung_m" (the rung chosen at the line before or
        earlier; DECAY 0)."""
        r = self.rungs.get(line.t)
        if r is None or line.C is None:
            raise SystemExit(f"turn {line.t} lacks rung_m or C: Bill3r (level_bill3 1) "
                             "needs the decided sizes")
        return {j: float(line.C[j]) * float(r[j]) for j in self.b3_levels}

    def bill3_turn(self, prev, line, price: dict, reads: dict, sizes: list | None = None) -> None:
        """Bill3r's parts of the turn `line` closes, for every learning level;
        after debt_change, whose rebuilt sizes are the turn's end (a replay
        gives them: `sizes`)."""
        lo, hi = price["bounds"]
        sizes = self.sizes.sizes if sizes is None else sizes
        n = len(sizes)
        paid, moved, fed = level_flows(self.pricer, lo, hi, price.get("merges", {}), n)
        mergeout = merge_sources(self.pricer, lo, hi, n)
        R, H = TL.read_cells(self.pricer.p, reads)
        C = self.line_targets(prev)
        cs = self.decided_sizes(line)
        qs = {}
        if self.b3.a4_form == "st":       # the steal / trap read account reads the filter hits and seeks too
            qs = {"q": [float(v) for v in reads["filter_hits"]], "s": [float(v) for v in reads["seeks"]]}
        if self.rm is not None:           # the read model follows the turn's real flushes and merges
            qs["model_move"] = self.read_model_turn(prev, line, lo, hi, reads, C)
        Cn = [float(v) for v in line.C]
        out, st = self.b3.add(line.t, sizes, C, cs, paid, moved, fed, mergeout, R, H, Cn=Cn, **qs)
        if self.rm is not None and self.rm_live and self.rm.tree is not None and self.rm.tree[0] == line.t:
            x = self.rm.x                 # the live read model built its tree this turn: its health
            self.emit({"type": "read_model", "t": line.t, "edits": len(x.edits), "rows": self.rm.fitted,
                       "rms": self.rm.rms, "samples": len(x.samples), "raced": x.raced, "faults": dict(x.faults),
                       "hidden_per_scan": self.rm.tree[1].hidden(1.0)})
        self.emit({"type": "bill3_tree", "t": line.t, "B": list(self.b3.B), "C": C,
                   "m": self.applied[prev.t], "rung_m": self.rungs[line.t],
                   "cstar": {str(j): v for j, v in cs.items()}, "paid": paid, "moved": moved,
                   "fed": fed, "mergeout": mergeout, "R": R, "H": H, "hm": st["hm"],
                   "mixed": st["mixed"], "merge": st["merge"], "push": st["push"],
                   "full": [int(v) for v in st["full"]], "n": st["n"], "w": st["w"],
                   **({"Cn": Cn} if self.b3_new else {})})
        for j, parts in out.items():
            self.b3_turns[j][line.t] = parts
            rec = {"type": "bill3", "t": line.t, "level": j, **parts}
            if not math.isfinite(rec["tm"]):
                rec["tm"] = None                 # the move never ends (f = 0): Yeff = 0
            self.emit(rec)
        if self.target_rungs:
            if self.prior_rm is not None and not self.quiet:   # price-free: a replay leaves it as it is
                seeks = [float(v) for v in reads["seeks"]]
                scans = max(seeks[1:]) if len(seeks) > 1 else 0.0
                self.prior_rm.turn(line.t, self.pricer.recs[self.prior_rm_cursor:hi], line.op0, line.op1, scans)
                self.prior_rm_cursor = max(self.prior_rm_cursor, hi)
                x = self.prior_rm.x
                if x.schema is not None and (x.schema < LRM.SCHEMA or x.scan_stride <= 0):
                    raise SystemExit(f"deep_prior_read_model 1 needs a host log of schema >= {LRM.SCHEMA} "
                                     f"with scans sampled (--rl_scan_sample_stride > 0); this one has schema "
                                     f"{x.schema}, scan stride {x.scan_stride}")
            if self.merge_tracker is not None:
                self.merge_tracker.update(self.b3.B, Cn, paid, moved, fed, mergeout, C_app=C)
            for j, parts in out.items():
                if self.deep_res_bill == "flow":
                    val = parts["R"] + parts["M"]
                elif self.deep_res_bill == "flow_own_owed":
                    val = parts["R"] + parts["M"] + own_dA1(parts, j)
                else:
                    val = parts["bill"]
                if math.isfinite(val):
                    self.turn_b_stats[j].add([-val])
                    self.turn_diff_spread[j].add(val, group=None, settled=True)
            K_now = self.applied_k.get(line.t) or self.applied_k.get(prev.t)
            scan_share = float(line.x[2]) if len(line.x) > 2 and math.isfinite(line.x[2]) else 0.0
            C_end = self.line_targets(line) if self.applied.get(line.t) is not None else list(C)
            self.last_prior_ctx = {"t": line.t, "B": list(self.b3.B), "Cn": list(Cn), "st": dict(st),
                                   "w": st["w"], "C": C_end, "K": K_now, "scan_share": scan_share}

    def read_model_turn(self, prev, line, lo: int, hi: int, reads: dict, C: list):
        """Feed the turn `line` closes to the read model and return Bill3r's model_move: (j, C_j* before, C_j* now)
        -> the priced extra hidden steps of each remaining turn, the other levels' targets as in force (C), L0's
        trigger the line's applied_k. The bundle model gets the turn's flushes and merges (host-log records strictly
        between lo and hi); the live one (read_model_live 1) every host-log record up to hi, each once."""
        seeks = [float(v) for v in reads["seeks"]]
        scans = max(seeks[1:]) if len(seeks) > 1 else 0.0
        if self.rm_live:
            self.rm.turn(line.t, self.pricer.recs[self.rm_cursor:hi], line.op0, line.op1, scans)
            self.rm_cursor = max(self.rm_cursor, hi)
            x = self.rm.x
            if x.schema is None or x.schema < LRM.SCHEMA or x.scan_stride <= 0:
                raise SystemExit(f"read_model_live 1 needs a host log of schema >= {LRM.SCHEMA} with scans sampled "
                                 f"(--rl_scan_sample_stride > 0); this one has schema {x.schema}, "
                                 f"scan stride {x.scan_stride}")
        else:
            events = []
            i0 = bisect.bisect_right(self.pricer.job_idx, lo)
            i1 = bisect.bisect_left(self.pricer.job_idx, hi)
            for k in range(i0, i1):
                job, rec = self.pricer.jobs[k], self.pricer.recs[self.pricer.job_idx[k]]
                if job.kind == "flush":
                    events.append(("flush", int(job.n_end)))
                    continue
                a, b = int(rec["start_level"]), int(rec.get("output_level", int(rec["start_level"]) + 1))
                if b <= a:
                    continue                  # intra-L0: the copies stay in L0
                if a == 0:
                    events.append(("l0", int(job.n_end), int(rec.get("sn", 1 << 30))))
                else:
                    events.append(("push", int(job.n_end), a, float(rec["s"])))
            self.rm.turn(line.t, events, line.op1, scans)
        K = self.applied_k.get(prev.t) or self.applied_k.get(line.t)
        if K is None:
            raise SystemExit(f"turn {line.t} lacks applied_k: the read model (level_bill3_a4 'model') needs L0's trigger")
        price = self.pricer.p.beta_r * self.pricer.p.v2.base["step"]
        targets_now = [float(v) for v in C]

        def model_move(j, c_from, c_to):
            cv = self.rm.move(targets_now, j, c_from, c_to, K)
            if self.rm_window is not None:             # read_model_window: book only the first turns after the move
                cv = cv[:self.rm_window]
            return [price * float(v) for v in cv]
        return model_move

    def hold_bill3(self, j: int, a: int, b: int) -> dict | None:
        """Level j's Bill3r parts summed over the turns [a, b); None when a
        turn of the span was not priced."""
        turns = self.b3_turns[j]
        if b <= a or any(t not in turns for t in range(a, b)):
            return None
        out = {k: sum(turns[t][k] for t in range(a, b))
               for k in ("R", "M", "dA1", "dA2", "dA4", "rb_sum", "bill") + (("dA3",) if self.b3.a3 else ())
               + (("dA5",) if self.b3.probe_price is not None else ())}
        out["bill3"] = "r"
        if self.b3_pay != "bill":
            # The hold is paid money only: its own scope's R + M ("plain") or L1's ("wide"); no account.
            src = turns if self.b3_pay == "plain" else self.b3_turns[1]
            if any(t not in src for t in range(a, b)):
                return None
            out["bill3r"] = out["bill"]
            out["bill"] = sum(src[t]["R"] + src[t]["M"] for t in range(a, b))
            out["pay"] = self.b3_pay
        return out

    def bill2_turn(self, prev, line, price: dict, reads: dict) -> None:
        """Design 2's parts of the turn `line` closes, for every slow level;
        after debt_change, whose rebuilt sizes are the turn's end."""
        lo, hi = price["bounds"]
        n = len(self.sizes.sizes)
        paid, moved, fed = level_flows(self.pricer, lo, hi, price.get("merges", {}), n)
        R, H = TL.read_cells(self.pricer.p, reads)
        C = self.line_targets(prev)
        out = self.b2.add(line.t, self.sizes.sizes, C, paid, moved, fed, R, H)
        pr = self.b2.prices
        self.emit({"type": "bill2_tree", "t": line.t, "B": list(self.b2.B), "C": C,
                   "m": self.applied[prev.t], "paid": paid, "moved": moved, "fed": fed,
                   "R": R, "H": H, "p": list(self.b2.p), "own": list(pr.own), "w": pr.w})
        for j, parts in out.items():
            self.b2_turns[j][line.t] = parts
            self.emit({"type": "bill2", "t": line.t, "level": j, "variant": self.b2_variant, **parts})

    def hold_bill2(self, j: int, a: int, b: int) -> dict | None:
        """Level j's design-2 parts summed over the turns [a, b); None when a
        turn of the span was not priced."""
        turns = self.b2_turns[j]
        if b <= a or any(t not in turns for t in range(a, b)):
            return None
        out = {k: sum(turns[t][k] for t in range(a, b)) for k in ("R", "Rg", "M", "dD", "F", "bill")}
        out["bill2"] = self.b2_variant
        return out

    # ------------------------------------------------------------- scaling
    def deep_spread_turn(self, j: int) -> float:
        """Per-turn cost spread (money/turn) for deep level j in target-rung mode.
        In 'local' mode, prefers the drift-free successive-difference spread on
        settled same-rung holds (falling back to consecutive holds, then
        consecutive per-turn bills, then global std). In 'global' mode, uses
        whole-run closed-hold std with the same positive finite fallback chain."""
        if self.deep_spread_mode == "local":
            s = self.hold_diff_spread[j].std(min_pairs=2)
            if s is not None:
                return s
            s = self.turn_diff_spread[j].std(min_pairs=2)
            if s is not None:
                return s
        if self.b_stats[j].n >= 2:
            s = self.b_stats[j].std()[0]
            if math.isfinite(s) and s > DP.MIN_SPREAD:
                return s
        if self.turn_b_stats[j].n >= 2:
            s = self.turn_b_stats[j].std()[0]
            if math.isfinite(s) and s > DP.MIN_SPREAD:
                return s
        if self.b_stats[j].n >= 1:
            m = abs(self.b_stats[j].mean[0])
            if math.isfinite(m) and m > DP.MIN_SPREAD:
                return m
        if self.turn_b_stats[j].n >= 1:
            m = abs(self.turn_b_stats[j].mean[0])
            if math.isfinite(m) and m > DP.MIN_SPREAD:
                return m
        if math.isfinite(self.spread) and self.spread > DP.MIN_SPREAD:
            return self.spread
        return 1.0

    def freeze(self, update_deep: bool = True) -> None:
        super().freeze()
        if not update_deep:
            return
        for j in range(1, self.acting):
            if self.target_rungs:
                sm, ss = frozen_scaling(self.slow_stats[j])
                if self.deep_slow_min_scale > 0.0:
                    ss = [max(v, self.deep_slow_min_scale) for v in ss]
                self.slow_mean[j], self.slow_scale[j] = sm, ss
            elif self.b_stats[j].n:
                self.centre[j], self.lspread[j] = reward_scale(self.b_stats[j])
        if self.target_rungs:
            self.freeze_deep_spread()

    def freeze_deep_spread(self) -> None:
        """Target rungs: each deep level's centre and spread from its stats."""
        for j in range(1, self.acting):
            self.centre[j] = self.b_stats[j].mean[0] if self.b_stats[j].n else 0.0
            self.lspread[j] = self.deep_spread_turn(j)

    def deep_reprice(self, t: int) -> None:
        """Online prices, deep levels: Bill3r, the merge prior's tracker, every
        stored hold, the deep learners' holds, the spreads and the prior at
        each earlier refresh, replayed from the first priced turn at the
        current prices (each turn's merges priced again on the kept host
        log, its reads from their counts; the read prior rescaled by the step
        price), so every deep bill and hold the learners see has one price
        vector. Nothing is logged and the live read models are not fed: they
        are price-free and stay as they are. Then one deep_reprice line."""
        if self.b3_start is None or not self.deep_raw:
            return
        from learner.turn_trainer import merge_prices
        clock = time.perf_counter()
        p = self.pricer.p
        step_price = p.beta_r * p.v2.base["step"]
        B0, C0, cs0, T0, Cn0 = self.b3_start
        spread_live, used = self.spread, 0
        self.quiet = True
        try:
            self.b3 = LB3.Bill3Run(self.b3_levels, **self.b3_args,
                                   probe_price=p.beta_r * p.v2.base["probe"] if self.b3_probe else None)
            self.b3.start(B0, C0, cs0, T0, Cn=Cn0)
            self.b3_turns = {j: {} for j in self.b3_levels}
            self.merge_tracker = DP.MergePriorTracker(self.b3_levels, len(B0), T0)
            self.open = [None] * self.acting
            self.holds = [[] for _ in range(self.acting)]
            self.b_stats = [Running(1) for _ in range(self.acting)]
            self.turn_b_stats = [Running(1) for _ in range(self.acting)]
            self.turn_diff_spread = [DP.LocalDiffSpread() for _ in range(self.acting)]
            self.hold_diff_spread = [DP.LocalDiffSpread() for _ in range(self.acting)]
            self.centre = [0.0] * self.acting
            self.lspread = [1.0] * self.acting
            self.last_prior_ctx = None
            zero = [0.0] * len(self.m_rungs)
            for j in range(1, self.acting):
                for d in (self.prior_raw, self.prior_delta_merge, self.prior_delta_read, self.prior_money_pt,
                          self.prior_score):
                    d[j] = list(zero)
                lr = self.deep_learners[j]
                lr.holds = []
                lr.counts = [0] * lr.n_rungs
            for r in self.deep_raw:
                lo, hi = r["bounds"]
                self.bill3_turn(r["prev"], r["line"], {"bounds": (lo, hi), "merges": merge_prices(self.pricer, lo, hi)},
                                r["reads"], sizes=r["B"])
                self.close_holds(r["line"], r["decided"])
                at = self.deep_refreshes.get(r["line"].t)
                if at is not None:
                    spread, sp_then, dr_then = at
                    self.spread = spread
                    self.freeze_deep_spread()
                    for j in self.b3_levels:
                        dr = dr_then[j] if sp_then == step_price else [
                            v * step_price / sp_then if sp_then > 0.0 else 0.0 for v in dr_then[j]]
                        self.deep_prior(j, self.last_prior_ctx, dr)
                    used += 1
        finally:
            self.spread = spread_live
            self.quiet = False
        self.emit({"type": "deep_reprice", "t": t, "turns": len(self.deep_raw), "refreshes": used,
                   "holds": [len(h) for h in self.holds], "secs": time.perf_counter() - clock})

    def deep_prior(self, j: int, ctx: dict | None, dr: list) -> list:
        """Level j's prior at the context `ctx` (the last priced turn's) with
        the read part `dr`: the merge part from the tracker, the per-turn
        score (capped) and its money per turn; returns the raw score."""
        H = self.deep_prior_horizon
        if ctx is not None and self.merge_tracker is not None and self.deep_prior_merge:
            delta_fn = (self.merge_tracker.delta_rungs_v2 if self.deep_prior_merge_mode == "v2"
                        else self.merge_tracker.delta_rungs)
            dm = delta_fn(j, self.m_rungs, ctx["B"], ctx["Cn"], ctx["st"], ctx["w"], H=float(H))
        else:
            dm = [0.0] * len(self.m_rungs)
        delta = [a + b for a, b in zip(dm, dr)]
        self.prior_delta_merge[j] = dm
        self.prior_delta_read[j] = dr
        raw = DP.prior_to_per_turn_reward(delta, float(H), self.lspread[j])
        self.prior_raw[j] = raw
        if self.deep_prior_cap > 0.0:
            # the capped score and its money/turn twin stay on one scale
            if self.deep_prior_cap_anchor == "zero":
                self.prior_score[j] = DP.cap_scores(raw, self.deep_prior_cap)
                self.prior_money_pt[j] = [s * self.lspread[j] for s in self.prior_score[j]]
            else:
                legal = None
                if (ctx is not None and j + 1 < len(ctx["C"]) and j + 1 < len(ctx["Cn"])
                        and ctx["Cn"][j + 1] > 0.0 and self.merge_tracker is not None):
                    below_T = ctx["C"][j + 1] / ctx["Cn"][j + 1] * self.merge_tracker.T
                    legal = [m <= below_T + 1e-9 for m in self.m_rungs]
                self.prior_score[j] = DP.cap_scores(
                    raw, self.deep_prior_cap, anchor="best", legal=legal)
                # prior_money_pt stays anchored at the native rung, so the
                # best-rung shift never leaks into the stored hold priors
                s_nat = self.prior_score[j][self.native_rung]
                self.prior_money_pt[j] = [(s - s_nat) * self.lspread[j]
                                          for s in self.prior_score[j]]
        else:
            self.prior_money_pt[j] = DP.prior_money_per_turn(delta, float(H))
            self.prior_score[j] = raw
        return raw

    def update_deep_target_rungs(self, t: int, redraw: bool) -> None:
        """Recompute matched-horizon calibrated physics prior for all rungs and
        (on Thompson redraw turns) draw fresh posterior samples."""
        H = self.deep_prior_horizon
        ctx = self.last_prior_ctx
        step_price = self.pricer.p.beta_r * self.pricer.p.v2.base["step"]
        unit = {}
        for j in self.b3_levels:
            if ctx is not None and self.merge_tracker is not None and self.deep_prior_read_model:
                dr = DP.phi_read_v3_rungs(self.prior_rm, j, self.m_rungs, ctx["C"], ctx["Cn"],
                                          ctx["K"], step_price, H=H, scan_share=ctx["scan_share"])
            else:
                dr = [0.0] * len(self.m_rungs)
            unit[j] = list(dr)    # a replay rescales it: phi_read_v3_rungs is linear in the step's price
            raw = self.deep_prior(j, ctx, dr)
            lr = self.deep_learners[j]
            guarded = (redraw and self.deep_ts_require_signal
                       and max(abs(v) for v in self.prior_score[j]) <= 1e-9
                       and not (self.merge_tracker is not None and self.merge_tracker.merged_out(j))
                       and not (ctx is not None and ctx["scan_share"] > 0.0))
            if guarded:
                # zero-signal guard: no prior, no merge out of the level, no scans: hold at native, no draw
                lr.hold_native()
                synced = False
            else:
                synced = lr.sync(
                    self.prior_money_pt[j], self.lspread[j],
                    self.slow_mean[j], self.slow_scale[j], float(self.s["clip"]),
                    redraw=redraw, rng=self.ts_rng, t_now=t,
                )
            if redraw:
                bias, _ = lr.export_params(self.prior_score[j])
                rec = {"type": "deep_ts", "t": t, "level": j, "drew": int(synced),
                       "holds": len(lr.holds), "counts": list(lr.counts),
                       "lspread_turn": self.lspread[j],
                       "prior_score": list(self.prior_score[j]),
                       "bias": bias}
                if self.deep_ts_require_signal:
                    rec["guarded"] = int(guarded)
                if self.deep_prior_cap > 0.0:
                    rec["prior_raw"] = list(raw)
                if self.deep_ts_joint:
                    mu_d, cov_d, c_j = lr.fit_joint(self.lspread[j], t_now=t)
                    sd = [0.0] * len(self.m_rungs)
                    for i, r in enumerate(r for r in range(len(self.m_rungs)) if r != self.native_rung):
                        sd[r] = math.sqrt(max(0.0, float(cov_d[i, i])))
                    rec.update(c_j=c_j, post_mean=[float(v) for v in mu_d], post_std=sd)
                self.emit(rec)
        if self.online is not None:
            self.deep_refreshes[t] = (self.spread, step_price, unit)
        if ctx is not None and self.merge_tracker is not None:
            rm_ready = (not self.deep_prior_read_model
                        or ctx["scan_share"] <= 0.0
                        or (self.prior_rm is not None and bool(self.prior_rm.x.samples)
                            and self.prior_rm.state() is not None))
            if rm_ready:
                self.deep_prior_ready = True

    def push(self) -> None:
        if not self.target_rungs and not self.zero_mlp:
            super().push()
            return
        self.version += 1
        deep_rungs = None
        if self.target_rungs:
            deep_rungs = []
            for j in range(1, self.acting):
                bias, w = self.deep_learners[j].export_params(self.prior_score[j])
                deep_rungs.append(TW.DeepRungModel(
                    mean=list(self.slow_mean[j]), scale=list(self.slow_scale[j]),
                    bias=bias, w=w,
                ))
        if self.zero_mlp:
            # RLTW0004: no nets; L0's biases, then the deep models if any.
            n_in = len(self.names)
            weights = TW.TurnWeights(version=self.version, arch=1, acting=self.acting,
                                     clip=float(self.s["clip"]), mean=[0.0] * n_in, scale=[1.0] * n_in,
                                     nets=[], spread=self.spread, heads=1, deep_rungs=deep_rungs,
                                     l0_bias=list(self.l0_bias))
        else:
            weights = TM.export(self.model, self.version, self.mean, self.scale,
                                float(self.s["clip"]), spread=self.spread,
                                deep_rungs=deep_rungs)
        TW.write_atomic(weights, self.args.weights)
        archive = getattr(self.args, "archive", None)
        if archive:
            Path(archive).mkdir(parents=True, exist_ok=True)
            TW.write_atomic(weights, str(Path(archive) / f"turn.v{self.version}.bin"))
        rec = {"type": "push", "version": self.version, "transitions": len(self.replay),
               "jbar": self.jbar, "spread": self.spread, "p": self.p, "rltw": 4 if self.zero_mlp else 3}
        if self.target_rungs:
            rec.update(lspread_turn=list(self.lspread[1:]),
                       prior_score={str(j): list(self.prior_score[j]) for j in self.b3_levels})
        if self.l0_target_rungs:
            rec.update(l0_bias=list(self.l0_bias), l0_prior_score=list(self.l0_prior_score),
                       l0_lspread_turn=self.l0_lspread)
        if self.target_rungs and self.merge_tracker is not None and self.last_prior_ctx is not None:
            mt = self.merge_tracker
            if self.deep_prior_merge_mode == "v2":
                Cn = self.last_prior_ctx["Cn"]
                rec["k_byte"] = {str(j): mt.k_byte_live(j) for j in self.b3_levels}
                rec["merged_out"] = {str(j): int(mt.merged_out(j)) for j in self.b3_levels}
                rec["sat"] = {str(j): mt.s_sat(j, Cn) for j in self.b3_levels}
                rec["f_net_ratio"] = {str(j): (mt.f_net(j) / mt.f_in(j) if mt.f_in(j) > 0.0 else None)
                                      for j in self.b3_levels}
            else:
                rec["k_byte"] = {str(j): mt.k_byte(j, self.last_prior_ctx["w"])
                                 for j in self.b3_levels}
        self.emit(rec)

    def hold_reward(self, j: int, h: Hold) -> float:
        return (-h.bill - self.centre[j]) / self.lspread[j]

    # ------------------------------------------------------------- one level's Q
    def level_q(self, net, level: int, xs: torch.Tensor) -> torch.Tensor:
        """A one-head level's values [B, 4] (with heads: L0's)."""
        return net.level_scores(xs, level)[:, 0, :]

    def level_target(self, level: int, xs: torch.Tensor, masks: torch.Tensor) -> torch.Tensor:
        """Q_target(s', a*) of one level, a* the online net's best allowed action."""
        with torch.no_grad():
            online = self.level_q(self.model, level, xs).masked_fill(~masks, float("-inf"))
            a_star = online.argmax(-1, keepdim=True)
            return self.level_q(self.target, level, xs).gather(-1, a_star).squeeze(-1)

    def level_step(self, level: int, x0, a, y) -> dict:
        """One gradient step on one level's network toward the targets y."""
        q = self.level_q(self.model, level, x0).gather(-1, a.unsqueeze(-1)).squeeze(-1)
        if level >= 1 and self.slow_loss == "mse":
            loss = torch.nn.functional.mse_loss(q, y)
        else:
            loss = torch.nn.functional.huber_loss(q, y, delta=float(self.s["huber"]))
        return self.apply_step(level, loss, q, y)

    def apply_step(self, level: int, loss, q, y) -> dict:
        """The optimiser step, the gradient clip and the target's soft update
        of one level's network."""
        self.opts[level].zero_grad()
        loss.backward()
        norm = torch.nn.utils.clip_grad_norm_(self.model.nets[level].parameters(),
                                              float(self.s["grad_clip"]))
        self.opts[level].step()
        tau = float(self.s["tau"])
        with torch.no_grad():
            for pt, po in zip(self.target.nets[level].parameters(),
                              self.model.nets[level].parameters()):
                pt.mul_(1 - tau).add_(po, alpha=tau)
        self.level_steps[level] += 1
        return {"loss": loss.item(), "q": q.detach().mean().item(), "y": y.mean().item(),
                "grad_norm": float(norm)}

    # ------------------------------------------------------------- L0
    def l0_td(self, tr: Transition) -> float:
        x0, x1 = self.tensors([tr.x0]), self.tensors([tr.x1])
        with torch.no_grad():
            q = float(self.level_q(self.model, 0, x0)[0, tr.a[0]])
        boot = float(self.level_target(0, x1, self.masks([tr.m1[0]]))[0])
        return self.reward(tr) + self.gamma * boot - q

    def train_step(self, eligible: list) -> dict:
        """L0's step: n-step double DQN on its own network and its own bill."""
        batch = [eligible[self.rng.randrange(len(eligible))] for _ in range(int(self.s["batch"]))]
        g = self.gamma
        returns = [sum(g ** k * self.reward(self.replay[i + k]) for k in range(n)) for i, n in batch]
        last = [self.replay[i + n - 1] for i, n in batch]
        first = [self.replay[i] for i, _ in batch]
        y = (torch.tensor(returns, dtype=torch.float64) +
             torch.tensor([g ** n for _, n in batch], dtype=torch.float64) *
             self.level_target(0, self.tensors([tr.x1 for tr in last]),
                               self.masks([tr.m1[0] for tr in last])))
        r = self.level_step(0, self.tensors([tr.x0 for tr in first]),
                            torch.tensor([tr.a[0] for tr in first], dtype=torch.long), y)
        self.steps += 1
        return r

    # ------------------------------------------------------------- slow levels
    def slow_eligible(self, j: int) -> list:
        """Indices of level j's holds with slow_n_step contiguous holds from there."""
        hs, n = self.holds[j], self.slow_n
        return [i for i in range(len(hs) - n + 1)
                if all(hs[i + k].t0 == hs[i + k - 1].t1 for k in range(1, n))]

    def slow_step(self, j: int, eligible: list) -> dict:
        if self.heads > 1:
            return self.head_step(j, eligible)
        hs, n = self.holds[j], self.slow_n
        g = self.slow_gamma ** self.periods[j]
        batch = [eligible[self.rng.randrange(len(eligible))] for _ in range(self.slow_batch)]
        returns = [sum(g ** k * self.hold_reward(j, hs[i + k]) for k in range(n)) for i in batch]
        last = [hs[i + n - 1] for i in batch]
        first = [hs[i] for i in batch]
        y = (torch.tensor(returns, dtype=torch.float64) + g ** n *
             self.level_target(j, self.tensors([h.x1 for h in last]),
                               self.masks([h.m1 for h in last])))
        return self.level_step(j, self.tensors([h.x0 for h in first]),
                               torch.tensor([h.a for h in first], dtype=torch.long), y)

    def head_step(self, j: int, eligible: list) -> dict:
        """slow_step with heads: one batch as slow_step draws it; head k's
        target is its own double-DQN target and its loss counts the holds
        whose coin k (the batch's first hold's) came up."""
        hs, n = self.holds[j], self.slow_n
        g = self.slow_gamma ** self.periods[j]
        batch = [eligible[self.rng.randrange(len(eligible))] for _ in range(self.slow_batch)]
        returns = torch.tensor([sum(g ** k * self.hold_reward(j, hs[i + k]) for k in range(n))
                                for i in batch], dtype=torch.float64)
        last = [hs[i + n - 1] for i in batch]
        first = [hs[i] for i in batch]
        x1, m1 = self.tensors([h.x1 for h in last]), self.masks([h.m1 for h in last])
        with torch.no_grad():
            online = self.model.level_scores(x1, j).masked_fill(~m1[:, None, :], float("-inf"))
            a_star = online.argmax(-1, keepdim=True)                      # [B, heads, 1]
            boot = self.target.level_scores(x1, j).gather(-1, a_star).squeeze(-1)
        y = returns[:, None] + g ** n * boot                              # [B, heads]
        a = torch.tensor([h.a for h in first], dtype=torch.long)
        q = self.model.level_scores(self.tensors([h.x0 for h in first]), j)
        q = q.gather(-1, a[:, None, None].expand(-1, self.heads, 1)).squeeze(-1)
        w = torch.tensor([h.boot for h in first], dtype=torch.float64)
        if self.slow_loss == "mse":
            each = torch.nn.functional.mse_loss(q, y, reduction="none")
        else:
            each = torch.nn.functional.huber_loss(q, y, reduction="none", delta=float(self.s["huber"]))
        loss = (each * w).sum() / w.sum().clamp(min=1.0)
        return self.apply_step(j, loss, q, y)

    # ------------------------------------------------------- L0 target rungs
    def l0_turn(self, prev, line, price: dict, reads: dict) -> None:
        """L0's curve and bill take the turn `line` closes; every
        l0_hold_turns turns close a hold for the Bayesian correction."""
        lo, hi = price["bounds"]
        rp, rl = self.l0_rec.get(prev.t), self.l0_rec.get(line.t)
        k_now = rp[0] if rp is not None and rp[0] else (rl[1] if rl is not None else None)
        if not k_now or k_now <= 0:
            raise SystemExit(f"turn {line.t} lacks applied_k and rung_k: L0's learner needs the K in force")
        n0 = rl[2] if rl is not None and rl[2] is not None else 0.0
        m_prev = rp[3] if rp is not None else None
        m1 = m_prev[1] if m_prev is not None and len(m_prev) > 1 else 1.0
        if line.C is not None and len(line.C) > 1 and line.C[1] > 0:
            self.l0_c1_base = float(line.C[1])
        m1_c1 = float(line.C[1]) * m1 if line.C is not None and len(line.C) > 1 else 0.0
        p = self.pricer.p
        win = L0P.window_inputs(self.pricer, lo, hi)
        r_lin, r_hst = L0P.l0_read_parts(p, reads)
        raw = {}
        if self.online is not None:
            raw = {"l0_counts": L0P.l0_read_counts(reads), "rho_counts": win["rho_counts"]}
        self.l0_prior.update(k_now, n0, m1_c1, r_lin, r_hst, win["flush_bytes"], win["flush_files"],
                             win["l0_jobs"], win["rho"], turn_ops=win["turn_ops"],
                             turn_s=win["turn_s"], **raw)
        if self.l0_bill is None:
            if prev.B is None:
                raise SystemExit(f"turn {prev.t} has no B: L0's bill starts from the tree")
            self.l0_bill = L0P.L0OwedCleanBill(prev.B)
            self.l0_upto = lo
        flush, jobs = DB.finished(self.pricer.recs, self.pricer.job_idx, self.l0_upto, hi)
        self.l0_upto = max(self.l0_upto, hi)
        m0 = float(price.get("merges", {}).get(0, [0.0, 0.0])[0])
        b0_prev = self.l0_bill.b0()
        parts = self.l0_bill.turn(flush, jobs, r_lin, r_hst, m0, win["s0_done"], self.l0_prior, k_now)
        pred = self.l0_prior.predict_turn_cost(k_now)[0]
        if self.online is not None:
            self.l0_raw.append({"t": line.t, "k": float(k_now), "lo": lo, "hi": hi,
                                "l0c": raw["l0_counts"], "db0": parts["b0"] - b0_prev,
                                "s0": float(win["s0_done"]), "snap": self.l0_prior.snapshot(),
                                "bill": parts["bill"], "pred": pred})
        self.l0_spread.add_turn(parts["bill"])
        self.l0_buf.append((k_now, parts, pred))
        self.l0_rec.pop(prev.t, None)
        if len(self.l0_buf) < self.l0s["l0_hold_turns"]:
            return
        buf, self.l0_buf = self.l0_buf, []
        n = len(buf)
        ks = [k for k, _, _ in buf]
        is_stay = len({int(round(k)) for k in ks}) == 1
        k_held = ks[0] if is_stay else sum(ks) / n
        b_bar = sum(q["bill"] for _, q, _ in buf) / n
        pred_bar = sum(f for _, _, f in buf) / n
        self.l0_spread.add_hold(b_bar, int(round(k_held)), is_stay)
        used = (is_stay or not self.l0s["l0_res_stay_only"]) and math.isfinite(b_bar) and math.isfinite(pred_bar)
        if used:
            self.l0_learner.add_hold(k_held, b_bar, n, line.t, -pred_bar)
        if self.online is not None:
            self.l0_raw_holds.append((len(self.l0_raw) - n, n, k_held, is_stay,
                                      is_stay or not self.l0s["l0_res_stay_only"], line.t))
        self.l0_holds += 1
        self.emit({"type": "l0_hold", "t0": line.t - n + 1, "t1": line.t, "turns": n, "k_held": k_held,
                   "is_stay": int(is_stay), "used": int(used), "bill_per_turn": b_bar,
                   "pred_per_turn": pred_bar,
                   **{key: sum(q[key] for _, q, _ in buf) / n
                      for key in ("r0_lin", "r0_hst", "m0_total", "owed_delta")},
                   "p_l0_per_s": self.l0_bill.p_l0_per_s, "n": len(self.l0_learner.holds)})

    def l0_legal_rungs(self):
        """K rungs the plugin can apply: K <= ceil(nominal C[1] / f_bytes), as
        controller/actions.cc LiveK0Cap; None until a flush size is known."""
        pr = self.l0_prior
        if self.l0_c1_base > 0.0 and pr.has_flush and pr.f_bytes > 0.0:
            live_cap = min(1_000_000_000, math.ceil(self.l0_c1_base / pr.f_bytes))
            return [k <= live_cap for k in self.k_rungs]
        return None

    def update_l0(self, t: int) -> None:
        """L0's refresh: the curve's score per K rung against K_nat, the
        spread, then a fresh draw of the correction (or the zero-signal
        guard's all-zero scores)."""
        lr, pr = self.l0_learner, self.l0_prior
        if lr.k_nat is None:
            raise SystemExit("L0's learner has no k_nat: the turn_start line is missing")
        if self.online is not None:
            self.l0_reprice()
            self.emit({"type": "online_prices", "t": t, **self.online.telemetry()})
        c_nat = pr.predict_turn_cost(lr.k_nat)[0]
        prior_pt = [-(pr.predict_turn_cost(k)[0] - c_nat) for k in self.k_rungs]
        self.l0_lspread = self.l0_spread.turn_spread()
        self.l0_prior_raw = [v / self.l0_lspread for v in prior_pt]
        legal = self.l0_legal_rungs()
        self.l0_prior_score = L0P.cap_scores(
            self.l0_prior_raw, self.l0s["l0_prior_cap"],
            anchor=self.l0s.get("l0_prior_cap_anchor", "zero"), legal=legal)
        guarded = (self.l0s["l0_ts_require_signal"] == 1 and not pr.has_flush
                   and pr.r0_lin + pr.r0_hst <= 1e-18)
        if guarded:
            lr.hold_native()
        else:
            lr.sync(self.l0_lspread, t, redraw=True)
        self.l0_bias = lr.export_bias(self.l0_prior_score)
        self.emit({"type": "l0_ts", "t": t, "drew": int(not guarded), "guarded": int(guarded),
                   "holds": len(lr.holds), "lspread_turn": self.l0_lspread, "k_nat": lr.k_nat,
                   "prior_raw": self.l0_prior_raw, "prior_score": self.l0_prior_score,
                   "bias": self.l0_bias, "c_0": float(lr.mu[0]), "mu_w": [float(v) for v in lr.mu[1:]],
                   "post_std_w": [math.sqrt(max(0.0, float(lr.cov[i, i]))) for i in (1, 2)],
                   "w_draw": [float(v) for v in lr.w_draw], "o_ratio": pr.o_ratio, "sat0": pr.sat0,
                   "rx": pr.rx, "nq": pr.nq, "f_bytes": pr.f_bytes,
                   "n_obs_ema": pr.n_obs_ema})

    def close_holds(self, line, decided: list) -> None:
        """At a slow level's decision line: its open hold is priced and
        stored, and the line opens the next one."""
        for j in range(1, self.acting):
            if not self.learns(j) or not decided[j]:
                continue
            d = self.open[j]
            if d is not None:
                if self.b3 is not None:
                    parts = self.hold_bill3(j, d.t + 1, line.t + 1)
                else:
                    parts = (sf_bill(self.rows, j, d.t + 1, line.t + 1) if self.b2 is None
                             else self.hold_bill2(j, d.t + 1, line.t + 1))
                if parts is not None and math.isfinite(parts["bill"]):
                    if self.target_rungs:
                        turns = max(1, line.t - d.t)
                        b_bar = parts["bill"] / turns
                        flow_bar = (parts["R"] + parts["M"]) / turns
                        dA1_own = None
                        if self.deep_res_bill == "flow_own_owed":
                            # the level's own capped ledger: the bytes it holds above normal, charged as they come
                            dA1_own = sum(own_dA1(self.b3_turns[j][tt], j) for tt in range(d.t + 1, line.t + 1))
                            res_bar = flow_bar + dA1_own / turns
                        else:
                            res_bar = flow_bar if self.deep_res_bill == "flow" else b_bar
                        rm = self.rungs.get(line.t)
                        if rm is None or j >= len(rm):
                            raise SystemExit(f"turn {line.t} lacks rung_m for level {j}")
                        r_held = DP.rung_index(self.m_rungs, rm[j])
                        rm0 = self.rungs.get(d.t)
                        r_prev = DP.rung_index(self.m_rungs, rm0[j]) if (rm0 is not None and j < len(rm0)) else r_held
                        tol = 1e-6 * max(1.0, abs(float(rm[j])))
                        no_glide = all(
                            self.applied.get(tt) is not None and j < len(self.applied[tt])
                            and abs(float(self.applied[tt][j]) - float(rm[j])) <= tol
                            for tt in range(d.t, line.t)
                        )
                        is_settled_stay = (r_prev == r_held) and no_glide
                        res_used = (not self.deep_res_stay_only) or is_settled_stay
                        sx0 = self.slow_x.get(d.t)
                        slow_j = (list(sx0[j]) if sx0 is not None and j < len(sx0) and len(sx0[j]) == TW.N_SLOW
                                  else [0.0] * TW.N_SLOW)
                        h = Hold(t0=d.t, t1=line.t, x0=d.x, m0=d.masks[j], a=r_held,
                                 x1=line.x, m1=line.masks[j], bill=res_bar)
                        prior_pt = float(self.prior_money_pt[j][r_held])
                        self.emit({"type": "hold", "level": j, "t0": h.t0, "t1": h.t1, "a": h.a,
                                   "r_held": r_held, "turns": turns,
                                   "explored": d.explored, "r": self.hold_reward(j, h),
                                   "n": len(self.holds[j]) + 1, **parts,
                                   "bill_total": parts["bill"], "bill_per_turn": b_bar,
                                   "res_bill_per_turn": res_bar, "res_used": int(res_used),
                                   "slow_x": slow_j,
                                   **({"dA1_own": dA1_own} if dA1_own is not None else {}),
                                   **({"prior_pt_stored": prior_pt} if self.deep_ts_joint else {})})
                        self.holds[j].append(h)
                        if math.isfinite(res_bar):
                            self.b_stats[j].add([-res_bar])
                            self.hold_diff_spread[j].add(res_bar, group=r_held, settled=is_settled_stay)
                        if res_used:
                            self.deep_learners[j].add_hold(
                                slow_j, r_held, res_bar, turns=turns, t_end=line.t, prior_pt=prior_pt,
                            )
                    else:
                        h = Hold(t0=d.t, t1=line.t, x0=d.x, m0=d.masks[j], a=d.actions[j],
                                 x1=line.x, m1=line.masks[j], bill=parts["bill"])
                        if self.heads > 1:
                            h.boot = [int(self.boot_rng.random() < BOOT_P) for _ in range(self.heads)]
                        self.emit({"type": "hold", "level": j, "t0": h.t0, "t1": h.t1, "a": h.a,
                                   "explored": d.explored, "r": self.hold_reward(j, h),
                                   "n": len(self.holds[j]) + 1, **parts,
                                   **({"boot": h.boot} if h.boot is not None else {})})
                        self.holds[j].append(h)
                        self.b_stats[j].add([-h.bill])
            self.open[j] = line if len(line.actions) == self.acting else None

    # ------------------------------------------------------------- one turn
    def learn(self, prev, line, price: dict) -> None:
        reads, decided = self.extra.pop(line.t, (None, None))
        if reads is None or decided is None:
            raise SystemExit(f"turn {line.t} lacks level_reads or decided: the level bills "
                             "need level_reads 1 and turn_periods")
        b = self.pricer.bounds(line.op0, line.op1)
        row = window_row(self.pricer, b[0], b[1], reads)
        self.rows[line.t] = row
        self.priced += 1
        if self.b2 is not None or self.b3 is not None:
            # Bill N's parts first: its sizes and ledgers take every priced turn, in order.
            p = self.pricer.p
            bill_n = (p.beta_r * l0_read_cost(p.v2.base, TL.l0_counts(reads)),
                      float(price.get("merges", {}).get(0, [0.0, 0.0])[0]),
                      self.deep_merges(price), self.debt_change(line, price))
            if self.b2 is not None:
                self.bill2_turn(prev, line, price, reads)
            else:
                if self.online is not None:
                    self.deep_raw.append({"prev": prev, "line": line, "bounds": tuple(price["bounds"]),
                                          "reads": reads, "decided": decided, "B": list(self.sizes.sizes)})
                self.bill3_turn(prev, line, price, reads)
        if self.target_rungs:
            sx = self.slow_x.get(line.t)
            if sx is not None:
                for j in range(1, self.acting):
                    if j < len(sx) and len(sx[j]) == TW.N_SLOW:
                        self.slow_stats[j].add(sx[j])
        self.close_holds(line, decided)
        if self.l0_target_rungs:
            self.l0_turn(prev, line, price, reads)
        if not self.target_rungs:
            for j in range(1, self.acting):
                eligible = self.slow_eligible(j) if len(self.holds[j]) >= self.slow_min else []
                if eligible and self.slow_steps > 0:
                    for _ in range(self.slow_steps):
                        r = self.slow_step(j, eligible)
                    self.emit({"type": "train_level", "level": j, "t": line.t,
                               "n": len(self.holds[j]), "steps": self.level_steps[j], **r})
        if len(prev.actions) != self.acting:     # the earlier line chose nothing
            return
        p = self.pricer.p
        if self.b2 is None and self.b3 is None:
            read = p.beta_r * l0_read_cost(p.v2.base, TL.l0_counts(reads))
            J = read + row.M[0]
        else:
            read, merge0, deep, debt = bill_n
            J = read + merge0 + sum(deep) + sum(debt)
            if self.deep_tau is not None:
                base = self.deep_base
                J -= base
                self.deep_turns += 1
                self.deep_base += (sum(deep) + sum(debt) - base) / min(self.deep_turns, self.deep_tau)
        tr = Transition(t=line.t, x0=prev.x, m0=prev.masks, a=prev.actions, x1=line.x,
                        m1=line.masks, d0=prev.owed, d1=line.owed, J=J,
                        changes=prev.set + line.mid_applies)
        td = 0.0 if self.zero_mlp else self.l0_td(tr)
        record = {"type": "turn", "t": line.t, "op0": line.op0, "op1": line.op1,
                  "ops": price["ops"], "secs": price["secs"], "J": price["J"],
                  "J_reward": tr.J, "C_W": price["C_W"], "C_R": price["C_R"],
                  "C_S": price["C_S"], "jobs": price["jobs"], "changes": tr.changes,
                  "phi0": 0.0, "phi1": 0.0, "r": self.reward(tr), "td": td,
                  "actions": tr.a, "explored": prev.explored, "eps": prev.eps,
                  "final": int(line.final)}
        if self.b2 is None and self.b3 is None:
            record.update(l0_bill_read=read, l0_bill_merge=row.M[0])
        else:
            record.update(bill_read=read, bill_merge=merge0, bill_deep=sum(deep), bill_deep_levels=deep,
                          bill_debt=sum(debt), bill_debt_levels=debt, debt=list(self.debt.balances),
                          tree=self.tree_record(), debt_l3=0, l0_bill="N")
            if self.deep_tau is not None:
                record["deep_baseline"] = base
        self.emit(record)
        if math.isfinite(td):
            self.preq.append(td)
        self.replay.append(tr)
        self.observe(tr.x1)
        self.j_stats.add([-tr.J])
        ts_due = self.target_rungs and line.t > 0 and (line.t % self.deep_ts_turns == 0)
        deep_cadence = (self.target_rungs and self.deep_refresh_turns > 0
                        and line.t > 0 and (line.t % self.deep_refresh_turns == 0))
        push_due = len(self.replay) % int(self.s["push_every_turns"]) == 0
        l0_due = (self.l0_target_rungs and line.t >= self.l0s["l0_warmup_turns"]
                  and line.t % self.l0s["l0_refresh_turns"] == 0)
        if push_due or ts_due or deep_cadence or l0_due:
            if self.target_rungs and self.deep_refresh_turns > 0:
                deep_warmup = (not self.deep_prior_ready) and self.last_prior_ctx is not None
                deep_due = ts_due or deep_cadence or deep_warmup
            else:
                deep_due = self.target_rungs
            if self.target_rungs and line.t < self.deep_warmup_turns:
                deep_due = False             # deep_warmup_turns: the deep levels export native until then
            if deep_due and self.online is not None and self.b3 is not None:
                self.deep_reprice(line.t)
            self.freeze(update_deep=deep_due)
            if deep_due:
                self.update_deep_target_rungs(line.t, redraw=ts_due)
            if l0_due:
                self.update_l0(line.t)
            self.push()
        if not self.zero_mlp and len(self.replay) >= int(self.s["min_replay"]):
            eligible = self.eligible(final=False)
            if eligible:
                for _ in range(int(self.s["steps_per_turn"])):
                    r = self.train_step(eligible)
                self.emit({"type": "train", "t": line.t, "n": len(self.replay),
                           "steps": self.steps, **r})

    def finish(self, why: str) -> int:
        record = {"type": "levels", "periods": self.periods, "slow_n_step": self.slow_n, "slow_gamma": self.slow_gamma,
                  "holds": [len(h) for h in self.holds], "steps": self.level_steps,
                  "centre": self.centre, "spread": self.lspread}
        if self.b2 is not None:
            record.update(bill2=self.b2_variant, bill2_turns=self.b2.turns,
                          bill2_raises={j: b.raises for j, b in self.b2.bills.items()},
                          bill2_D_start={j: b.D_start for j, b in self.b2.bills.items()})
        if self.b3 is not None:
            record.update(bill3="r", bill3_Y=self.b3.Y, bill3_turns=self.b3.turns,
                          **({"bill3_out_floor": 1} if self.b3.out_floor else {}),
                          **({"bill3_a4": "st", "bill3_st": {"a": (LB3.ST_A if self.b3.st_trap is None
                                                                   else dict(LB3.ST_A, trap=self.b3.st_trap)),
                                                             "tau0": LB3.ST_TAU0,
                                                             "hold": LB3.ST_HOLD}}
                             if self.b3.a4_form == "st" else {}),
                          **({"bill3_a4": "none"} if self.b3.a4_form == "none" else {}),
                          **({"bill3_a4": "model", "read_model_bundle": self.rm_bundle, "read_model_turns":
                              self.rm.run_turns, "read_model_every": self.rm.every}
                             if self.b3.a4_form == "model" and not self.rm_live else {}),
                          **({"bill3_a4": "model", "read_model_live": 1, "read_model_turns": self.rm.run_turns,
                              "read_model_stretches": [self.rm.n_fine, self.rm.n_coarse],
                              "read_model_fit_iters": [self.rm.iters, self.rm.warm_iters],
                              **({"read_model_closed": self.rm.closed} if self.rm.closed is not None else {})}
                             if self.b3.a4_form == "model" and self.rm_live else {}),
                          **({"read_model_window": self.rm_window}
                             if self.b3.a4_form == "model" and self.rm_window is not None else {}),
                          **({"bill3_st_trap": self.b3.st_trap} if self.b3.st_trap is not None else {}),
                          **({"bill3_owed": self.b3.owed} if self.b3.owed != "decided" else {}),
                          **({"bill3_a3": 1} if self.b3.a3 else {}),
                          **({"bill3_pay": self.b3_pay} if self.b3_pay != "bill" else {}),
                          **({"bill3_probe_price": self.b3.probe_price} if self.b3.probe_price is not None else {}),
                          **({"bill3_m_scope": self.b3.m_scope} if self.b3.m_scope != "all" else {}),
                          **({"bill3_l1_m0_baseline_turns": self.b3.l1_m0_baseline_turns}
                             if self.b3.l1_m0_baseline_turns is not None else {}),
                          bill3_levels=self.b3_levels,
                          bill3_raises={j: b.raises for j, b in self.b3.bills.items()},
                          bill3_room_opens={j: b.opens for j, b in self.b3.bills.items()},
                          bill3_room_adds={j: b.adds for j, b in self.b3.bills.items()},
                          bill3_A1_start={j: b.A1_start for j, b in self.b3.bills.items()})
        if self.slow_loss != "huber":
            record["slow_loss"] = self.slow_loss
        if self.deep_tau is not None:
            record.update(l0_deep_baseline_turns=self.deep_tau, l0_deep_baseline=self.deep_base)
        if self.heads > 1:
            record.update(heads=self.heads, head_prior_scale=self.prior_scale)
        if self.target_rungs:
            record.update(
                target_rungs=1,
                deep_prior_horizon=self.deep_prior_horizon,
                deep_prior_merge=int(self.deep_prior_merge),
                deep_prior_read_model=int(self.deep_prior_read_model),
                deep_ts_turns=self.deep_ts_turns,
                deep_ts_scale=self.deep_ts_scale,
                deep_ts_draws={j: self.deep_learners[j].draws for j in self.b3_levels},
                deep_rung_counts={j: list(self.deep_learners[j].counts) for j in self.b3_levels},
            )
            if self.deep_spread_mode != "global":
                record["deep_spread_mode"] = self.deep_spread_mode
            if self.deep_res_bill != "bill":
                record["deep_res_bill"] = self.deep_res_bill
            if self.deep_res_stay_only:
                record["deep_res_stay_only"] = 1
            if not self.deep_ts_use_slow_features:
                record["deep_ts_use_slow_features"] = 0
            if self.deep_slow_min_scale > 0.0:
                record["deep_slow_min_scale"] = self.deep_slow_min_scale
            if self.deep_ts_eff_turns > 0.0:
                record["deep_ts_eff_turns"] = self.deep_ts_eff_turns
            if self.deep_ts_decay_turns > 0.0:
                record["deep_ts_decay_turns"] = self.deep_ts_decay_turns
            if self.deep_refresh_turns > 0:
                record["deep_refresh_turns"] = self.deep_refresh_turns
            if self.deep_prior_merge_mode != "v1":
                record["deep_prior_merge_mode"] = self.deep_prior_merge_mode
            if self.deep_prior_cap > 0.0:
                record["deep_prior_cap"] = self.deep_prior_cap
            if self.deep_prior_cap_anchor != "zero":
                record["deep_prior_cap_anchor"] = self.deep_prior_cap_anchor
            if self.deep_prior_read_closed != "fixed":
                record["deep_prior_read_closed"] = self.deep_prior_read_closed
            if self.deep_warmup_turns > 0:
                record["deep_warmup_turns"] = self.deep_warmup_turns
            if self.deep_ts_require_signal:
                record["deep_ts_require_signal"] = 1
            if self.deep_ts_joint:
                record["deep_ts_joint"] = 1
        if self.l0_target_rungs:
            record.update(l0_target_rungs=1, zero_mlp=int(self.zero_mlp), l0_draws=self.l0_learner.draws,
                          l0_holds=self.l0_holds, l0_holds_used=len(self.l0_learner.holds), **self.l0s)
        if self.online is not None:
            record.update(online_prices=1, online_final=self.online.telemetry())
        self.emit(record)
        return super().finish(why)
