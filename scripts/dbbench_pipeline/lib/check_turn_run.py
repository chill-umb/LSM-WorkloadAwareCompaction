#!/usr/bin/env python3
"""A turn arm's learner criteria (controller/turn.h; the preflight's step 6),
from its result directory:

  pushes  weight versions the turn trainer wrote (turn_trainer_summary.json)
          and those the plugin loaded (its "turn_weights" lines)
  ARCH-1  learning health: every score the plugin logged and every training
          loss the trainer logged is finite
  ARCH-6  C++ inference against Python: each turn line chosen with weights
          version v is recomputed from the archived weights/turn.v<v>.bin and
          the line's own inputs (rl_agent/learner/turn_weights.py forward,
          which follows turn.cc); every score must agree to 1e-9 (relative)
          and every level's greedy allowed action must be the logged one
          (with the L0 prior on, turn_prior, of L0's scores less the logged
          prior over the weights' spread, which must be the logged
          prior_spread)
  l0_bill the L0 bill's records (turn_l0_bill): on, every turn line carries
          "l0_read" with each count a whole number >= 0, and every trainer
          turn line's J_reward is its bill_read plus bill_merge (>= 0) plus
          its bill_written (>= 0; the trainer's l0_bill_written, absent: 0)
          plus its bill_deep (>= 0; the trainer's l0_bill_deep, absent: 0;
          present exactly when bill_deep_levels is, whose parts are each
          >= 0 and sum to it) plus its bill_debt (any sign; bill Z, the
          trainer's l0_bill_z, absent: 0; present exactly when
          bill_debt_levels and debt are, and only beside bill_deep: three
          ledger changes that sum to it and the three balances after the
          turn, which differ from the turn before's by those changes
          wherever both turns have a line; its "tree", the rebuilt sizes of
          L0..L4, is five finite numbers wherever it is present; its
          "debt_carry", the trainer's l0_bill_z_carry 0, and its "debt_l3",
          the trainer's l0_bill_z_l3 0, are 0 and only beside those changes),
          bill_read being beta_r times its turn's L0 read counts at the
          config's prices (rl_agent/learner/prices.py l0_read_cost); off, no
          turn line carries the block and no trainer line a bill, except the
          level-bill trainer's own bill N for L0 (level_bills.py: the plugin
          keeps turn_l0_bill 0 and the trainer labels each such line
          "l0_bill": "N")
  level_reads  the per-level read log (the config's level_reads; 03's
          LEVEL_READS; level_reads.py): on, every turn line, the drain's
          too, carries "level_reads", a list of one whole number >= 0 per
          level for each of the eight counters; the turns tile the run from
          the plugin's start (measure_start, exactly) to the final line at
          the drain; per level and counter the turns' totals are the host
          log's measure_start..drain_start counters within
          level_reads.REL_TOL (0.1%) or ABS_TOL counts; with turn_l0_bill on
          too, every line's L0 entries are its l0_read and hidden_steps[1]
          its l1_hidden_steps. Off: no line carries it, and with none the
          check is not reported (the report is as before)
  c_set   the SetOptions call's price, measured (the turn reward's change
          price): the accepted apply lines' wall time (apply_us) at the
          price per core-second, plus, with --options-bytes, the OPTIONS
          file RocksDB writes at c_w per byte; reported, not judged

--strict (the preflight) exits 1 when pushes, ARCH-1, ARCH-6, l0_bill or
level_reads fails.

  check_turn_run.py --result <arm dir> --prices <schema-6 prices> \\
      [--options-bytes N] [--min-pushes 3] [--strict] [--output report.json]
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "rl_agent"))

from learner import turn_weights as TW  # noqa: E402
from learner.prices import L0_READ_KEYS, from_plugin_config, l0_read_cost  # noqa: E402

import host_log  # noqa: E402
import level_reads  # noqa: E402

TOLERANCE = 1e-9


def read_jsonl(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def greedy(scores: list, masks: list) -> list:
    """turn.cc Greedy: the best allowed action, a tie to the lowest index."""
    out = []
    for level, mask in enumerate(masks):
        best = 0
        if level < len(scores):
            for a in range(1, TW.N_ACTIONS):
                if mask[a] and scores[level][a] > scores[level][best]:
                    best = a
        out.append(TW.ACTIONS[best])
    return out


def _close_list(ours: list, theirs) -> bool:
    """Python's scores against the plugin's logged ones, within TOLERANCE."""
    return (isinstance(theirs, list) and len(theirs) == len(ours) and
            all(isinstance(b, (int, float)) and not isinstance(b, bool) and
                math.isclose(a, b, rel_tol=TOLERANCE, abs_tol=TOLERANCE)
                for a, b in zip(ours, theirs)))


def _direction(pick, now) -> str:
    return "expand" if pick > now else "compact" if pick < now else "hold"


def rltw4_turn(r: dict, w, acting: int, switch_margin: float, l0_switch_margin: float) -> tuple:
    """(scores right, choices right) of one turn under an RLTW0004 file: no
    nets; L0's rung scores are the file's biases, the pick is
    pick_target_rung's with turn_l0_switch_margin and the logged greedy[0]
    is its direction; deep levels as RLTW0003's."""
    deep = w.deep_rungs is not None
    slow_x = r.get("slow_x") if deep else []
    r_logged, r_masks = r.get("rung_scores"), r.get("rung_masks")
    r_now, r_greedy, greedy0 = r.get("rung_now"), r.get("greedy_rung"), r.get("greedy")
    if w.nets or not (isinstance(r_logged, list) and len(r_logged) >= acting and
                      isinstance(r_masks, list) and len(r_masks) >= acting and
                      isinstance(r_now, list) and len(r_now) >= acting and
                      isinstance(r_greedy, list) and len(r_greedy) >= acting and
                      isinstance(greedy0, list) and len(greedy0) >= 1 and
                      (not deep or (isinstance(slow_x, list) and len(slow_x) >= acting))):
        return False, False
    ours = TW.rung_forward(w, slow_x)
    scores_ok = all(_close_list(ours[i], r_logged[i]) for i in range(len(ours)))
    margins = [l0_switch_margin] + [switch_margin] * (acting - 1)
    picks_ok = all(type(r_now[i]) is int and type(r_greedy[i]) is int and
                   isinstance(r_masks[i], list) and
                   TW.pick_target_rung(ours[i], [bool(m) for m in r_masks[i]],
                                       r_now[i], margins[i]) == r_greedy[i]
                   for i in range(len(ours)))
    picks_ok = picks_ok and greedy0[0] == _direction(r_greedy[0], r_now[0])
    return scores_ok, picks_ok


def arch6(decisions: list, archive: Path, acting: int, hold_ref: bool = False,
          switch_margin: float = 0.0, target_rungs: bool | None = None,
          l0_target_rungs: bool | None = None, l0_switch_margin: float = 0.0) -> dict:
    turns = [r for r in decisions if r["type"] == "turn" and r.get("final") != 1
             and int(r.get("weights", 0)) > 0]
    cache, missing, score_bad, greedy_bad, judged = {}, set(), [], [], 0
    spread_bad, format_bad = [], []
    names = TW.feature_names(acting)
    for r in turns:
        v = int(r["weights"])
        if v not in cache:
            path = archive / f"turn.v{v}.bin"
            cache[v] = TW.decode(path.read_bytes()) if path.exists() else None
        w = cache[v]
        if w is None:
            missing.add(v)
            continue
        judged += 1
        if ((target_rungs is not None and (w.deep_rungs is not None) != target_rungs) or
                (l0_target_rungs is not None and (w.l0_bias is not None) != l0_target_rungs)):
            format_bad.append(r["t"])
            continue
        if w.l0_bias is not None:
            scores_ok, picks_ok = rltw4_turn(r, w, acting, switch_margin, l0_switch_margin)
            if not scores_ok:
                score_bad.append(r["t"])
            if not picks_ok:
                greedy_bad.append(r["t"])
            continue
        x = [float(r["x"][n]) for n in names]
        if w.deep_rungs is not None:
            ours = TW.forward(w, x, hold_ref)
            theirs = r.get("scores")
            if not (isinstance(theirs, list) and len(theirs) >= 1 and
                    isinstance(theirs[0], list) and len(theirs[0]) == len(ours[0]) and
                    all(isinstance(b, (int, float)) and not isinstance(b, bool) and
                        math.isclose(a, b, rel_tol=TOLERANCE, abs_tol=TOLERANCE)
                        for a, b in zip(ours[0], theirs[0]))):
                score_bad.append(r["t"])
            acted0 = list(ours[0])
            prior = r.get("prior")
            if isinstance(prior, list):
                if not math.isclose(float(r.get("prior_spread", math.nan)), w.spread,
                                    rel_tol=TOLERANCE, abs_tol=TOLERANCE):
                    spread_bad.append(r["t"])
                acted0 = [a - float(b) / w.spread for a, b in zip(acted0, prior)]
            l0_ok = (isinstance(r.get("greedy"), list) and len(r["greedy"]) >= 1 and
                     greedy([acted0], [r["masks"][0]])[0] == r["greedy"][0])
            slow_x = r.get("slow_x")
            r_logged = r.get("rung_scores")
            r_masks = r.get("rung_masks")
            r_now = r.get("rung_now")
            r_greedy = r.get("greedy_rung")
            if not (isinstance(slow_x, list) and len(slow_x) >= acting and
                    isinstance(r_logged, list) and len(r_logged) >= acting):
                score_bad.append(r["t"])
                continue
            ours_rungs = TW.rung_forward(w, slow_x)
            if any(not isinstance(lb, list) or len(la) != len(lb) or
                   any(not (isinstance(b, (int, float)) and not isinstance(b, bool) and
                            math.isclose(a, b, rel_tol=TOLERANCE, abs_tol=TOLERANCE))
                       for a, b in zip(la, lb))
                   for la, lb in zip(ours_rungs[1:], r_logged[1:acting])):
                score_bad.append(r["t"])
            deep_ok = (isinstance(r_masks, list) and len(r_masks) >= acting and
                       isinstance(r_now, list) and len(r_now) >= acting and
                       isinstance(r_greedy, list) and len(r_greedy) >= acting and
                       all(type(r_now[i]) is int and type(r_greedy[i]) is int and
                           TW.pick_target_rung(ours_rungs[i], [bool(m) for m in r_masks[i]],
                                               r_now[i], switch_margin) == r_greedy[i]
                           for i in range(1, acting)))
            if not (l0_ok and deep_ok):
                greedy_bad.append(r["t"])
            continue
        if w.heads > 1:
            # Bootstrapped heads: every head's scores, and the active heads'.
            every = TW.head_forward(w, x, hold_ref)
            active = r.get("head")
            if not (isinstance(active, list) and len(active) == acting and
                    all(isinstance(h, (int, float)) and 0 <= h < len(every[i]) and h == int(h)
                        for i, h in enumerate(active))):
                score_bad.append(r["t"])
                continue
            ours = [every[i][int(active[i])] for i in range(acting)]
            logged = r.get("head_scores")
            if not (isinstance(logged, list) and len(logged) == acting and
                    all(isinstance(lh, list) and len(lh) == len(eh) for lh, eh in zip(logged, every)) and
                    all(isinstance(b, (int, float)) and
                        math.isclose(a, b, rel_tol=TOLERANCE, abs_tol=TOLERANCE)
                        for lh, eh in zip(logged, every) for hs, he in zip(lh, eh)
                        for a, b in zip(he, hs))):
                score_bad.append(r["t"])
        else:
            ours = TW.forward(w, x, hold_ref)
        theirs = r["scores"]
        if any(not (isinstance(b, (int, float)) and
                    math.isclose(a, b, rel_tol=TOLERANCE, abs_tol=TOLERANCE))
               for la, lb in zip(ours, theirs) for a, b in zip(la, lb)):
            score_bad.append(r["t"])
        acted = [list(level) for level in ours]
        prior = r.get("prior")
        if isinstance(prior, list) and acted:
            if not math.isclose(float(r.get("prior_spread", math.nan)), w.spread,
                                rel_tol=TOLERANCE, abs_tol=TOLERANCE):
                spread_bad.append(r["t"])
            acted[0] = [a - float(b) / w.spread for a, b in zip(acted[0], prior)]
        if greedy(acted, r["masks"]) != r.get("greedy"):
            greedy_bad.append(r["t"])
    problems = []
    if missing:
        problems.append(f"versions without an archived file: {sorted(missing)[:10]}")
    if score_bad:
        problems.append(f"turns whose scores differ from Python's: {score_bad[:10]}")
    if greedy_bad:
        problems.append(f"turns whose greedy choice differs: {greedy_bad[:10]}")
    if spread_bad:
        problems.append(f"turns whose prior_spread is not the weights': {spread_bad[:10]}")
    if format_bad:
        problems.append(f"turns whose weights format mismatches turn_target_rungs or "
                        f"turn_l0_target_rungs: {format_bad[:10]}")
    return {"passed": not problems, "problems": problems, "judged": judged,
            "turns_with_weights": len(turns)}


def heads(decisions: list, config: dict) -> dict | None:
    """Bootstrapped heads (turn_heads above 1; None otherwise): every turn
    line but the drain's names each acting level's active head (L0's 0, the
    rest in [0, heads)), a level's head changes only at a redraw turn (t a
    multiple of turn_head_turns), no level from 1 on takes a random try, and
    a move the agreement rule blocked is held (none blocked with the rule
    off). Counts the redraws seen."""
    n = int(config.get("turn_heads", 1))
    if n <= 1:
        return None
    acting = int(config["turn_acting"])
    every = int(config["turn_head_turns"])
    q = float(config.get("turn_head_agree", 0))
    turns = [r for r in decisions if r["type"] == "turn" and r.get("final") != 1]
    bad_head, bad_switch, bad_try, bad_agree, redraws, prev = [], [], [], [], 0, None
    for r in turns:
        h = r.get("head")
        if not (isinstance(h, list) and len(h) == acting and h[0] == 0 and
                all(isinstance(v, (int, float)) and v == int(v) and 0 <= v < n for v in h)):
            bad_head.append(r["t"])
            prev = None
            continue
        if prev is not None and h != prev:
            if int(r["t"]) % every != 0:
                bad_switch.append(r["t"])
            redraws += sum(a != b for a, b in zip(h, prev))
        prev = h
        if any(r.get("explored_slow", [])[1:]) or int(r.get("explored", -1)) > 0:
            bad_try.append(r["t"])
        blocked = r.get("agree_blocked", [])
        if any(blocked) and (q == 0 or any(b and a != "hold"
                                           for b, a in zip(blocked, r.get("action", [])))):
            bad_agree.append(r["t"])
    problems = []
    if bad_head:
        problems.append(f"turns without a valid active head per level: {bad_head[:10]}")
    if bad_switch:
        problems.append(f"turns whose active head changed off a redraw turn: {bad_switch[:10]}")
    if bad_try:
        problems.append(f"turns with a random try below L0: {bad_try[:10]}")
    if bad_agree:
        problems.append(f"turns whose blocked move was not held: {bad_agree[:10]}")
    return {"passed": not problems, "problems": problems, "lines": len(turns),
            "redraws": redraws}


def deep_clean_masks(decisions: list, config: dict) -> dict | None:
    """turn_deep_clean_masks 1 (None when off): deep levels never allow defer,
    never fire a 1-turn override on compact, and (with decay 0) never execute a
    no-op expand/compact (moved == 0 without guard_blocked)."""
    if int(config.get("turn_deep_clean_masks", 0)) != 1:
        return None
    acting = int(config["turn_acting"])
    no_decay = int(config.get("turn_decay", 1)) == 0
    turns = [r for r in decisions if r["type"] == "turn" and r.get("final") != 1]
    bad_defer, bad_ovr, bad_noop = [], [], []
    for r in turns:
        masks = r.get("masks", [])
        actions = r.get("action", [])
        ovr = r.get("overridden", [])
        moved = r.get("moved", [])
        blocked = r.get("guard_blocked", [])
        for i in range(1, min(acting, len(masks))):
            if len(masks[i]) >= 3 and masks[i][2]:
                bad_defer.append(r["t"])
                break
        for i in range(1, min(acting, len(actions))):
            if actions[i] == "compact" and i < len(ovr) and ovr[i]:
                bad_ovr.append(r["t"])
                break
            if no_decay and actions[i] in ("compact", "expand"):
                is_blocked = i < len(blocked) and bool(blocked[i])
                is_moved = i < len(moved) and bool(moved[i])
                if not is_blocked and not is_moved:
                    bad_noop.append(r["t"])
                    break
    problems = []
    if bad_defer:
        problems.append(f"turns with deep defer allowed: {bad_defer[:10]}")
    if bad_ovr:
        problems.append(f"turns with deep compact override: {bad_ovr[:10]}")
    if bad_noop:
        problems.append(f"turns with deep no-op move: {bad_noop[:10]}")
    return {"passed": not problems, "problems": problems, "lines": len(turns)}


def target_rungs(decisions: list, config: dict) -> dict | None:
    """turn_target_rungs 1 (None when off): every non-final turn logs slow_x,
    rung_masks, rung_scores, rung_now, greedy_rung and target_rung; deep levels
    take no random tries, never use 1-turn overrides, and pick valid rungs."""
    if int(config.get("turn_target_rungs", 0)) != 1:
        return None
    acting = int(config["turn_acting"])
    n_rungs = len(str(config.get("turn_m_rungs", "")).split(":"))
    turns = [r for r in decisions if r["type"] == "turn" and r.get("final") != 1]
    bad_fields, bad_try, bad_ovr, bad_pick = [], [], [], []
    for r in turns:
        sx = r.get("slow_x")
        rm = r.get("rung_masks")
        rs = r.get("rung_scores")
        rn = r.get("rung_now")
        gr = r.get("greedy_rung")
        tr = r.get("target_rung")
        valid = (isinstance(sx, list) and len(sx) == acting and
                 isinstance(rm, list) and len(rm) == acting and
                 isinstance(rs, list) and len(rs) == acting and
                 isinstance(rn, list) and len(rn) == acting and
                 isinstance(gr, list) and len(gr) == acting and
                 isinstance(tr, list) and len(tr) == acting and
                 all(isinstance(sx[i], list) and len(sx[i]) == TW.N_SLOW and
                     all(isinstance(v, (int, float)) and math.isfinite(v) for v in sx[i]) and
                     isinstance(rm[i], list) and len(rm[i]) == n_rungs and
                     isinstance(rs[i], list) and len(rs[i]) == n_rungs and
                     all(isinstance(v, (int, float)) and math.isfinite(v) for v in rs[i])
                     for i in range(1, acting)))
        if not valid:
            bad_fields.append(r["t"])
            continue
        if any(r.get("explored_slow", [])[1:]) or int(r.get("explored", -1)) > 0:
            bad_try.append(r["t"])
        if any(r.get("overridden", [])[1:acting]):
            bad_ovr.append(r["t"])
        for i in range(1, acting):
            pick = tr[i]
            cur = rn[i]
            g_pick = gr[i]
            if not (type(pick) is int and type(cur) is int and type(g_pick) is int and
                    0 <= cur < n_rungs and 0 <= pick < n_rungs and
                    rm[i][pick] and pick == g_pick):
                bad_pick.append(r["t"])
                break
    problems = []
    if bad_fields:
        problems.append(f"turns with missing/invalid target-rung fields: {bad_fields[:10]}")
    if bad_try:
        problems.append(f"turns with a random try below L0: {bad_try[:10]}")
    if bad_ovr:
        problems.append(f"turns with a deep 1-turn override: {bad_ovr[:10]}")
    if bad_pick:
        problems.append(f"turns with an invalid/masked target rung: {bad_pick[:10]}")
    return {"passed": not problems, "problems": problems, "lines": len(turns)}


def l0_target_rungs(decisions: list, config: dict) -> dict | None:
    """turn_l0_target_rungs 1 (None when off): every non-final turn logs L0's
    rung_masks, rung_scores (finite), rung_now, greedy_rung and target_rung,
    picks a rung its mask allows, and L0 takes no random try (explored never
    0, explored_l0 never 1) and no one-turn override."""
    if int(config.get("turn_l0_target_rungs", 0)) != 1:
        return None
    n_k = len(str(config.get("turn_k_rungs", "")).split(":"))
    turns = [r for r in decisions if r["type"] == "turn" and r.get("final") != 1]
    bad_fields, bad_try, bad_ovr, bad_pick = [], [], [], []
    for r in turns:
        rm, rs = r.get("rung_masks"), r.get("rung_scores")
        rn, gr, tr = r.get("rung_now"), r.get("greedy_rung"), r.get("target_rung")
        if not (all(isinstance(v, list) and len(v) >= 1 for v in (rm, rs, rn, gr, tr)) and
                isinstance(rm[0], list) and len(rm[0]) == n_k and
                isinstance(rs[0], list) and len(rs[0]) == n_k and
                all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                    for v in rs[0])):
            bad_fields.append(r["t"])
            continue
        if int(r.get("explored", -1)) == 0 or int(r.get("explored_l0", 0)) == 1:
            bad_try.append(r["t"])
        ovr = r.get("overridden", [])
        if isinstance(ovr, list) and ovr and ovr[0]:
            bad_ovr.append(r["t"])
        pick, cur, g_pick = tr[0], rn[0], gr[0]
        if not (type(pick) is int and type(cur) is int and type(g_pick) is int and
                0 <= cur < n_k and 0 <= pick < n_k and rm[0][pick] and pick == g_pick):
            bad_pick.append(r["t"])
    problems = []
    if bad_fields:
        problems.append(f"turns with missing/invalid L0 target-rung fields: {bad_fields[:10]}")
    if bad_try:
        problems.append(f"turns with a random L0 try: {bad_try[:10]}")
    if bad_ovr:
        problems.append(f"turns with an L0 one-turn override: {bad_ovr[:10]}")
    if bad_pick:
        problems.append(f"turns with an invalid/masked L0 target rung: {bad_pick[:10]}")
    return {"passed": not problems, "problems": problems, "lines": len(turns)}


DEBT_KEYS = ("bill_debt", "bill_debt_levels", "debt")


def debt_parts(r: dict) -> bool:
    """A trainer line's bill Z parts (the trainer's l0_bill_z): none of
    DEBT_KEYS, or all of them beside bill_deep, with three finite ledger
    changes that sum to bill_debt and three finite balances; "tree", where
    present, five finite sizes (L0..L4); and "debt_carry" (the trainer's
    l0_bill_z_carry 0: L0's bytes left out of the ledgers), where present,
    the whole number 0 beside DEBT_KEYS; "debt_l3" (the trainer's
    l0_bill_z_l3 0: no ledger for the merges out of L3) likewise."""
    def finite(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    if "tree" in r and not (isinstance(r["tree"], list) and len(r["tree"]) == 5 and
                            all(finite(v) for v in r["tree"])):
        return False
    present = [k in r for k in DEBT_KEYS]
    for flag in ("debt_carry", "debt_l3"):
        if flag in r and (type(r[flag]) is not int or r[flag] != 0 or not any(present)):
            return False
    if not any(present):
        return True
    if not all(present) or "bill_deep" not in r:
        return False
    total, changes, balances = (r[k] for k in DEBT_KEYS)
    if not (isinstance(changes, list) and isinstance(balances, list) and
            len(changes) == 3 and len(balances) == 3):
        return False
    if not all(finite(v) for v in [total] + changes + balances):
        return False
    return math.isclose(sum(changes), total, rel_tol=TOLERANCE,
                        abs_tol=max(1e-300, TOLERANCE * sum(abs(v) for v in changes)))


def l0_bill(decisions: list, trainer: list, config: dict) -> dict:
    turns = [r for r in decisions if r["type"] == "turn"]
    billed = [r for r in trainer if r["type"] == "turn"]
    on = int(config.get("turn_l0_bill", 0)) == 1
    problems = []
    if not on:
        carried = [r["t"] for r in turns if "l0_read" in r]
        # The level-bill trainer pays L0 bill N itself from level_reads and labels the line "l0_bill": "N".
        stray = [r["t"] for r in billed if ("bill_read" in r or "bill_merge" in r) and r.get("l0_bill") != "N"]
        own = sum(1 for r in billed if r.get("l0_bill") == "N")
        if carried:
            problems.append(f"turn lines with l0_read, turn_l0_bill off: {carried[:10]}")
        if stray:
            problems.append(f"trainer lines with a bill, turn_l0_bill off: {stray[:10]}")
        return {"passed": not problems, "problems": problems, "on": False, "trainer_bill_n": own}

    def whole(v):
        return (isinstance(v, (int, float)) and not isinstance(v, bool) and
                math.isfinite(v) and v >= 0 and v == math.floor(v))

    blocks = {}
    bad_block = []
    for r in turns:
        block = r.get("l0_read")
        if isinstance(block, dict) and set(block) == set(L0_READ_KEYS) and \
                all(whole(v) for v in block.values()):
            blocks[r["t"]] = block
        else:
            bad_block.append(r["t"])
    try:
        pricing = from_plugin_config(config)
    except ValueError as error:
        return {"passed": False, "on": True,
                "problems": [f"the config does not price the bill: {error}"]}
    bad_sum, bad_read, unmatched, bad_step = [], [], [], []
    ledgers = {}                  # t -> (debt, bill_debt_levels) of the lines with bill Z
    for r in billed:
        read, merge, total = r.get("bill_read"), r.get("bill_merge"), r.get("J_reward")
        # The trainer's l0_bill_written adds the deep steps charged when written, its l0_bill_deep
        # the merges out of L1-L3 as paid, with their per-level parts (each absent: 0); its
        # l0_bill_z (bill Z) those merges plus the debt ledgers' change, of either sign.
        deep = r.get("bill_written", 0.0)
        paid = r.get("bill_deep", 0.0)
        levels = r.get("bill_deep_levels", [])
        owed = r.get("bill_debt", 0.0)
        parts = (read, merge, deep, paid, owed)
        # A part below zero can cancel: bill Z's sum is judged against the parts' size.
        slack = 1e-300
        if "bill_debt" in r and all(isinstance(v, (int, float)) and math.isfinite(v) for v in parts):
            slack = max(slack, TOLERANCE * sum(abs(v) for v in parts))
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (total,) + parts) \
                or merge < 0 or deep < 0 or paid < 0 \
                or not math.isclose(total, read + merge + deep + paid + owed, rel_tol=TOLERANCE,
                                    abs_tol=slack) \
                or not isinstance(levels, list) \
                or not all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in levels) \
                or ("bill_deep" in r) != bool(levels) \
                or (levels and not math.isclose(sum(levels), paid, rel_tol=TOLERANCE, abs_tol=1e-300)) \
                or not debt_parts(r):
            bad_sum.append(r["t"])
            continue
        if "debt" in r:
            ledgers[r["t"]] = (r["debt"], r["bill_debt_levels"])
        if r["t"] not in blocks:
            unmatched.append(r["t"])
            continue
        want = pricing.beta_r * l0_read_cost(pricing.v2.base, blocks[r["t"]])
        if not math.isclose(read, want, rel_tol=TOLERANCE, abs_tol=1e-300):
            bad_read.append(r["t"])
    if bad_block:
        problems.append(f"turn lines without a whole l0_read block: {bad_block[:10]}")
    # Bill Z's balances move by exactly the changes its lines report.
    for t, (balances, changes) in sorted(ledgers.items()):
        before = ledgers.get(t - 1)
        if before is not None and not all(
                math.isclose(b - a, c, rel_tol=TOLERANCE, abs_tol=max(1e-300, TOLERANCE * max(abs(a), abs(b))))
                for a, b, c in zip(before[0], balances, changes)):
            bad_step.append(t)
    if bad_sum:
        problems.append(f"trainer lines whose J_reward is not bill_read + bill_merge (+ bill_written, + bill_deep, "
                        f"+ bill_debt): {bad_sum[:10]}")
    if bad_step:
        problems.append(f"trainer lines whose debt balances are not the turn before's plus their "
                        f"bill_debt_levels: {bad_step[:10]}")
    if unmatched:
        problems.append(f"trainer lines with no l0_read of their turn: {unmatched[:10]}")
    if bad_read:
        problems.append(f"trainer lines whose bill_read is not their turn's priced reads: {bad_read[:10]}")
    if not billed:
        problems.append("no trainer turn line")
    return {"passed": not problems, "problems": problems, "on": True,
            "turn_lines": len(turns), "billed": len(billed)}


def c_set(decisions: list, prices: dict, options_bytes: float | None) -> dict:
    calls = [r for r in decisions if r["type"] == "apply" and r.get("ok") == 1
             and isinstance(r.get("apply_us"), (int, float))]
    out = {"calls": len(calls)}
    if not calls:
        return out
    us = sorted(float(r["apply_us"]) for r in calls)
    median_s = statistics.median(us) / 1e6
    p_dev = float(prices["price_per_core_second"])
    out.update(median_us=statistics.median(us), mean_us=statistics.fmean(us),
               p90_us=us[min(len(us) - 1, int(0.9 * len(us)))],
               time_price=median_s * p_dev)
    total = out["time_price"]
    if options_bytes is not None:
        out["options_bytes"] = options_bytes
        out["write_price"] = options_bytes * float(prices["c_w"])
        total += out["write_price"]
    out["c_set"] = total
    return out


def check(result: Path, prices: dict, options_bytes: float | None,
          min_pushes: int) -> dict:
    decisions = read_jsonl(result / "decisions.jsonl")
    trainer = read_jsonl(result / "turn_trainer.jsonl")
    config = json.loads((result / "plugin_config.json").read_text())
    acting = int(config["turn_acting"])
    summary_path = result / "turn_trainer_summary.json"
    summary = json.loads(summary_path.read_text()) if summary_path.exists() else {}
    checks = {}
    loaded = [r for r in decisions if r["type"] == "turn_weights"]
    written = int(summary.get("weights_version", 0))
    problems = []
    if not summary:
        problems.append("no turn_trainer_summary.json")
    if written < min_pushes:
        problems.append(f"the trainer wrote {written} versions, fewer than {min_pushes}")
    if len(loaded) < min_pushes:
        problems.append(f"the plugin loaded {len(loaded)} versions, fewer than {min_pushes}")
    if any(r.get("arch") != config["turn_arch"] for r in loaded):
        problems.append("a loaded version of another arch")
    checks["pushes"] = {"passed": not problems, "problems": problems,
                        "written": written, "loaded": len(loaded),
                        "transitions": summary.get("transitions")}
    bad_scores = [r["t"] for r in decisions if r["type"] == "turn" and r.get("final") != 1
                  and not all(isinstance(v, (int, float)) and math.isfinite(v)
                              for level in r.get("scores", []) for v in level)]
    if (int(config.get("turn_target_rungs", 0)) == 1 or
            int(config.get("turn_l0_target_rungs", 0)) == 1):
        bad_rungs = [r["t"] for r in decisions if r["type"] == "turn" and r.get("final") != 1
                     and not all(isinstance(v, (int, float)) and math.isfinite(v)
                                 for level in r.get("rung_scores", []) for v in level)]
        bad_scores = sorted(set(bad_scores) | set(bad_rungs))
    bad_loss = [r.get("t") for r in trainer if r["type"] == "train"
                and not math.isfinite(float(r.get("loss", math.nan)))]
    problems = ([f"turns with a score not finite: {bad_scores[:10]}"] if bad_scores else []) + \
               ([f"training losses not finite at turns {bad_loss[:10]}"] if bad_loss else [])
    checks["arch1"] = {"passed": not problems, "problems": problems,
                       "train_lines": sum(1 for r in trainer if r["type"] == "train")}
    checks["arch6"] = arch6(decisions, result / "weights", acting,
                            int(config.get("turn_hold_ref", 0)) == 1,
                            float(config.get("turn_deep_switch_margin", 0.0)),
                            target_rungs=int(config.get("turn_target_rungs", 0)) == 1,
                            l0_target_rungs=int(config.get("turn_l0_target_rungs", 0)) == 1,
                            l0_switch_margin=float(config.get("turn_l0_switch_margin", 0.0)))
    checks["l0_bill"] = l0_bill(decisions, trainer, config)
    host = result / host_log.FILE_NAME
    reads = level_reads.check_turn(
        decisions, config,
        host_log.load(host) if level_reads.on(config) and host.exists() else [])
    if reads is not None:
        checks["level_reads"] = reads
    head_check = heads(decisions, config)
    if head_check is not None:
        checks["heads"] = head_check
    clean_check = deep_clean_masks(decisions, config)
    if clean_check is not None:
        checks["deep_clean_masks"] = clean_check
    rung_check = target_rungs(decisions, config)
    if rung_check is not None:
        checks["target_rungs"] = rung_check
    l0_rung_check = l0_target_rungs(decisions, config)
    if l0_rung_check is not None:
        checks["l0_target_rungs"] = l0_rung_check
    checks["c_set"] = c_set(decisions, prices, options_bytes)
    failed = sorted(k for k in ("pushes", "arch1", "arch6", "l0_bill", "level_reads",
                                "heads", "deep_clean_masks", "target_rungs", "l0_target_rungs")
                    if k in checks and not checks[k]["passed"])
    return {"arch": config["turn_arch"], "verdict": "failed" if failed else "passed",
            "failed_checks": failed, "checks": checks}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--result", type=Path, required=True)
    ap.add_argument("--prices", type=Path, required=True)
    ap.add_argument("--options-bytes", type=float)
    ap.add_argument("--min-pushes", type=int, default=3)
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--output", type=Path)
    args = ap.parse_args()
    report = check(args.result, json.loads(args.prices.read_text()),
                   args.options_bytes, args.min_pushes)
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered)
    c = report["checks"]
    cset = c["c_set"].get("c_set")
    print(f"[turn run] {report['verdict']} ({report['arch']}): failed "
          f"{report['failed_checks']}; versions written {c['pushes']['written']}, "
          f"loaded {c['pushes']['loaded']}; ARCH-6 {c['arch6']['judged']} turns judged; "
          f"c_set {cset if cset is None else f'{cset:.3e}'} from "
          f"{c['c_set']['calls']} calls")
    return 1 if args.strict and report["verdict"] != "passed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
