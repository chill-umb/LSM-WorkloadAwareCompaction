#!/usr/bin/env python3
"""The controller plugin's config for one arm (plan §3 and §5): the flat JSON
object controller/config.h reads, composed from the files that fix each
value, so no value is chosen when an arm starts.

  action bounds (D-18)   ACTION_BOUNDS_FILE: m_min m_max k0_min k0_cap
                         epsilon phi_min alpha kappa_d kappa_a
                         setoptions_min_interval_ms
  Gate N3 settings       CONTROLLER_RULES_FILE: b_max (the prior's clip,
                         H §7)
  the contract (D-13)    beta_w beta_r beta_s of the objective mode at the
                         headline beta* (or, in a diagnostic run only, at
                         --beta-star, one of the beta* the contract
                         reports); c_s; q_bar of the workload family
  prices (18, D-15)      c_w c_f c_blk c_sk c_open (D-21: the controller
                         prices each level's reopens at stage 18's c_open)
  D-16                   config/admission_test.json: k
  cost model 2 (D-23)    the turn_vdn arm only: from a schema-6 prices file
                         (stage 30; cost_model_v2's load_prices), c_cr
                         c_job_<kind> c_st c_ib c_mt c_get0 c_sc0 c_put p_dev
                         lambda n_win and every kappa_b_<type> and
                         kappa_j_<type>_<kind>; the hold arm runs under cost
                         model 1
  turn settings          the turn_vdn arm (controller/turn.h):
                         TURN_SETTINGS_FILE's "plugin" part, every turn_*
                         key but turn_arch (the arm's), push_interval_ms and
                         weights_required; no explore
  turn_decay             the turn arms: --decay (03's DECAY),
                         the decay's feature flag; 0 in a diagnostic run only
  turn_prior             the turn arms: --prior (03's PRIOR, default 0), the
                         L0 prior's feature flag; 1 in a diagnostic run only
  turn_l0_bill           the turn arms: --l0-bill (03's L0_BILL, default 0),
                         the L0 bill's feature flag; 1 in a diagnostic run
                         only, with turn_acting 1 and a trainer whose
                         merge_charge is not "rate"
  turn_compact_floor     the turn arms: --compact-floor (03's COMPACT_FLOOR,
                         default 0), the compact floor's feature flag; 1 in a
                         diagnostic run only
  level_reads            every arm: --level-reads (03's LEVEL_READS, default
                         0), the per-level read log's flag; 1 for the hold
                         and turn arms only. Logging only, so not diagnostic
                         only, and 03 leaves it out of the config's identity
                         (plugin_config_sha256, the fingerprint's pcfg)
  level_reads_ops        the hold arm with level_reads 1 only:
                         --level-reads-ops (03's LEVEL_READS_OPS, config.sh's
                         default 64000, the turn length), its window

Every value missing, or null, in its file is listed and the arm is refused:
the D-18 bounds and the Gate N3 settings are the owner's to preregister, and
q-bar and the prices are measured. For the preflight's smoke runs only,
--placeholders fills each missing value from PLACEHOLDERS and prints which;
those configs exercise the code paths and price nothing.

Prices must be final (PREREGISTRATION D-22 f) unless the run is marked
diagnostic (--diagnostic, or --placeholders): provisional prices (D-22 j)
are then accepted and "provisional prices" is printed on stderr, since the
config itself takes no key the plugin does not read.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import research_objective

PLUGIN_MODES = {"hold": "hold-only", "turn_vdn": "turn"}
# The turn arm (controller/turn.h): the plugin's turn mode with one agent per
# level (turn_arch vdn); every other turn key comes from the "plugin" part of
# the turn settings (config/turn_settings.json), with the weights keys.
TURN_ARMS = {"turn_vdn": "vdn"}
TURN_KEYS = ("turn_ops", "turn_acting", "turn_kappa", "turn_margin",
             "turn_sigma_max", "turn_glide_share", "turn_forecast_turns",
             "turn_guard_owed_bytes", "turn_guard_l0_flushes",
             "turn_safety_l0_flushes", "turn_safety_pending_bytes",
             "turn_k_defer_max", "turn_renew_band", "turn_max_topups",
             "turn_explore_start", "turn_explore_end", "turn_explore_turns",
             "turn_k_rungs", "turn_m_rungs")
TURN_STRING_KEYS = ("turn_arch", "turn_k_rungs", "turn_m_rungs", "turn_periods")
# The level clock's keys (controller/config.h turn_periods): optional, copied
# from the turn settings' "plugin" part when it has them; both or neither.
TURN_OPTIONAL_KEYS = ("turn_periods", "turn_slow_explore_decisions")
# The compact step (controller/config.h turn_compact_step):
# optional, 0 or 1, copied from the turn settings' "plugin" part when it has
# it. 1: L0's compact only steps K one rung down, with no forced merge.
# The guard on added work only (controller/config.h turn_guard_added): the
# same way. 1: compact's drop waits on the owed-work guard only for the work
# the drop itself makes due, not for debt the tree already owes.
# L0's own exploration (controller/config.h turn_l0_explore_own): the same
# way. 1: L0 flips its own coin every turn and the deeper levels share one
# draw among themselves; the plugin refuses it with turn_acting 1.
# No random tries for an untrained deep level (controller/config.h
# turn_deep_explore_trained): the same way. 1: a level from 1 on keeps its
# greedy action (hold) until its own net has trained; only the VDN arm
# (turn_vdn) has a net per level, and it needs turn_acting >= 2.
# Moves scored against hold (controller/config.h turn_hold_ref): the same
# way. 1: each level's net reads output 0 as hold's value and the others as
# each move's difference from hold, in the plugin and the trainer alike, so a
# move never stepped scores hold's value; only the VDN arm (turn_vdn).
TURN_OPTIONAL_FLAGS = ("turn_compact_step", "turn_guard_added", "turn_l0_explore_own",
                       "turn_deep_explore_trained", "turn_hold_ref",
                       "turn_deep_clean_masks")
# Bootstrapped heads for the deep levels (controller/config.h turn_heads,
# turn_head_turns, turn_head_agree; docs/BOOTSTRAPPED_HEADS.md): optional,
# copied from the turn settings' "plugin" part when it has them. turn_heads is
# a whole number >= 1 (1: as before); above 1 it needs the turn_vdn arm, the
# level clock, turn_l0_explore_own 1, turn_deep_explore_trained 0 (or absent)
# and turn_head_turns (a whole number >= 1); turn_head_agree (a share in
# [0, 1]) is optional then. The trainer's head_prior_scale goes with it.
TURN_HEAD_KEYS = ("turn_heads", "turn_head_turns", "turn_head_agree")
# Direct target-rung action space for deep levels (controller/config.h
# turn_target_rungs, turn_deep_switch_margin): optional, copied from the turn
# settings' "plugin" part when present. Needs turn_vdn, turn_acting >= 2,
# turn_periods, decay 0, turn_heads 1.
TURN_TARGET_RUNG_KEYS = ("turn_target_rungs", "turn_deep_switch_margin")
# Direct target-rung action space for L0 (controller/config.h
# turn_l0_target_rungs, turn_l0_switch_margin): optional, copied from the turn
# settings' "plugin" part when present. Needs turn_vdn, turn_periods, decay 0,
# turn_heads 1, prior 0, l0_bill 0, and turn_acting 1 with turn_target_rungs 0
# or turn_acting >= 2 with turn_target_rungs 1 (its weights hold no network).
TURN_L0_TARGET_RUNG_KEYS = ("turn_l0_target_rungs", "turn_l0_switch_margin")


def head_keys(learner: dict, config: dict, clock: list) -> None:
    """The heads keys of the turn settings' "plugin" part into `config`,
    checked (ValueError)."""
    heads, turns, agree = (learner.get(k) for k in TURN_HEAD_KEYS)

    def whole(v):
        return type(v) is int and v >= 1
    if heads is None:
        if turns is not None or agree is not None:
            raise ValueError("turn_head_turns and turn_head_agree need turn_heads above 1")
        return
    if not whole(heads):
        raise ValueError(f"the turn settings' turn_heads must be a whole number >= 1, got {heads!r}")
    config["turn_heads"] = heads
    if heads == 1:
        if turns is not None or agree is not None:
            raise ValueError("turn_head_turns and turn_head_agree need turn_heads above 1")
        return
    if config["turn_arch"] != "vdn" or not clock:
        raise ValueError("turn_heads above 1 needs the turn_vdn arm and the level clock (turn_periods)")
    if config.get("turn_l0_explore_own") != 1 or config.get("turn_deep_explore_trained") == 1:
        raise ValueError("turn_heads above 1 needs turn_l0_explore_own 1 and turn_deep_explore_trained 0: "
                         "L0 keeps its coin, the heads replace the deep levels' tries")
    if not whole(turns):
        raise ValueError(f"turn_heads above 1 needs turn_head_turns, a whole number >= 1, got {turns!r}")
    config["turn_head_turns"] = turns
    if agree is not None:
        if isinstance(agree, bool) or not isinstance(agree, (int, float)) or not 0 <= agree <= 1:
            raise ValueError(f"turn_head_agree is a share in [0, 1], got {agree!r}")
        config["turn_head_agree"] = agree


def target_rung_keys(learner: dict, config: dict, clock: list, decay: int | None) -> None:
    """The direct target-rung keys of the turn settings' "plugin" part into
    `config`, checked (ValueError)."""
    tr, margin = (learner.get(k) for k in TURN_TARGET_RUNG_KEYS)
    if tr is None:
        if margin is not None:
            raise ValueError("turn_deep_switch_margin needs turn_target_rungs 1")
        return
    if isinstance(tr, bool) or tr not in (0, 1):
        raise ValueError(f"the turn settings' turn_target_rungs must be 0 or 1, got {tr!r}")
    config["turn_target_rungs"] = int(tr)
    if tr == 0:
        if margin is not None:
            raise ValueError("turn_deep_switch_margin needs turn_target_rungs 1")
        return
    if config["turn_arch"] != "vdn" or config.get("turn_acting") in (None, 1) or int(config["turn_acting"]) < 2:
        raise ValueError("turn_target_rungs 1 needs the turn_vdn arm and turn_acting >= 2")
    if not clock:
        raise ValueError("turn_target_rungs 1 needs the level clock (turn_periods)")
    if decay != 0:
        raise ValueError("turn_target_rungs 1 needs decay 0")
    if config.get("turn_heads", 1) != 1:
        raise ValueError("turn_target_rungs 1 needs turn_heads 1")
    if margin is not None:
        if isinstance(margin, bool) or not isinstance(margin, (int, float)) or not math.isfinite(margin) or margin < 0:
            raise ValueError(f"turn_deep_switch_margin must be a finite number >= 0, got {margin!r}")
        config["turn_deep_switch_margin"] = float(margin)


def l0_target_rung_keys(learner: dict, config: dict, clock: list, decay: int | None,
                        prior: int | None, l0_bill: int | None) -> None:
    """The L0 target-rung keys of the turn settings' "plugin" part into
    `config`, checked (ValueError)."""
    on, margin = (learner.get(k) for k in TURN_L0_TARGET_RUNG_KEYS)
    if on is None:
        if margin is not None:
            raise ValueError("turn_l0_switch_margin needs turn_l0_target_rungs 1")
        return
    if isinstance(on, bool) or on not in (0, 1):
        raise ValueError(f"the turn settings' turn_l0_target_rungs must be 0 or 1, got {on!r}")
    config["turn_l0_target_rungs"] = int(on)
    if on == 0:
        if margin is not None:
            raise ValueError("turn_l0_switch_margin needs turn_l0_target_rungs 1")
        return
    if config["turn_arch"] != "vdn":
        raise ValueError("turn_l0_target_rungs 1 needs the turn_vdn arm")
    if not clock:
        raise ValueError("turn_l0_target_rungs 1 needs the level clock (turn_periods)")
    if decay != 0:
        raise ValueError("turn_l0_target_rungs 1 needs decay 0")
    if config.get("turn_heads", 1) != 1:
        raise ValueError("turn_l0_target_rungs 1 needs turn_heads 1")
    if prior not in (None, 0):
        raise ValueError("turn_l0_target_rungs 1 needs prior 0")
    if l0_bill not in (None, 0):
        raise ValueError("turn_l0_target_rungs 1 needs l0_bill 0")
    acting = config.get("turn_acting")
    deep = config.get("turn_target_rungs", 0) == 1
    if acting is not None and not ((int(acting) == 1 and not deep) or (int(acting) >= 2 and deep)):
        raise ValueError("turn_l0_target_rungs 1 needs turn_acting 1 with turn_target_rungs 0, "
                         "or turn_acting >= 2 with turn_target_rungs 1: its weights hold no network")
    if margin is not None:
        if isinstance(margin, bool) or not isinstance(margin, (int, float)) or not math.isfinite(margin) or margin < 0:
            raise ValueError(f"turn_l0_switch_margin must be a finite number >= 0, got {margin!r}")
        config["turn_l0_switch_margin"] = float(margin)


# The device prices controller/config.cc reads, c_open among them since
# PREREGISTRATION D-21 (resolving D-20 §2g): measured by stage 18, never a
# default; only the preflight's smoke runs fill a missing one.
PLUGIN_PRICES = ("c_w", "c_f", "c_blk", "c_sk", "c_open")
BOUND_KEYS = ("m_min", "m_max", "k0_min", "k0_cap", "epsilon", "phi_min",
              "alpha", "kappa_d", "kappa_a", "setoptions_min_interval_ms")
# Smoke values only, never measured arms. Bounds are D-18's option A, k0_cap
# its rule at the default base (16 MiB) and write buffer (2 MiB), and q-bar
# and the device prices are round numbers of the right order. The SetOptions
# cap must stay below the fastest level's control interval or ACT-3 fails by
# design; 10 ms leaves a wide margin.
PLACEHOLDERS = {
    "m_min": 0.5, "m_max": 2.0, "k0_min": 2, "k0_cap": 8, "epsilon": 0.1,
    "phi_min": 0.55, "alpha": 1.5, "kappa_d": 0.25, "kappa_a": 1.0,
    "setoptions_min_interval_ms": 10, "b_max": 1.0, "q_bar": 50000.0,
    "c_w": 1e-14, "c_f": 1e-12, "c_blk": 1e-11, "c_sk": 1e-11, "c_open": 1e-10,
    "push_interval_ms": 1000, "weights_required": 0,
    "seed": 1,
}


def online_seed_prices(contract: dict) -> dict:
    """--online-prices (zero calibration): a schema-6
    record of the online estimator's seeds (rl_agent/learner/online_prices.py)
    in money at the contract's core price, provisional, so the plugin's
    config validates unchanged; the trainer prices every turn from the run's
    own host log (trainer setting online_prices 1)."""
    import cost_model_v2
    rl_agent = str(Path(__file__).resolve().parents[3] / "rl_agent")
    if rl_agent not in sys.path:
        sys.path.insert(0, rl_agent)
    from learner import online_prices as OP
    p = contract["prices"]["price_per_core_second"]
    S = OP.SEED_CORE_SECONDS
    kinds = ("flush", "l0", "deep")

    def kappa(x: str, k: str) -> float:
        unit = OP.KAPPA_OF_TYPE[x]
        return OP.SEED_KAPPA[unit] if unit is not None and k in kinds else 0.0
    return {
        "schema": 6, "cost_model": 2, "kind": "online_seed", "price_per_core_second": p,
        **{key: S[x] * p for x, key in cost_model_v2.BASE_PRICE.items()},
        "c_w": S["c_w"] * p, "c_cr": 0.0,
        "job_prices": {k: S["job_" + k] * p for k in cost_model_v2.KINDS},
        "kappa": {"lambda": 0.0, "B": {x: 0.0 for x in cost_model_v2.STEP_TYPES},
                  "J": {x: {k: kappa(x, k) for k in cost_model_v2.KINDS}
                        for x in cost_model_v2.STEP_TYPES}},
        "n_win": 1000, "reopen_timer": {"seconds_per_reopen": S["reopen"]},
        "c_s": contract["prices"]["storage_price_per_byte_second"],
    }


def cost_model_2_keys(record: dict) -> dict:
    """Cost model 2's plugin keys from a schema-6 prices record, checked by
    the evaluator's loader (ValueError otherwise), so the plugin, the
    trainer and 04 price with one set of values."""
    import cost_model_v2
    p = cost_model_v2.load_prices(record)
    keys = {"c_cr": p.c_cr, "c_st": p.base["step"], "c_ib": p.base["iblock"],
            "c_mt": p.base["memtable"], "c_get0": p.base["get0"],
            "c_sc0": p.base["scan0"], "c_put": p.base["put"],
            "p_dev": p.p_dev, "lambda": p.lam, "n_win": p.n_win}
    for kind in cost_model_v2.KINDS:
        keys[f"c_job_{kind}"] = p.job[kind]
    for x in cost_model_v2.STEP_TYPES:
        keys[f"kappa_b_{x}"] = p.kappa_b[x]
        for kind in cost_model_v2.KINDS:
            keys[f"kappa_j_{x}_{kind}"] = p.kappa_j[x][kind]
    return keys


def _value(source: dict, key: str, where: str, missing: list[str]):
    value = source.get(key)
    if value is None:
        missing.append(f"{key} ({where})")
    return value


def compose(arm: str, objective_mode: str, family: str, *, bounds: dict,
            settings: dict, contract: dict, prices: dict | None,
            admission: dict, decision_log: str, transition_log: str,
            placeholders: bool = False, diagnostic: bool = False,
            learner: dict | None = None, weights_path: str | None = None,
            seed: int | None = None,
            beta_star: float | None = None,
            q_bar_standin: float | None = None,
            apply_at_op: int | None = None, apply_m: str | None = None,
            apply_k0: int | None = None, apply_schedule: str | None = None,
            hold_k0_cap: int | None = None,
            decay: int | None = None,
            prior: int = 0, l0_bill: int = 0, compact_floor: int = 0,
            trainer: dict | None = None, level_reads: int = 0,
            level_reads_ops: int | None = None) -> tuple[dict, list[str]]:
    """The config, and the keys filled from PLACEHOLDERS (only when asked;
    otherwise a missing value raises ValueError naming every one).
    Provisional prices only for a diagnostic run (D-22 j). The turn_vdn
    arm needs a schema-6 prices file (cost model 2), the turn settings and
    the weights path; its seed is the arm's. beta_star other
    than the headline only for a diagnostic run, and only one the contract
    reports (so that 04 scores the run at the beta* it ran under). A
    scheduled change (apply_at_op with apply_m, optionally apply_k0: the
    step-response arm, owner 2026-10-07), or a schedule of several
    (apply_schedule, owner 2026-10-21), is for the hold arm in a diagnostic
    run only, and so is hold_k0_cap: the K bound the hold arm's scheduled
    triggers are checked against, in place of D-18's (hold-only never acts,
    so the bound reaches nothing else). decay, the turn arms' only and
    required there: 1 the anchors decay toward native, 0 they stay where the
    agent set them, which breaks ACT-5 and so is for a diagnostic run only.
    prior, the turn arms' only: 1 L0's choice starts from the October L0
    formula (controller/prior.h L0TurnPrior), not yet preregistered, so a
    diagnostic run only; 0 (the default) the net's scores alone. l0_bill,
    the turn arms' only: 1 each turn line logs L0's read counts and the
    trainer's reward is L0's own bill, for L0 alone (turn_acting 1) and with
    the trainer settings' merge_charge not "rate" (trainer: the settings
    file's "trainer" part); compact_floor, the turn arms' only: 1 L0's mask
    blocks compact at the lowest K rung. Both are not yet preregistered: 1
    in a diagnostic run only; 0 (the default) as before. level_reads, every
    arm's key: 1 (the hold and turn arms only) the plugin logs every level's
    read counts per turn, or for the hold arm per level_reads_ops operations
    (required then, and refused anywhere else); logging only, so any run may
    set it; 0 (the default) as before."""
    if arm not in PLUGIN_MODES:
        raise ValueError(f"no plugin mode for arm {arm!r}")
    if decay is not None and arm not in TURN_ARMS:
        raise ValueError(f"decay is for the turn arms, not {arm!r}")
    if decay is not None and (isinstance(decay, bool) or decay not in (0, 1)):
        raise ValueError(f"decay must be 0 or 1; got {decay!r}")
    if decay == 0 and not diagnostic:
        raise ValueError("decay 0 (no anchor decay) breaks ACT-5: a "
                         "diagnostic run only")
    if isinstance(prior, bool) or prior not in (0, 1):
        raise ValueError(f"prior must be 0 or 1; got {prior!r}")
    if prior == 1 and arm not in TURN_ARMS:
        raise ValueError(f"prior is for the turn arms, not {arm!r}")
    if prior == 1 and not diagnostic:
        raise ValueError("prior 1 (the L0 prior) is not preregistered: a "
                         "diagnostic run only")
    for name, flag, what in (("l0_bill", l0_bill, "the L0 bill"),
                             ("compact_floor", compact_floor, "the compact floor")):
        if isinstance(flag, bool) or flag not in (0, 1):
            raise ValueError(f"{name} must be 0 or 1; got {flag!r}")
        if flag == 1 and arm not in TURN_ARMS:
            raise ValueError(f"{name} is for the turn arms, not {arm!r}")
        if flag == 1 and not diagnostic:
            raise ValueError(f"{name} 1 ({what}) is not preregistered: a "
                             "diagnostic run only")
    if l0_bill == 1 and (trainer or {}).get("merge_charge") == "rate":
        raise ValueError("l0_bill 1 charges each L0 merge whole as it "
                         "finishes; the trainer settings' merge_charge "
                         "\"rate\" contradicts it")
    if isinstance(level_reads, bool) or level_reads not in (0, 1):
        raise ValueError(f"level_reads must be 0 or 1; got {level_reads!r}")
    if level_reads == 1 and arm != "hold" and arm not in TURN_ARMS:
        raise ValueError(f"level_reads is for the hold and turn arms, not {arm!r}")
    windowed = arm == "hold" and level_reads == 1
    if level_reads_ops is not None and not windowed:
        raise ValueError("level_reads_ops is for the hold arm with level_reads 1 "
                         "(a turn arm's window is its turn)")
    if windowed and (isinstance(level_reads_ops, bool) or
                     not isinstance(level_reads_ops, int) or level_reads_ops < 1000):
        raise ValueError("the hold arm's level_reads 1 needs level_reads_ops, a "
                         f"whole number >= 1000; got {level_reads_ops!r}")
    schedule = scheduled_change(arm, diagnostic, apply_at_op, apply_m,
                                apply_k0, apply_schedule)
    missing: list[str] = []
    config: dict = {"mode": PLUGIN_MODES[arm],
                    "decision_log": decision_log,
                    "transition_log": transition_log,
                    "cost_model": 2 if arm in TURN_ARMS else 1,
                    "level_reads": level_reads}
    if windowed:
        config["level_reads_ops"] = level_reads_ops
    for key in BOUND_KEYS:
        config[key] = _value(bounds, key, "D-18 action bounds", missing)
    if hold_k0_cap is not None:
        if arm != "hold" or not diagnostic:
            raise ValueError("hold_k0_cap is for the hold arm in a diagnostic "
                             "run only")
        if (isinstance(hold_k0_cap, bool) or not isinstance(hold_k0_cap, int)
                or hold_k0_cap < 2):
            raise ValueError(f"hold_k0_cap must be a whole number >= 2; got "
                             f"{hold_k0_cap!r}")
        config["k0_cap"] = hold_k0_cap
        missing = [m for m in missing if not m.startswith("k0_cap ")]
    config["b_max"] = _value(settings, "b_max", "Gate N3 settings", missing)

    headline = contract["objective"]["headline_beta_star"]
    if beta_star is not None and float(beta_star) != float(headline):
        reported = contract["objective"]["reported_beta_star"]
        if float(beta_star) not in [float(b) for b in reported]:
            raise ValueError(f"beta* {beta_star:g} is not one the contract "
                             f"reports ({reported})")
        if not diagnostic:
            raise ValueError(f"beta* {beta_star:g} is not the headline "
                             f"({headline}): a diagnostic run only")
    weights = research_objective.mode_weights(
        contract, objective_mode, headline if beta_star is None else beta_star)
    config.update(beta_w=weights[0], beta_r=weights[1], beta_s=weights[2])
    config["q_bar"] = research_objective.reference_rate(contract, family)
    if q_bar_standin is not None:
        # The contract's q-bar is still open (D-29 §6): a diagnostic run may
        # price with a stated stand-in (50k in every exploratory check since
        # 2026-10-30), never over a value the contract has.
        if not diagnostic:
            raise ValueError("a q-bar stand-in is for a diagnostic run only")
        if config["q_bar"] is not None:
            raise ValueError("the contract has a q-bar; no stand-in")
        if not (isinstance(q_bar_standin, (int, float)) and q_bar_standin > 0):
            raise ValueError(f"q-bar stand-in must be positive; got {q_bar_standin!r}")
        config["q_bar"] = float(q_bar_standin)
    if config["q_bar"] is None:
        missing.append(f"q_bar (contract reference_rate.{family}, D-14 §2)")
    if prices is None:
        for key in PLUGIN_PRICES:
            config[key] = None
            missing.append(f"{key} (prices file, stage 18)")
        config["c_s"] = contract["prices"]["storage_price_per_byte_second"]
    else:
        # As 04 (D-15 §3a, D-20, D-22): priced per core-second, reopens
        # apart, final unless the run is diagnostic.
        checked = research_objective.checked_prices(
            prices, contract, provisional_ok=diagnostic or placeholders)
        config.update({key: checked[key] for key in (*PLUGIN_PRICES, "c_s")})
    config["k"] = admission["k"]
    if arm in TURN_ARMS:
        if prices is None:
            raise ValueError(f"the {arm} arm needs a schema-6 prices file "
                             "(cost model 2, stage 30)")
        if prices.get("schema") != 6:
            raise ValueError(f"the {arm} arm needs cost model 2's prices: "
                             f"schema 6, not {prices.get('schema')!r}")
        config.update(cost_model_2_keys(prices))
        learner = learner or {}
        if seed is None:
            missing.append("seed (the arm's)")
        config["seed"] = seed
        if not weights_path:
            missing.append("weights_path (the arm's)")
        config["weights_path"] = weights_path
        for key in ("push_interval_ms", "weights_required"):
            config[key] = _value(learner, key, "turn settings", missing)
        config["turn_arch"] = TURN_ARMS[arm]
        for key in TURN_KEYS:
            config[key] = _value(learner, key, "turn settings", missing)
        clock = [key for key in TURN_OPTIONAL_KEYS if (learner or {}).get(key) is not None]
        if clock and len(clock) != len(TURN_OPTIONAL_KEYS):
            raise ValueError("the turn settings need both or neither of "
                             f"{', '.join(TURN_OPTIONAL_KEYS)}; got {', '.join(clock)}")
        for key in clock:
            config[key] = learner[key]
        for key in TURN_OPTIONAL_FLAGS:
            flag = (learner or {}).get(key)
            if flag is None:
                continue
            if isinstance(flag, bool) or flag not in (0, 1):
                raise ValueError(f"the turn settings' {key} must be 0 or 1, got {flag!r}")
            config[key] = int(flag)
        if config.get("turn_l0_explore_own") == 1 and config.get("turn_acting") == 1:
            raise ValueError("turn_l0_explore_own 1 (L0's own exploration) needs "
                             "turn_acting >= 2: with L0 alone there is no deep draw")
        if config.get("turn_deep_explore_trained") == 1 and (
                config.get("turn_acting") == 1 or config["turn_arch"] != "vdn"):
            raise ValueError("turn_deep_explore_trained 1 (no random tries for an untrained "
                             "deep level) needs turn_acting >= 2 and the turn_vdn arm: "
                             "only it has a net per level")
        if config.get("turn_hold_ref") == 1 and config["turn_arch"] != "vdn":
            raise ValueError("turn_hold_ref 1 (moves scored against hold) needs the "
                             "turn_vdn arm: only its outputs are per-level values")
        head_keys(learner or {}, config, clock)
        target_rung_keys(learner or {}, config, clock, decay)
        if clock and decay != 0:
            raise ValueError("turn_periods (the level clock) needs decay 0: "
                             "a held level keeps its setting")
        if decay is None:
            missing.append("turn_decay (the arm's DECAY: 1 or 0)")
        config["turn_decay"] = decay
        config["turn_prior"] = prior
        config["turn_l0_bill"] = l0_bill
        l0_target_rung_keys(learner or {}, config, clock, decay, prior, l0_bill)
        config["turn_compact_floor"] = compact_floor
        # The L0 bill is L0's alone: deeper levels' bills are not built.
        if l0_bill == 1 and config.get("turn_acting") is not None \
                and config["turn_acting"] != 1:
            raise ValueError("l0_bill 1 (the L0 bill) needs turn_acting "
                             f"1 (L0 alone); the turn settings have "
                             f"{config['turn_acting']!r}")

    filled: list[str] = []
    if missing and placeholders:
        for key, value in list(config.items()):
            if value is None:
                if key not in PLACEHOLDERS:
                    raise ValueError(f"{key} has no smoke placeholder")
                config[key] = PLACEHOLDERS[key]
                filled.append(key)
        missing = []
    if missing:
        raise ValueError(f"the {arm} arm's plugin config lacks: " +
                         "; ".join(missing))
    config.update(schedule)
    for key, value in config.items():
        if key.endswith("_log") or key in ("mode", "weights_path",
                                           "apply_m", "apply_schedule",
                                           *TURN_STRING_KEYS):
            if key in TURN_STRING_KEYS and not isinstance(value, str):
                raise ValueError(f"{key} must be a string; got {value!r}")
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or
                not math.isfinite(value)):
            raise ValueError(f"{key} must be a finite number; got {value!r}")
    return config, sorted(filled)


def check_vector(apply_m: str, where: str = "apply_m") -> None:
    """A scheduled multiplier vector: ":"-separated, finite and positive,
    L0's 1 (the plugin checks the bounds and the length)."""
    try:
        values = [float(x) for x in apply_m.split(":")]
    except ValueError:
        raise ValueError(f"{where} must be ':'-separated numbers; got {apply_m!r}") from None
    if not all(math.isfinite(v) and v > 0 for v in values) or values[0] != 1:
        raise ValueError(f"{where} needs finite positive values and L0's 1; got {apply_m!r}")


def check_schedule(schedule: str) -> None:
    """apply_schedule: ";"-separated "op|m|k0" entries, each op a positive
    whole number above the one before, m as apply_m, k0 0 (keep the
    trigger) or a positive whole number (controller/config.cc
    ParseSchedule; the plugin checks k0 against its bounds)."""
    last = 0
    for number, entry in enumerate(schedule.split(";"), 1):
        parts = entry.split("|")
        if len(parts) != 3:
            raise ValueError(f"apply_schedule entry {number}: {entry!r} is not op|m|k0")
        op, m, k0 = parts
        if not op.isdigit() or int(op) <= last:
            raise ValueError(f"apply_schedule entry {number}: op {op!r} must be a "
                             f"positive whole number above {last}")
        last = int(op)
        check_vector(m, f"apply_schedule entry {number}'s m")
        if not k0.isdigit():
            raise ValueError(f"apply_schedule entry {number}: k0 {k0!r} must be 0 "
                             "or a positive whole number")


def scheduled_change(arm: str, diagnostic: bool, apply_at_op: int | None,
                     apply_m: str | None, apply_k0: int | None,
                     apply_schedule: str | None = None) -> dict:
    """The hold arm's scheduled change as config keys ({} when none): at the
    first poll at or after operation apply_at_op the plugin applies apply_m
    (":"-separated, one value per level, L0's 1) and apply_k0, once, then
    holds (controller/config.h); or apply_schedule, several such changes in
    order. The plugin checks the bounds and the length against the host."""
    if (apply_at_op is None and apply_m is None and apply_k0 is None
            and apply_schedule is None):
        return {}
    if arm != "hold":
        raise ValueError(f"the {arm} arm takes no scheduled change: hold only")
    if not diagnostic:
        raise ValueError("a scheduled change is for a diagnostic run only")
    if apply_schedule is not None:
        if apply_at_op is not None or apply_m is not None or apply_k0 is not None:
            raise ValueError("apply_schedule replaces apply_at_op, apply_m and "
                             "apply_k0")
        check_schedule(apply_schedule)
        return {"apply_schedule": apply_schedule}
    if apply_at_op is None or apply_m is None:
        raise ValueError("a scheduled change needs apply_at_op and apply_m")
    if isinstance(apply_at_op, bool) or not isinstance(apply_at_op, int) or apply_at_op < 1:
        raise ValueError(f"apply_at_op must be a positive integer; got {apply_at_op!r}")
    check_vector(apply_m)
    out = {"apply_at_op": apply_at_op, "apply_m": apply_m}
    if apply_k0 is not None:
        if isinstance(apply_k0, bool) or not isinstance(apply_k0, int) or apply_k0 < 1:
            raise ValueError(f"apply_k0 must be a positive integer; got {apply_k0!r}")
        out["apply_k0"] = apply_k0
    return out


def learner_values(settings: dict) -> dict:
    """The plugin's turn keys: the turn settings' "plugin" part."""
    return dict(settings.get("plugin") or {})


def _load(path: Path | None, what: str) -> dict:
    """A JSON object, or {} when the file does not exist (every value it
    holds is then reported missing)."""
    if path is None or not path.exists():
        return {}
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError(f"{what} {path} is not a JSON object")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--arm", required=True, choices=sorted(PLUGIN_MODES))
    parser.add_argument("--objective-mode", required=True,
                        choices=research_objective.MODES)
    parser.add_argument("--family", required=True)
    parser.add_argument("--bounds", type=Path, required=True)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--prices", type=Path,
                        help="the prices file (required unless --online-prices)")
    parser.add_argument("--online-prices", action="store_true",
                        help="the turn arms only: the online estimator's seed prices in "
                             "place of a prices file (the trainer, online_prices 1, prices "
                             "every turn live); diagnostic runs only")
    parser.add_argument("--admission", type=Path, required=True)
    parser.add_argument("--decision-log", required=True)
    parser.add_argument("--transition-log", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--placeholders", action="store_true",
                        help="preflight smoke runs only")
    parser.add_argument("--diagnostic", action="store_true",
                        help="a run marked diagnostic: provisional prices "
                             "are accepted (D-22 j)")
    parser.add_argument("--learner-settings", type=Path,
                        help="the turn_vdn arm's turn settings (its \"plugin\" "
                             "part: turn_*, push_interval_ms, weights_required)")
    parser.add_argument("--weights-path", help="the turn_vdn arm's weights file")
    parser.add_argument("--seed", type=int, help="the turn_vdn arm's seed")
    parser.add_argument("--beta-star", type=float,
                        help="the priority modes' beta* (default the "
                             "contract's headline); another reported beta* "
                             "only with --diagnostic")
    parser.add_argument("--q-bar-standin", type=float,
                        help="diagnostic only, while the contract's q-bar is "
                             "open: the reference rate to price with")
    parser.add_argument("--apply-at-op", type=int,
                        help="hold arm, diagnostic only: the operation at or "
                             "after which the scheduled change is applied")
    parser.add_argument("--apply-m",
                        help="the scheduled multipliers, ':'-separated, one "
                             "per level (L0's 1)")
    parser.add_argument("--apply-k0", type=int,
                        help="the scheduled L0 trigger (default: keep it)")
    parser.add_argument("--apply-schedule",
                        help="hold arm, diagnostic only, in place of the three "
                             "above: several changes, ';'-separated "
                             "'op|m|k0' entries (k0 0: keep the trigger)")
    parser.add_argument("--hold-k0-cap", type=int,
                        help="hold arm, diagnostic only: k0_cap in place of "
                             "D-18's (the scheduled triggers' bound)")
    parser.add_argument("--decay", type=int, choices=(0, 1),
                        help="the turn arms only, required there: 1 the "
                             "anchors decay toward native, 0 they stay where "
                             "the agent set them (diagnostic only)")
    parser.add_argument("--prior", type=int, choices=(0, 1), default=0,
                        help="the turn arms only: 1 L0's choice starts from "
                             "the October L0 formula (diagnostic only); "
                             "0 (default) the net's scores alone")
    parser.add_argument("--l0-bill", type=int, choices=(0, 1), default=0,
                        help="the turn arms only: 1 the reward is L0's own "
                             "bill, L0 alone (turn_acting 1; diagnostic "
                             "only); 0 (default) the whole turn's J")
    parser.add_argument("--compact-floor", type=int, choices=(0, 1), default=0,
                        help="the turn arms only: 1 L0's compact is masked "
                             "at the lowest K rung (diagnostic only); 0 "
                             "(default) as before")
    parser.add_argument("--level-reads", type=int, choices=(0, 1), default=0,
                        help="the hold and turn arms only: 1 the plugin logs "
                             "every level's read counts per window (logging "
                             "only); 0 (default) as before")
    parser.add_argument("--level-reads-ops", type=int,
                        help="the hold arm with --level-reads 1, required "
                             "there: its window in operations (03's "
                             "LEVEL_READS_OPS)")
    args = parser.parse_args()
    try:
        learner_file = _load(args.learner_settings, "learner settings")
        contract, _ = research_objective.load_contract()
        if args.online_prices:
            if args.prices is not None:
                raise ValueError("--online-prices takes no --prices: the trainer prices live")
            if args.arm not in TURN_ARMS:
                raise ValueError(f"--online-prices is for the turn arms, not {args.arm}")
            if not args.diagnostic:
                raise ValueError("--online-prices: a diagnostic run only (its seed prices "
                                 "are provisional, D-22 j)")
            prices = online_seed_prices(contract)
        elif args.prices is None:
            raise ValueError("--prices is required (or --online-prices)")
        else:
            prices = (json.loads(args.prices.read_text())
                      if args.prices.exists() else None)
        config, filled = compose(
            args.arm, args.objective_mode, args.family,
            bounds=_load(args.bounds, "action bounds"),
            settings=_load(args.settings, "Gate N3 settings"),
            contract=contract, prices=prices,
            admission=json.loads(args.admission.read_text()),
            decision_log=args.decision_log,
            transition_log=args.transition_log,
            placeholders=args.placeholders, diagnostic=args.diagnostic,
            learner=learner_values(learner_file),
            weights_path=args.weights_path, seed=args.seed,
            beta_star=args.beta_star, q_bar_standin=args.q_bar_standin,
            apply_at_op=args.apply_at_op, apply_m=args.apply_m,
            apply_k0=args.apply_k0, apply_schedule=args.apply_schedule,
            hold_k0_cap=args.hold_k0_cap, decay=args.decay, prior=args.prior,
            l0_bill=args.l0_bill, compact_floor=args.compact_floor,
            trainer=learner_file.get("trainer", learner_file),
            level_reads=args.level_reads, level_reads_ops=args.level_reads_ops)
    except (ValueError, KeyError, OSError, json.JSONDecodeError) as error:
        print(f"[plugin_config] refused: {error}", file=sys.stderr)
        return 1
    if args.online_prices:
        print("[plugin_config] online prices: seed prices in the config; the trainer "
              "prices every turn from the host log", file=sys.stderr)
    elif prices is not None and not research_objective.prices_final(prices, contract):
        print(f"[plugin_config] provisional prices ({args.prices}; D-22 j): "
              "a diagnostic run only", file=sys.stderr)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n")
    if filled:
        print(f"[plugin_config] SMOKE ONLY, placeholders for: "
              f"{', '.join(filled)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
