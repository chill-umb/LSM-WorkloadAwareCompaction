"""Calibrated physics prior and Bayesian linear (Thompson Sampling) residual
learner for direct target-rung deep-level control (Stage 2; pure Python + numpy,
no torch dependency).

Two pieces:
1. Calibrated closed-form merge potential `phi_merge_cal` (exact causal match
   to `check_st1_tm1_cal.py`) combined on matched horizon H with the live
   Schema-4 closed-form read forecast `Phi_read_v3` (`LiveReadModel(...,
   closed="fixed")`), converted to per-turn standardized reward units:
       prior_score_j(r) = -(Prior_j(m_r) - Prior_j(1.0)) / (H * lspread_turn_j)
   so positive means cheaper than native (x1) on the exact same per-turn scale
   and sign as the online residual learner.
2. Per-level, per-rung Bayesian linear regression (`RungThompsonLearner`) over
   `[1, slow_5_scaled]` trained online on each closed hold's per-turn mean
   `Bill_clean` for the rung actually held during that hold, drawing posterior
   Thompson samples from a seeded RNG and folding `prior_score_j(r)` into
   `bias[r]` for export to `RLTW0003`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from learner import level_bill3 as LB3

LAM64 = 0.5 ** (1.0 / 64.0)
LAM32 = 0.5 ** (1.0 / 32.0)
LAM16 = 0.5 ** (1.0 / 16.0)
MIN_BYTES = 1e6
JOINT_BASE_PREC = 1e-3      # deep_ts_joint: the weak prior precision of the baseline c_j
K_BYTE_LO = 0.05
K_BYTE_HI = 1.5
DEFAULT_HORIZON = 128
MIN_SPREAD = 1e-18


def _get(xs, i: int, default: float = 0.0) -> float:
    return float(xs[i]) if 0 <= i < len(xs) else default


def rest(push: list, full: list, n: int, k: int) -> float:
    """Downstream cascade price: push_k + push_(k+1) + ... while full and < n."""
    return LB3.rest(push, full, n, k)


def rung_index(m_rungs: list[float], m_val: float, native_val: float = 1.0) -> int:
    """Nearest rung index in log2 space, ties toward native (turn.cc RungIndex)."""
    logs = [math.log2(r / native_val) for r in m_rungs]
    native = min(range(len(m_rungs)), key=lambda i: abs(m_rungs[i] - native_val))
    a = math.log2(max(float(m_val), 1e-12) / native_val)
    best = native
    best_d = abs(logs[best] - a)
    for i, lv in enumerate(logs):
        d = abs(lv - a)
        if d < best_d - 1e-9 or (
            abs(d - best_d) <= 1e-9 and abs(i - native) < abs(best - native)
        ):
            best = i
            best_d = d
    return best


def scale_slow(slow_x: list[float], mean: list[float], scale: list[float],
               clip: float) -> np.ndarray:
    """Scale and clip slow features identically to turn.cc TurnRungScores."""
    n = len(mean)
    out = np.zeros(n, dtype=np.float64)
    for f in range(n):
        raw = float(slow_x[f]) if f < len(slow_x) else 0.0
        v = (raw - mean[f]) / scale[f] if math.isfinite(raw) else 0.0
        out[f] = min(clip, max(-clip, v))
    return out


def phi_merge_cal(
    j: int,
    c_target: float,
    B: list[float],
    Cn: list[float],
    T: float,
    n: int,
    full: list[bool],
    push: list[float],
    w: float | None,
    f_in: float,
    u_in: float,
    k_byte: float,
    H: float = float(DEFAULT_HORIZON),
) -> float:
    """Causal calibrated closed-form merge potential for level j >= 1 at target
    size `c_target` over horizon `H` turns (money; positive = cost). Matches
    `check_st1_tm1_cal.py`'s `phi_merge_variants(..., 'cal')` identically,
    including `out_win` and `out_cln` clean-up above `Cn[j]`."""
    if H <= 0.0:
        return 0.0
    cn_j = max(_get(Cn, j, 1.0), 1.0)
    bj = max(0.0, _get(B, j))
    if c_target > bj and f_in > 0.0:
        t_fill = min(H, (c_target - bj) / f_in)
        b_end = min(c_target, bj + f_in * H)
        b_avg = (t_fill * 0.5 * (bj + b_end) + (H - t_fill) * c_target) / H
    else:
        b_avg = c_target
    m_in = H * u_in * (b_avg / cn_j)

    if j >= n or w is None or not math.isfinite(w):
        return m_in
    b_below = max(0.0, _get(B, j + 1))
    out_win = max(0.0, bj + f_in * H - c_target)
    out_cln = max(0.0, min(c_target, bj + f_in * H) - cn_j)
    r_win = min(b_below / max(c_target, 1.0), 2.0 * T)
    r_cln = min(b_below / max(cn_j, 1.0), 2.0 * T)
    casc = rest(push, full, n, j + 1)
    p_win = w * (1.0 + k_byte * r_win)
    p_cln = w * (1.0 + k_byte * r_cln)
    return m_in + out_win * (p_win + casc) + out_cln * (p_cln + casc)


def phi_merge_v2(
    j: int,
    m: float,
    B: list[float],
    Cn: list[float],
    T: float,
    n: int,
    full: list[bool],
    push: list[float],
    w: float | None,
    f_net: float,
    ov_in_pt: float,
    b_ema: float,
    s_sat: float,
    k_byte: float,
    H: float = float(DEFAULT_HORIZON),
) -> float:
    """Backlog- and retention-aware merge potential of level j >= 1 held at
    rung m (target m * Cn[j]) over H turns (money; positive = cost), the
    deep_prior_merge_mode "v2" form of `phi_merge_cal`:
    - the level settles at B_eq = s_sat * m * Cn[j], not at its target: under
      write saturation the compaction slot holds every level above its target;
    - it fills at the net surviving inflow f_net (overwrites removed);
    - the incoming overlap cost per turn ov_in_pt is scaled by the level's
      average size over its own running mean size b_ema;
    - clean-up counts bytes above the native equilibrium s_sat * Cn[j] at
      the rung-free ratio r_cln = r_win(1.0). Growing gets no clean-up
      discount and shrinking a backlogged level gets no phantom refund."""
    if H <= 0.0:
        return 0.0
    cn_j = max(_get(Cn, j, 1.0), 1.0)
    bj = max(0.0, _get(B, j))
    b_eq = s_sat * m * cn_j
    if b_eq > bj and f_net > 0.0:
        t_fill = min(H, (b_eq - bj) / f_net)
        b_end = min(b_eq, bj + f_net * H)
        b_avg = (t_fill * 0.5 * (bj + b_end) + (H - t_fill) * b_eq) / H
    elif b_eq > bj:
        b_end = b_avg = bj
    else:
        b_end = b_avg = b_eq
    m_in = H * ov_in_pt * (b_avg / max(b_ema, 1.0))

    if j >= n or w is None or not math.isfinite(w):
        return m_in
    b_below = max(0.0, _get(B, j + 1))
    out_win = max(0.0, bj + f_net * H - b_end)
    out_cln = max(0.0, b_end - s_sat * cn_j)
    r_win = min(b_below / max(b_eq, 1.0), 2.0 * T)
    r_cln = min(b_below / max(s_sat * cn_j, 1.0), 2.0 * T)
    casc = rest(push, full, n, j + 1)
    p_win = w * (1.0 + k_byte * r_win)
    p_cln = w * (1.0 + k_byte * r_cln)
    return m_in + out_win * (p_win + casc) + out_cln * (p_cln + casc)


class MergePriorTracker:
    """Strictly causal live tracker for `phi_merge_cal` and `k_byte`.

    Call `phi(...)` / `delta_rungs(...)` using state updated through prior
    turns, then call `update(...)` after each priced turn completes."""

    def __init__(self, levels, n_levels: int, T: float):
        self.levels = tuple(int(j) for j in levels)
        self.n_levels = int(n_levels)
        self.T = float(T)
        self.fs = {j: 0.0 for j in self.levels}
        self.fw = {j: 0.0 for j in self.levels}
        self.uin_s = {j: 0.0 for j in self.levels}
        self.uin_w = {j: 0.0 for j in self.levels}
        self.fed_e = [0.0] * self.n_levels
        self.sout_e = [0.0] * self.n_levels
        self.paid_e = [0.0] * self.n_levels
        self.b_e = [0.0] * self.n_levels
        self.b_w = 0.0
        # deep_prior_merge_mode "v2" state (unused by v1's phi and k_byte)
        self.c_e = [0.0] * self.n_levels         # applied target in force, LAM64 (weight b_w)
        self.ov_in_e = {j: 0.0 for j in self.levels}
        self.ov_in_w = {j: 0.0 for j in self.levels}
        self.fnet_e = {j: 0.0 for j in self.levels}
        self.fnet_w = {j: 0.0 for j in self.levels}
        self.prev_B: list[float] | None = None
        # One-way gate: a level's merges out of it this run, summed. Once above
        # MIN_BYTES the level has shown its outgoing overlap; the flag never
        # clears, unlike sout_e, which fades while a raised level fills.
        self.sout_tot = [0.0] * self.n_levels

    def merged_out(self, j: int) -> bool:
        """True once level j's merges out of it this run exceed MIN_BYTES."""
        return 0 <= j < self.n_levels and self.sout_tot[j] > MIN_BYTES

    def f_in(self, j: int) -> float:
        w = self.fw.get(j, 0.0)
        return self.fs[j] / w if w > 0.0 else 0.0

    def u_in(self, j: int) -> float:
        w = self.uin_w.get(j, 0.0)
        return self.uin_s[j] / w if w > 0.0 else 0.0

    def k_byte(self, j: int, w: float | None) -> float:
        """Dimensionless overlap calibration clamp(r_real / r_model, 0.05, 1.5),
        with 1.0 fallback when Sout_ema <= 1e6 or w is not yet defined."""
        if (0 <= j < self.n_levels and j + 1 < self.n_levels
                and self.sout_e[j] > MIN_BYTES and self.b_w > 0.0
                and w is not None and math.isfinite(w) and w > 0.0):
            bj_e = max(self.b_e[j] / self.b_w, 1.0)
            b1_e = max(self.b_e[j + 1] / self.b_w, 0.0)
            r_mod = min(b1_e / bj_e, 2.0 * self.T)
            r_real = max(0.0, (self.fed_e[j] - self.sout_e[j]) / self.sout_e[j])
            return min(K_BYTE_HI, max(K_BYTE_LO, r_real / max(r_mod, 1e-6)))
        return 1.0

    def k_byte_live(self, j: int) -> float | None:
        """v2's k_byte: the same live ratio as `k_byte`, but no fallback. None
        until level j has merged out (`merged_out`): before that this run has
        no evidence of its outgoing overlap, and nothing is guessed."""
        if not (0 <= j and j + 1 < self.n_levels and self.merged_out(j)
                and self.sout_e[j] > 0.0 and self.b_w > 0.0):
            return None
        bj_e = max(self.b_e[j] / self.b_w, 1.0)
        b1_e = max(self.b_e[j + 1] / self.b_w, 0.0)
        r_mod = min(b1_e / bj_e, 2.0 * self.T)
        r_real = max(0.0, (self.fed_e[j] - self.sout_e[j]) / self.sout_e[j])
        return min(K_BYTE_HI, max(K_BYTE_LO, r_real / max(r_mod, 1e-6)))

    def s_sat(self, j: int, Cn: list[float]) -> float:
        """Backlog saturation: running mean size over running mean target in
        force, at least 1 (1 on calm workloads)."""
        if self.b_w <= 0.0 or not 0 <= j < self.n_levels:
            return 1.0
        cn_j = _get(Cn, j, 1.0)
        den = max(self.c_e[j] / self.b_w, 0.25 * cn_j, 1.0)
        return max(1.0, (self.b_e[j] / self.b_w) / den)

    def f_net(self, j: int) -> float:
        w = self.fnet_w.get(j, 0.0)
        return self.fnet_e[j] / w if w > 0.0 else 0.0

    def ov_in(self, j: int) -> float:
        w = self.ov_in_w.get(j, 0.0)
        return self.ov_in_e[j] / w if w > 0.0 else 0.0

    def update(self, B: list[float], Cn: list[float], paid: list[float],
               moved: list[float], fed: list[float], mergeout: list[float],
               C_app: list[float] | None = None) -> None:
        """Causal end-of-turn EMA update matching check_st1_tm1_cal.py, plus
        v2's state (`C_app`: the targets in force during the turn; Cn where
        missing)."""
        self.b_w = LAM64 * self.b_w + 1.0
        lim = min(self.n_levels, len(Cn), len(B))
        for i in range(lim):
            self.b_e[i] = LAM64 * self.b_e[i] + max(0.0, float(B[i]))
            self.fed_e[i] = LAM64 * self.fed_e[i] + _get(fed, i)
            self.sout_e[i] = LAM64 * self.sout_e[i] + _get(mergeout, i)
            self.paid_e[i] = LAM64 * self.paid_e[i] + _get(paid, i)
            self.sout_tot[i] += max(0.0, _get(mergeout, i))
            c = _get(C_app, i, 0.0) if C_app is not None else 0.0
            if not (math.isfinite(c) and c > 0.0):
                c = float(Cn[i])
            self.c_e[i] = LAM64 * self.c_e[i] + c
        for j in self.levels:
            inflow = max(0.0, _get(moved, j - 1))
            if self.prev_B is None:
                net_in = inflow
            else:
                grow = max(0.0, _get(B, j)) - max(0.0, _get(self.prev_B, j))
                net_in = min(inflow, max(0.0, grow + _get(moved, j)))
            self.fnet_e[j] = LAM32 * self.fnet_e[j] + net_in
            self.fnet_w[j] = LAM32 * self.fnet_w[j] + 1.0
            f_prev = _get(fed, j - 1)
            mo_prev = _get(mergeout, j - 1)
            ov_share = max(0.0, 1.0 - mo_prev / f_prev) if f_prev > 0.0 else 0.0
            self.ov_in_e[j] = LAM64 * self.ov_in_e[j] + _get(paid, j - 1) * ov_share
            self.ov_in_w[j] = LAM64 * self.ov_in_w[j] + 1.0
        self.prev_B = [max(0.0, float(v)) for v in B]
        for j in self.levels:
            self.fs[j] = LAM16 * self.fs[j] + _get(moved, j - 1)
            self.fw[j] = LAM16 * self.fw[j] + 1.0
            f_prev = _get(fed, j - 1)
            mo_prev = _get(mergeout, j - 1)
            ov_share = max(0.0, 1.0 - mo_prev / f_prev) if f_prev > 0.0 else 0.0
            ov_money = _get(paid, j - 1) * ov_share
            fill = max(_get(B, j) / max(_get(Cn, j, 1.0), 1.0), 0.25)
            self.uin_s[j] = LAM64 * self.uin_s[j] + ov_money / fill
            self.uin_w[j] = LAM64 * self.uin_w[j] + 1.0

    def phi(self, j: int, c_target: float, B: list[float], Cn: list[float],
            st: dict, w: float | None, H: float = float(DEFAULT_HORIZON)) -> float:
        return phi_merge_cal(
            j, c_target, B, Cn, self.T, st["n"], st["full"], st["push"], w,
            self.f_in(j), self.u_in(j), self.k_byte(j, w), H=H,
        )

    def delta_rungs(self, j: int, m_rungs: list[float], B: list[float],
                    Cn: list[float], st: dict, w: float | None,
                    H: float = float(DEFAULT_HORIZON)) -> list[float]:
        """Phi_merge_cal(j, m * Cn[j], H) - Phi_merge_cal(j, Cn[j], H) per rung."""
        cn_j = _get(Cn, j, 0.0)
        if not cn_j > 0.0 or H <= 0.0:
            return [0.0] * len(m_rungs)
        base = self.phi(j, cn_j, B, Cn, st, w, H=H)
        out = []
        for m in m_rungs:
            if abs(m - 1.0) <= 1e-9:
                out.append(0.0)
            else:
                v = self.phi(j, float(m) * cn_j, B, Cn, st, w, H=H) - base
                out.append(v if math.isfinite(v) else 0.0)
        return out

    def delta_rungs_v2(self, j: int, m_rungs: list[float], B: list[float],
                       Cn: list[float], st: dict, w: float | None,
                       H: float = float(DEFAULT_HORIZON)) -> list[float]:
        """phi_merge_v2(j, m) - phi_merge_v2(j, 1.0) per rung. Zero for a
        non-bottom level (j < n) until it has merged out this run
        (`merged_out`, a one-way flag)."""
        zeros = [0.0] * len(m_rungs)
        cn_j = _get(Cn, j, 0.0)
        if not cn_j > 0.0 or H <= 0.0:
            return zeros
        n = st["n"]
        k = self.k_byte_live(j)
        if j < n and k is None:
            return zeros
        args = (B, Cn, self.T, n, st["full"], st["push"], w, self.f_net(j), self.ov_in(j),
                max(self.b_e[j] / self.b_w if self.b_w > 0.0 else 0.0, 0.25 * cn_j),
                self.s_sat(j, Cn), 0.0 if k is None else k)
        base = phi_merge_v2(j, 1.0, *args, H=H)
        out = []
        for m in m_rungs:
            if abs(m - 1.0) <= 1e-9:
                out.append(0.0)
            else:
                v = phi_merge_v2(j, float(m), *args, H=H) - base
                out.append(v if math.isfinite(v) else 0.0)
        return out


def phi_read_v3_rungs(
    rm,
    j: int,
    m_rungs: list[float],
    targets_now: list[float],
    Cn: list[float],
    K: int | None,
    step_price: float,
    H: int = DEFAULT_HORIZON,
    scan_share: float = 1.0,
) -> list[float]:
    """Matched-horizon read cost difference over H turns:
        sum(cv[:H]) * beta_r * c_step
    for each rung m relative to native 1.0 (Cn[j]). Returns zeros when rm is
    None, scan_share == 0, before warmup, or on non-finite outputs."""
    zeros = [0.0] * len(m_rungs)
    if (rm is None or H <= 0 or scan_share <= 0.0 or K is None
            or j < 1 or j >= len(targets_now)
            or not (math.isfinite(step_price) and step_price > 0.0)):
        return zeros
    cn_j = _get(Cn, j, 0.0)
    if not cn_j > 0.0:
        return zeros
    if not rm.x.samples or rm.state() is None:
        return zeros
    out = []
    for m in m_rungs:
        if abs(m - 1.0) <= 1e-9:
            out.append(0.0)
            continue
        cv = rm.move(targets_now, j, cn_j, float(m) * cn_j, int(K), horizon=int(H))
        val = float(np.sum(cv[:int(H)])) * step_price
        out.append(val if math.isfinite(val) else 0.0)
    return out


def prior_money_per_turn(delta_cost_H: list[float], H: float) -> list[float]:
    """Convert total extra cost over H turns (money, positive = dearer) into
    per-turn reward advantage over native 1.0 (money/turn, positive = cheaper)."""
    if not (math.isfinite(H) and H > 0.0):
        return [0.0] * len(delta_cost_H)
    out = []
    for d in delta_cost_H:
        if not math.isfinite(d) or d == 0.0:
            out.append(0.0)
        else:
            out.append(-float(d) / H)
    return out


def prior_to_per_turn_reward(delta_cost_H: list[float], H: float,
                             lspread_turn: float) -> list[float]:
    """Convert -(Prior_j(m) - Prior_j(1.0)) / (H * lspread_turn) to per-turn
    standardized reward units (higher = better, 0 at native 1.0). Guards
    cleanly against zero/tiny or non-finite lspread_turn."""
    if not (math.isfinite(H) and H > 0.0
            and math.isfinite(lspread_turn) and lspread_turn > MIN_SPREAD):
        return [0.0] * len(delta_cost_H)
    denom = H * lspread_turn
    out = []
    for d in delta_cost_H:
        if not math.isfinite(d) or d == 0.0:
            out.append(0.0)
        else:
            v = -float(d) / denom
            out.append(v if math.isfinite(v) else 0.0)
    return out


def cap_scores(scores: list[float], cap: float, *, anchor: str = "zero",
               legal: "list[bool] | None" = None) -> list[float]:
    """Smooth saturation of standardized prior scores; cap <= 0 leaves them
    as they are. anchor "zero": cap * tanh(p / cap). anchor "best": shift by
    the best legal finite score (all finite when none legal) first, so the
    best legal rung sits at 0.0 and the rest in [-cap, 0.0]."""
    if anchor not in ("zero", "best"):
        raise ValueError(f"anchor must be 'zero' or 'best', not {anchor!r}")
    if not cap > 0.0:
        return list(scores)
    if anchor == "zero":
        return [cap * math.tanh(float(p) / cap) if math.isfinite(p) else 0.0 for p in scores]
    if legal is not None and len(legal) == len(scores):
        idxs = [i for i, (s, ok) in enumerate(zip(scores, legal)) if ok and math.isfinite(s)]
    else:
        idxs = []
    if not idxs:
        idxs = [i for i, s in enumerate(scores) if math.isfinite(s)]
    m = max((float(scores[i]) for i in idxs), default=0.0)
    return [cap * math.tanh((float(p) - m) / cap) if math.isfinite(p) else 0.0 for p in scores]


@dataclass
class _HoldObs:
    slow_x: list[float]
    r_held: int
    b_bar: float
    turns: int = 1
    t_end: int = 0
    prior_pt: float = 0.0       # the held rung's prior (money/turn) when the hold closed


class LocalDiffSpread:
    """Strictly causal local noise estimator via successive differences:
        sigma_loc = sqrt(0.5 * mean((x_k - x_{k-1})^2))
    Immune to secular drift and phase shifts. Prefers consecutive settled
    observations from the same group (same target rung), falling back cleanly
    to all consecutive finite pairs before enough same-group pairs exist."""

    def __init__(self) -> None:
        self._prev_val: float | None = None
        self._prev_group: int | None = None
        self._prev_settled: bool = False
        self.same_n: int = 0
        self.same_sum_d2: float = 0.0
        self.all_n: int = 0
        self.all_sum_d2: float = 0.0

    def add(self, val: float, group: int | None = None, settled: bool = True) -> None:
        if not math.isfinite(val):
            return
        v = float(val)
        if self._prev_val is not None:
            d2 = (v - self._prev_val) ** 2
            self.all_n += 1
            self.all_sum_d2 += d2
            if (settled and self._prev_settled
                    and (group is None or group == self._prev_group)):
                self.same_n += 1
                self.same_sum_d2 += d2
        self._prev_val = v
        self._prev_group = group
        self._prev_settled = bool(settled)

    def std(self, min_pairs: int = 2) -> float | None:
        if self.same_n >= min_pairs:
            s = math.sqrt(0.5 * self.same_sum_d2 / self.same_n)
            if math.isfinite(s) and s > MIN_SPREAD:
                return s
        if self.all_n >= min_pairs:
            s = math.sqrt(0.5 * self.all_sum_d2 / self.all_n)
            if math.isfinite(s) and s > MIN_SPREAD:
                return s
        return None


class RungThompsonLearner:
    """Per-level Bayesian linear regression (Thompson Sampling) over
    phi = [1, slow_5_scaled] (or intercept-only phi = [1] when
    `use_slow_features=False`) for each of `n_rungs` target rungs.

    Trained online on each closed hold's per-turn cost (`b_bar`, money/turn,
    higher = worse) for the rung `r_held` actually held during that hold.

    Optional general autocorrelation & non-stationarity weighting:
    - `eff_turns > 0`: scales each hold's likelihood weight by
      `min(1.0, turns / eff_turns)` so correlated short holds do not overstate
      effective sample size relative to the prior.
    - `decay_half_life > 0`: applies exponential recency decay
      `0.5 ** (max(0, t_now - t_end) / decay_half_life)` to both the weighted
      baseline centre `c_j` and the posterior likelihood, preventing secular
      drift or workload phase changes from confounding old and recent rungs.

    Bayesian prior on rung r's weights theta_r = [bias_r, w_r]:
        theta_r ~ N(theta_{0,r}, diag(1/prior_prec, 1/slope_prec, ...))
    where theta_{0,r} = [prior_score_r, 0, ..., 0]. Writing
    delta_theta_r = theta_r - theta_{0,r}, we fit delta_theta_r on the
    weighted baseline-centred residual targets:
        e_k = -b_bar_k - prior_money_per_turn[r_k]
        c_j = sum(w_k * e_k) / sum(w_k)
        y_res_k = (e_k - c_j) / lspread_turn
    so that:
    - Before any hold closes: delta_theta_r = 0 (clean cold start on prior).
    - When the physics prior is accurate, e_k has identical expectation across
      all rungs regardless of visitation proportions, so unvisited rungs stay
      unbiased relative to visited rungs.
    - As holds accumulate for rung r, posterior mean interpolates smoothly from
      prior_score_r to the observed per-turn cost, overriding any prior bias
      without double-counting.
    """

    def __init__(self, n_rungs: int, n_slow: int = 5, obs_std: float = 1.0,
                 prior_prec: float = 4.0, slope_prec: float = 16.0,
                 ts_scale: float = 1.0, *,
                 use_slow_features: bool = True,
                 eff_turns: float = 0.0,
                 decay_half_life: float = 0.0,
                 joint: bool = False,
                 native: int | None = None):
        if n_rungs < 1 or n_slow < 1:
            raise ValueError("n_rungs and n_slow must be >= 1")
        if joint and (use_slow_features or native is None or not 0 <= native < n_rungs
                      or n_rungs < 2):
            raise ValueError("joint needs use_slow_features False, n_rungs >= 2 and "
                             "native in [0, n_rungs)")
        if not (obs_std > 0 and prior_prec > 0 and slope_prec > 0 and ts_scale >= 0):
            raise ValueError("obs_std, prior_prec, slope_prec must be > 0 and ts_scale >= 0")
        if not (math.isfinite(eff_turns) and eff_turns >= 0.0
                and math.isfinite(decay_half_life) and decay_half_life >= 0.0):
            raise ValueError("eff_turns and decay_half_life must be finite >= 0")
        self.n_rungs = int(n_rungs)
        self.n_slow = int(n_slow)
        self.use_slow_features = bool(use_slow_features)
        self.dim = (1 + self.n_slow) if self.use_slow_features else 1
        self.obs_std = float(obs_std)
        self.prior_prec = float(prior_prec)
        self.slope_prec = float(slope_prec)
        self.ts_scale = float(ts_scale)
        self.eff_turns = float(eff_turns)
        self.decay_half_life = float(decay_half_life)
        self.joint = bool(joint)
        self.native = None if native is None else int(native)
        self.holds: list[_HoldObs] = []
        self.counts = [0] * self.n_rungs
        self._z: list[np.ndarray] | None = None
        self.delta_theta = [np.zeros(self.dim, dtype=np.float64) for _ in range(self.n_rungs)]
        self.draws = 0

    def add_hold(self, slow_x: list[float], r_held: int, b_bar: float, *,
                 turns: int = 1, t_end: int = 0, prior_pt: float = 0.0) -> None:
        if not (0 <= r_held < self.n_rungs):
            raise ValueError(f"r_held {r_held} out of range [0, {self.n_rungs})")
        if not math.isfinite(b_bar):
            return
        self.holds.append(_HoldObs(
            list(slow_x[:self.n_slow]), int(r_held), float(b_bar),
            turns=max(1, int(turns)), t_end=int(t_end),
            prior_pt=float(prior_pt) if math.isfinite(prior_pt) else 0.0,
        ))
        self.counts[r_held] += 1

    def hold_native(self) -> None:
        """Zero-signal guard: no exploration draw; every rung's residual is 0
        until the next redraw."""
        self._z = None
        self.delta_theta = [np.zeros(self.dim, dtype=np.float64) for _ in range(self.n_rungs)]

    def fit_joint(self, lspread_turn: float, *, t_now: int | None = None):
        """deep_ts_joint: the exact joint conjugate posterior of
        theta = [c_j, delta_r for r != native] (delta_native = 0) from
        y_k = (-b_bar_k - prior_pt_k) / lspread_turn = c_j + delta_(r_k) + eps,
        with each hold's prior frozen when it closed. Returns (mu_delta,
        cov_delta, c_j): mu_delta has every rung (native 0), cov_delta is the
        (R-1) x (R-1) marginal over the non-native rungs."""
        R = self.n_rungs
        others = [r for r in range(R) if r != self.native]
        pos = {r: i + 1 for i, r in enumerate(others)}
        lam0 = np.diag([JOINT_BASE_PREC] + [self.prior_prec] * (R - 1))
        Lam = lam0.copy()
        rhs = np.zeros(R, dtype=np.float64)
        if math.isfinite(lspread_turn) and lspread_turn > MIN_SPREAD:
            inv_var = 1.0 / (self.obs_std * self.obs_std)
            for h in self.holds:
                w = self._hold_weight(h, t_now)
                if not w > 0.0:
                    continue
                phi = np.zeros(R, dtype=np.float64)
                phi[0] = 1.0
                if h.r_held != self.native:
                    phi[pos[h.r_held]] = 1.0
                y = (-h.b_bar - h.prior_pt) / lspread_turn
                Lam += inv_var * w * np.outer(phi, phi)
                rhs += inv_var * w * y * phi
        eye = np.eye(R, dtype=np.float64)
        mu = np.linalg.solve(Lam, rhs)
        cov = np.linalg.solve(Lam, eye)
        cov = 0.5 * (cov + cov.T)
        mu_delta = np.zeros(R, dtype=np.float64)
        for r in others:
            mu_delta[r] = mu[pos[r]]
        return mu_delta, cov[1:, 1:], float(mu[0])

    def _sync_joint(self, lspread_turn: float, *, redraw: bool,
                    rng: np.random.Generator | None, t_now: int | None) -> bool:
        R = self.n_rungs
        if redraw:
            if self.ts_scale > 0.0:
                if rng is None:
                    raise ValueError("redraw=True with ts_scale > 0 requires rng")
                self._z = [rng.standard_normal(R - 1)]
            else:
                self._z = [np.zeros(R - 1, dtype=np.float64)]
            self.draws += 1
        elif self._z is None:
            self.delta_theta = [np.zeros(self.dim, dtype=np.float64) for _ in range(R)]
            return False
        mu_delta, cov_d, _ = self.fit_joint(lspread_turn, t_now=t_now)
        others = [r for r in range(R) if r != self.native]
        if self.ts_scale > 0.0:
            try:
                L = np.linalg.cholesky(cov_d)
            except np.linalg.LinAlgError:
                L = np.linalg.cholesky(cov_d + 1e-12 * np.eye(R - 1))
            noise = self.ts_scale * (L @ self._z[0])
        else:
            noise = np.zeros(R - 1, dtype=np.float64)
        sample = np.zeros(R, dtype=np.float64)
        for i, r in enumerate(others):
            sample[r] = mu_delta[r] + noise[i]
        if not np.all(np.isfinite(sample)):
            sample = np.zeros(R, dtype=np.float64)
        self.delta_theta = [np.array([sample[r]], dtype=np.float64) for r in range(R)]
        return True

    def _prior_prec_diag(self) -> np.ndarray:
        d = np.full(self.dim, self.slope_prec, dtype=np.float64)
        d[0] = self.prior_prec
        return d

    def _hold_weight(self, h: _HoldObs, t_now: int | None) -> float:
        w = min(1.0, float(h.turns) / self.eff_turns) if self.eff_turns > 0.0 else 1.0
        if self.decay_half_life > 0.0 and t_now is not None:
            age = max(0.0, float(t_now - h.t_end))
            w *= 0.5 ** (age / self.decay_half_life)
        return w

    def fit_posteriors(
        self,
        prior_money_pt: list[float],
        lspread_turn: float,
        slow_mean: list[float],
        slow_scale: list[float],
        clip: float,
        *,
        t_now: int | None = None,
    ) -> tuple[list[np.ndarray], list[np.ndarray], float]:
        """Compute exact Bayesian linear posterior (mean, cov) of residual
        delta_theta_r for every rung r, plus baseline centre c_j (money/turn)."""
        lam0_diag = self._prior_prec_diag()
        lam0 = np.diag(lam0_diag)
        cov0 = np.diag(1.0 / lam0_diag)
        if not self.holds or not (math.isfinite(lspread_turn) and lspread_turn > MIN_SPREAD):
            return ([np.zeros(self.dim, dtype=np.float64) for _ in range(self.n_rungs)],
                    [cov0.copy() for _ in range(self.n_rungs)],
                    0.0)
        weights = [self._hold_weight(h, t_now) for h in self.holds]
        w_tot = sum(weights)
        if not (math.isfinite(w_tot) and w_tot > 0.0):
            return ([np.zeros(self.dim, dtype=np.float64) for _ in range(self.n_rungs)],
                    [cov0.copy() for _ in range(self.n_rungs)],
                    0.0)
        errors = [-h.b_bar - float(prior_money_pt[h.r_held]) for h in self.holds]
        c_j = sum(w * e for w, e in zip(weights, errors)) / w_tot
        inv_var = 1.0 / (self.obs_std * self.obs_std)
        eye = np.eye(self.dim, dtype=np.float64)
        by_rung: list[list[tuple[np.ndarray, float, float]]] = [[] for _ in range(self.n_rungs)]
        for h, w, e in zip(self.holds, weights, errors):
            if not (w > 0.0):
                continue
            phi = np.empty(self.dim, dtype=np.float64)
            phi[0] = 1.0
            if self.use_slow_features:
                phi[1:] = scale_slow(h.slow_x, slow_mean, slow_scale, clip)
            y_res = (e - c_j) / lspread_turn
            by_rung[h.r_held].append((phi, y_res, w))
        means, covs = [], []
        for r in range(self.n_rungs):
            obs = by_rung[r]
            if not obs:
                means.append(np.zeros(self.dim, dtype=np.float64))
                covs.append(cov0.copy())
                continue
            X = np.stack([p for p, _, _ in obs], axis=0)
            y = np.array([v for _, v, _ in obs], dtype=np.float64)
            w_arr = np.array([wt for _, _, wt in obs], dtype=np.float64)
            Lam = lam0 + inv_var * (X.T @ (w_arr[:, None] * X))
            rhs = inv_var * (X.T @ (w_arr * y))
            mean_r = np.linalg.solve(Lam, rhs)
            cov_r = np.linalg.solve(Lam, eye)
            cov_r = 0.5 * (cov_r + cov_r.T)
            means.append(mean_r)
            covs.append(cov_r)
        return means, covs, c_j

    def sync(
        self,
        prior_money_pt: list[float],
        lspread_turn: float,
        slow_mean: list[float],
        slow_scale: list[float],
        clip: float,
        *,
        redraw: bool = False,
        rng: np.random.Generator | None = None,
        t_now: int | None = None,
    ) -> bool:
        """Keep `delta_theta` synchronized with newly frozen `(prior_money_pt,
        lspread_turn, slow_mean, slow_scale)` on every push while pinning the
        standard-normal exploration draw `_z` between Thompson redraws.

        - Before the first hold closes (or before the first redraw when
          `_z is None`): keeps `delta_theta == 0` (clean cold start on prior)
          and returns False.
        - When `redraw=True` and holds exist: draws fresh `_z` from `rng`
          (zero vector when `ts_scale == 0`), increments `draws`, and computes
          `delta_theta[r] = mean_r + ts_scale * (L_r @ _z[r])`.
        - When `redraw=False` and `_z is not None`: refits `(mean_r, cov_r)`
          under the current frozen scaling & prior and recomputes `delta_theta`
          using the pinned `_z` (zero RNG consumption, zero prior double-
          counting, exact coordinate alignment)."""
        if not self.holds:
            self._z = None
            self.delta_theta = [np.zeros(self.dim, dtype=np.float64) for _ in range(self.n_rungs)]
            return False
        if self.joint:
            return self._sync_joint(lspread_turn, redraw=redraw, rng=rng, t_now=t_now)
        if redraw:
            if self.ts_scale > 0.0:
                if rng is None:
                    raise ValueError("redraw=True with ts_scale > 0 requires rng")
                self._z = [rng.standard_normal(self.dim) for _ in range(self.n_rungs)]
            else:
                self._z = [np.zeros(self.dim, dtype=np.float64) for _ in range(self.n_rungs)]
            self.draws += 1
        elif self._z is None:
            self.delta_theta = [np.zeros(self.dim, dtype=np.float64) for _ in range(self.n_rungs)]
            return False
        means, covs, _ = self.fit_posteriors(
            prior_money_pt, lspread_turn, slow_mean, slow_scale, clip, t_now=t_now,
        )
        eye = np.eye(self.dim, dtype=np.float64)
        updated = []
        for r in range(self.n_rungs):
            m_r = means[r]
            if self.ts_scale > 0.0:
                cov_r = covs[r]
                try:
                    L = np.linalg.cholesky(cov_r)
                except np.linalg.LinAlgError:
                    L = np.linalg.cholesky(cov_r + 1e-12 * eye)
                sample = m_r + self.ts_scale * (L @ self._z[r])
            else:
                sample = m_r.copy()
            if not np.all(np.isfinite(sample)):
                sample = np.zeros(self.dim, dtype=np.float64)
            updated.append(sample)
        self.delta_theta = updated
        return True

    def redraw(
        self,
        prior_money_pt: list[float],
        lspread_turn: float,
        slow_mean: list[float],
        slow_scale: list[float],
        clip: float,
        rng: np.random.Generator,
        *,
        t_now: int | None = None,
    ) -> bool:
        """Draw a fresh posterior Thompson sample for every rung from `rng`.
        Before the first hold closes, leaves delta_theta at 0 (clean cold start)
        and returns False."""
        return self.sync(prior_money_pt, lspread_turn, slow_mean, slow_scale,
                         clip, redraw=True, rng=rng, t_now=t_now)

    def export_params(self, prior_score: list[float]) -> tuple[list[float], list[list[float]]]:
        """Fold `prior_score[r]` into `bias[r]` and return (bias[R], w[R][n_slow])."""
        bias, weights = [], []
        for r in range(self.n_rungs):
            p = float(prior_score[r]) if r < len(prior_score) and math.isfinite(prior_score[r]) else 0.0
            dt = self.delta_theta[r]
            b = p + float(dt[0])
            bias.append(b if math.isfinite(b) else 0.0)
            if self.use_slow_features:
                weights.append([float(v) if math.isfinite(v) else 0.0 for v in dt[1:]])
            else:
                weights.append([0.0] * self.n_slow)
        return bias, weights
