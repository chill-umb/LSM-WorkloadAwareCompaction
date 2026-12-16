"""L0's target-rung learner (turn_l0_target_rungs 1): a closed-form cost
curve over the L0 trigger K, L0's own bill, and a Bayesian correction of the
curve fitted to that bill. Pure NumPy: the trainer that uses it imports no
PyTorch.

- L0PriorV2: L0's cost per turn at any K, from the run's live counters and
  this machine's cost model 2 prices. L0's quiet reads grow with the mean L0
  file count n(K) = n_queue + K/2 (probes, filter passes, seeks and reopens
  linearly; hidden steps with its square); the L0 -> L1 merges' bytes fall
  as 1/K (each merge rewrites the L1 overlap m_1 C_1 once per K flushes),
  priced as cost model 2 prices a job, interference included.
- L0OwedCleanBill: L0's bill of one turn: its quiet reads, the L0 -> L1
  merges that finished, and the change in L0's bytes at the running price
  per merged byte (bytes flushed are charged as they land, refunded as a
  merge takes them out).
- StructuredL0Bayes: the bill less the curve's forecast, per hold of
  constant K, fitted to c_0 + w_inv (1/K - 1/K_nat) + w_lin (K - K_nat)
  (both slopes on a standardised scale); Thompson draws of the slopes move
  the curve's scores.

No foreknowledge: every quantity starts cold each run and comes from the
run's own logs or the machine's calibration (plugin_config.json).
"""

from __future__ import annotations

import bisect
import copy
import math

import numpy as np

from learner import debt_bill as DB
from learner import learned2 as L2

cm = L2.cm

# level_reads counters priced linearly in the mean L0 file count; the hidden
# steps (H_KEY) are priced with its square. Block reads use false positives
# only — max(0, filter_passes[0] - filter_hits[0]) — because true-positive
# hits are conserved across levels when K changes (shrinking K moves hits
# from L0 to L1 rather than eliminating them).
LINEAR_READS = {"probes": "probe", "seeks": "seek",
                "get_reopens": "reopen", "iter_reopens": "reopen"}
H_KEY = "hidden_steps"
MIN_SPREAD = 1e-12
RNG_SALT = 0x4C305453     # "L0TS": the L0 draws' own stream


def l0_read_counts(block: dict) -> dict:
    """L0's raw read counts of one turn by step type (online prices: the
    prior keeps counts and prices them with the current prices): probe,
    block (false-positive block reads only: filter_passes - filter_hits),
    seek, reopen, and hidden steps as step."""
    out = {"probe": 0.0, "block": 0.0, "seek": 0.0, "reopen": 0.0}
    for name, x in LINEAR_READS.items():
        out[x] += float(block[name][0])
    out["block"] = max(0.0, float(block["filter_passes"][0]) - float(block["filter_hits"][0]))
    out["step"] = float(block[H_KEY][0])
    return out


def l0_read_parts(pricing, block: dict) -> tuple[float, float]:
    """(linear, hidden-step) parts of L0's quiet read cost of one turn, in
    money with beta_r applied, from a level_reads block's entry 0, priced at
    L0's own prices (pricing.l0_price)."""
    c = l0_read_counts(block)
    lin = sum(pricing.l0_price(x) * c[x] for x in ("probe", "block", "seek", "reopen"))
    hst = pricing.l0_price("step") * c["step"]
    return pricing.beta_r * lin, pricing.beta_r * hst


def window_inputs(pricer, lo: int, hi: int) -> dict:
    """The L0 prior's and bill's inputs of the host-log window (lo, hi), the
    one merge_prices prices: flush bytes and files, the L0 -> L1 jobs that
    finished, their source bytes, and the window's quiet cost per
    operation by step type."""
    recs = pricer.recs
    i0 = bisect.bisect_right(pricer.job_idx, lo)
    i1 = bisect.bisect_left(pricer.job_idx, hi)
    flush_bytes, flush_files = 0.0, 0
    for i in pricer.job_idx[i0:i1]:
        r = recs[i]
        if r.get("type") == "flush_end":
            flush_bytes += float(r.get("x", 0))
            flush_files += max(1, int(r.get("files", 1)))
    l0_jobs = [jb for jb in pricer.jobs[i0:i1] if jb.kind == "l0"]
    a, b = recs[lo], recs[hi]
    counts = cm.difference(cm._counts(a, pricer.names), cm._counts(b, pricer.names))
    ops = max(1, int(b["op"]) - int(a["op"]))
    # P1 (2026-12-14): the window's operations and wall seconds, for the L0
    # merges' busy share of the turn.
    turn_s = (max(1e-6, (float(b["t_us"]) - float(a["t_us"])) / 1e6)
              if ("t_us" in a and "t_us" in b) else None)
    return {"flush_bytes": flush_bytes, "flush_files": flush_files, "l0_jobs": l0_jobs,
            "s0_done": sum(jb.s for jb in l0_jobs), "rho": cm.rho_of(pricer.p.v2, counts, ops),
            "rho_counts": {x: float(counts[x]) / ops for x in cm.STEP_TYPES},
            "turn_ops": float(ops), "turn_s": turn_s}


class L0PriorV2:
    """L0's tiered cost curve: predict_turn_cost(K) in money per turn.

    L0's mean file count at trigger K (P1, 2026-12-14; spec ~/node_ops/drafts/
    2026-12-14-calibration-and-l0-prior-fixes-spec.md): between L0 merges L0
    holds 0 .. K-1 files equally often, (K - 1) / 2 on average; for the share
    b(K) of the turn an L0 merge runs it holds K, so
    n_cycle(K) = (K - 1) / 2 + b(K) (K + 1) / 2. The observed count is the
    plugin's n0 at each turn's end, which leaves out the files being merged
    (controller/plugin.cc: num_files - num_files_compacting), plus b K, the K
    files a running merge holds times the share b of the turn the turn's own
    L0 jobs ran (owner, 2026-12-14: b K, not the spec's 0.5 b (K + 1); in the
    Tier 2 replay of 284 runs it sat closer to the logged full count n0_all in
    every K and mode); its EMA is n_obs_ema. The queue
    above the cycle is nq = max(0, n_obs_ema - n_cycle(k_ema)), and reads at K
    scale by (nq + n_cycle(K)) / n_obs_ema. This replaces K / 2, which counted
    0.75 files of phantom queue at K 8 and, on a tree starting at K 8 with L0
    empty, put the reference at 4 files where L0 held about 1.
    """

    def __init__(self, pricing, half_life: float = 16.0, raw_counts: bool = False,
                 duty_cap: bool = False, fg_threads: float = 1.0):
        """raw_counts (online prices): the read EMAs are kept as counts and
        priced at the current prices in predict_turn_cost, so a price change
        reprices the whole history; duty_cap: the interference is scaled down
        when the foreground's priced busy share exceeds fg_threads. Both off:
        the original curve, unchanged."""
        if not (math.isfinite(half_life) and half_life > 0):
            raise ValueError(f"half_life must be finite and > 0, not {half_life!r}")
        if not (math.isfinite(fg_threads) and fg_threads > 0):
            raise ValueError(f"fg_threads must be finite and > 0, not {fg_threads!r}")
        self.p = pricing
        self.raw_counts = bool(raw_counts)
        self.duty_cap = bool(duty_cap)
        self.fg_threads = float(fg_threads)
        self.l0_cnt_ema = {x: 0.0 for x in ("probe", "block", "seek", "reopen", "step")}
        self.rho_cnt_ema = {x: 0.0 for x in cm.STEP_TYPES}
        self.has_raw_counts = False
        self.alpha = 1.0 - 0.5 ** (1.0 / half_life)
        self.turns = 0
        self.r0_lin = self.r0_hst = self.nq = self.k_ema = self.i0 = 0.0
        self.rho = {x: 0.0 for x in cm.STEP_TYPES}
        self.f_bytes = 0.0
        self.has_flush = False
        self.o_ratio = self.sat0 = self.rx = 1.0
        self.has_l0_merge = False
        self.m1_c1 = 0.0
        self.n_obs_ema = 0.0
        self.turn_ops_ema = 64000.0

    def _ema(self, cur: float, val: float) -> float:
        return val if self.turns == 1 else (1.0 - self.alpha) * cur + self.alpha * val

    def _merge_stats(self, K: float) -> tuple[float, float, float]:
        """(tau, y, t_dev) of a turn's L0 merges at trigger K: their price,
        their bytes for kappa^B, and their device seconds."""
        if not self.has_flush or self.i0 <= 0 or self.f_bytes <= 0 or self.m1_c1 <= 0 \
                or not K > 0:
            return (0.0, 0.0, 0.0)
        v2 = self.p.v2
        s_turn = self.i0
        fl_turn = s_turn / self.f_bytes
        o_turn = (fl_turn / K) * (self.o_ratio * self.m1_c1)
        x_turn = self.rx * (s_turn + o_turn)
        jobs_turn = fl_turn / (K * self.sat0)
        tau = jobs_turn * v2.job["l0"] + v2.c_cr * (s_turn + o_turn) + v2.c_w * x_turn
        y = x_turn + v2.lam * (s_turn + o_turn)
        return (tau, y, tau / v2.p_dev)

    def _n_cycle(self, K: float) -> float:
        """L0's mean file count over a cycle at trigger K (no queue)."""
        _, _, t_dev = self._merge_stats(K)
        t_turn = max(self.turn_ops_ema / max(self.p.q_bar, 1.0), 1e-4)
        b_k = min(1.0, t_dev / t_turn) if t_dev > 0.0 else 0.0
        return 0.5 * (K - 1.0) + 0.5 * b_k * (K + 1.0)

    def update(self, k_now: float, n_l0_obs: float, m1_c1: float, r0_lin_turn: float,
               r0_hst_turn: float, flush_bytes: float, flush_files: int, l0_jobs: list,
               rho_turn: dict, turn_ops: float = 64000.0, turn_s: float | None = None,
               l0_counts: dict | None = None, rho_counts: dict | None = None) -> None:
        """One priced turn at trigger k_now with n_l0_obs L0 files (those not
        being merged) at its end; turn_ops and turn_s are its operations and
        wall seconds (turn_s None: turn_ops / q_bar). With raw_counts,
        l0_counts (l0_read_counts) and rho_counts (window_inputs) are
        required."""
        self.turns += 1
        if self.raw_counts:
            if l0_counts is None or rho_counts is None:
                raise ValueError("raw_counts needs l0_counts and rho_counts every turn")
            for x in self.l0_cnt_ema:
                self.l0_cnt_ema[x] = self._ema(self.l0_cnt_ema[x], float(l0_counts.get(x, 0.0)))
            for x in cm.STEP_TYPES:
                self.rho_cnt_ema[x] = self._ema(self.rho_cnt_ema[x], float(rho_counts.get(x, 0.0)))
            self.has_raw_counts = True
        self.m1_c1 = float(m1_c1)
        self.r0_lin = self._ema(self.r0_lin, r0_lin_turn)
        self.r0_hst = self._ema(self.r0_hst, r0_hst_turn)
        self.k_ema = self._ema(self.k_ema, k_now)
        self.i0 = self._ema(self.i0, flush_bytes)
        self.turn_ops_ema = self._ema(self.turn_ops_ema, float(turn_ops))
        for x in cm.STEP_TYPES:
            self.rho[x] = self._ema(self.rho[x], float(rho_turn.get(x, 0.0)))
        # The turn's L0-merge busy share: its L0 jobs' spans (or their
        # priced device time) over the turn's seconds.
        dt = (float(turn_s) if (turn_s is not None and turn_s > 0.0)
              else float(turn_ops) / max(self.p.q_bar, 1.0))
        if l0_jobs and dt > 0.0:
            span = sum(jb.span_s if (jb.span_s is not None and jb.span_s > 0.0)
                       else cm.job_price(self.p.v2, jb) / self.p.v2.p_dev for jb in l0_jobs)
            b_turn = min(1.0, span / dt)
        else:
            b_turn = 0.0
        n_obs_turn = max(0.0, float(n_l0_obs)) + b_turn * float(k_now)
        self.n_obs_ema = self._ema(self.n_obs_ema, n_obs_turn)
        if flush_files > 0 and flush_bytes > 0:
            f_t = flush_bytes / flush_files
            self.f_bytes = f_t if not self.has_flush else 0.9 * self.f_bytes + 0.1 * f_t
            self.has_flush = True
        if l0_jobs and self.f_bytes > 0 and self.m1_c1 > 0:
            s = sum(jb.s for jb in l0_jobs)
            o = sum(jb.o for jb in l0_jobs)
            x = sum(jb.x for jb in l0_jobs)
            if s > 0:
                merged = s / self.f_bytes
                rat = min(3.0, max(0.05, (o / merged) * k_now / self.m1_c1))
                sat = max(1.0, (s / len(l0_jobs)) / (k_now * self.f_bytes))
                rx_t = min(1.5, max(0.1, x / (s + o))) if s + o > 0 else 1.0
                if not self.has_l0_merge:
                    self.o_ratio, self.sat0, self.rx = rat, sat, rx_t
                    self.has_l0_merge = True
                else:
                    self.o_ratio = 0.85 * self.o_ratio + 0.15 * rat
                    self.sat0 = 0.85 * self.sat0 + 0.15 * sat
                    self.rx = 0.85 * self.rx + 0.15 * rx_t
        # After the merge statistics, so the cycle uses this turn's.
        self.nq = max(0.0, self.n_obs_ema - self._n_cycle(self.k_ema))

    def predict_turn_cost(self, K: float) -> tuple[float, float, float, float]:
        """(total, quiet reads, direct merge, interference), money per turn."""
        if self.turns == 0 or self.k_ema <= 0 or not K > 0:
            return (0.0, 0.0, 0.0, 0.0)
        nq = max(0.0, self.n_obs_ema - self._n_cycle(self.k_ema))
        n_ref = max(0.5, self.n_obs_ema)
        n_k = max(0.5, nq + self._n_cycle(K))
        rho_k = n_k / n_ref
        if self.raw_counts and self.has_raw_counts:
            p = self.p
            base, br = p.v2.base, p.beta_r
            c = self.l0_cnt_ema
            # L0's own quiet reads use L0's prices (RAM L0 on bigger-than-RAM).
            r0_lin = br * sum(p.l0_price(x) * c[x] for x in ("probe", "block", "seek", "reopen"))
            r0_hst = br * p.l0_price("step") * c["step"]
            # Foreground read density for compaction interference MUST keep
            # all-level pooled base[x]: L0 merges slow down deep SSD reads too.
            rho = {x: base[x] * self.rho_cnt_ema[x] for x in cm.STEP_TYPES}
        else:
            r0_lin, r0_hst, rho = self.r0_lin, self.r0_hst, self.rho
        r0 = r0_lin * rho_k + r0_hst * rho_k * rho_k
        if not self.has_flush or self.i0 <= 0 or self.f_bytes <= 0 or self.m1_c1 <= 0:
            return (r0, r0, 0.0, 0.0)
        v2, p = self.p.v2, self.p
        tau, y, t_dev = self._merge_stats(K)

        def interference(types) -> float:
            return p.q_bar * sum(rho[x] * (v2.kappa_b[x] * y + v2.kappa_j[x]["l0"] * t_dev)
                                 for x in types)
        direct = p.beta_w * tau
        interf = p.beta_r * interference(cm.READ_TYPES) + p.beta_w * interference(cm.WRITE_TYPES)
        if self.duty_cap:
            # The foreground's priced busy share (core-seconds per second);
            # interference cannot slow more than the foreground threads run.
            fg_duty = p.q_bar * sum(rho[x] for x in cm.STEP_TYPES) / v2.p_dev
            if fg_duty > self.fg_threads:
                interf *= self.fg_threads / fg_duty
        return (r0 + direct + interf, r0, direct, interf)

    def snapshot(self) -> "L0PriorV2":
        """A copy of the curve's state (its own dicts), to price later with
        other prices (online prices' hold repricing)."""
        snap = copy.copy(self)
        snap.rho = dict(self.rho)
        snap.l0_cnt_ema = dict(self.l0_cnt_ema)
        snap.rho_cnt_ema = dict(self.rho_cnt_ema)
        return snap


class L0OwedCleanBill:
    """L0's bill per turn: quiet reads + finished L0 -> L1 merges + the
    change in L0's rebuilt bytes at the running price per merged byte."""

    def __init__(self, B: list):
        self.sizes = DB.TreeSizes(B)
        self.p_l0_per_s = 0.0
        self.p_l0_init = False

    def b0(self) -> float:
        return float(self.sizes.sizes[0]) if self.sizes.sizes else 0.0

    def turn(self, flush_bytes: float, jobs: list, r0_lin: float, r0_hst: float,
             m0_total: float, s0_done: float, prior: L0PriorV2, k_now: float) -> dict:
        """One turn: `flush_bytes` and `jobs` (debt_bill.finished) move the
        rebuilt sizes; `m0_total` is the L0 -> L1 merges' price (merge_prices),
        `s0_done` their source bytes; `prior` is already updated this turn."""
        b0_prev = self.b0()
        self.sizes.apply(flush_bytes, jobs)
        b0 = self.b0()
        if s0_done > 0:
            p_cur = m0_total / s0_done
            self.p_l0_per_s = p_cur if not self.p_l0_init else 0.85 * self.p_l0_per_s + 0.15 * p_cur
            self.p_l0_init = True
            p_use = self.p_l0_per_s
        elif not self.p_l0_init and prior.has_flush and prior.i0 > 0:
            _, _, direct, interf = prior.predict_turn_cost(k_now)
            p_use = (direct + interf) / prior.i0
        else:
            p_use = self.p_l0_per_s
        owed = (b0 - b0_prev) * p_use
        return {"bill": r0_lin + r0_hst + m0_total + owed, "r0_lin": r0_lin, "r0_hst": r0_hst,
                "m0_total": m0_total, "owed_delta": owed, "p_use": p_use, "b0": b0}


def cap_scores(scores: list, cap: float, *, anchor: str = "zero",
               legal: "list[bool] | None" = None) -> list:
    """Smooth saturation of standardised prior scores.
    - cap <= 0: finite floats (0.0 for non-finite), no saturation.
    - anchor "zero" (legacy): cap * tanh(s / cap).
    - anchor "best": shift by m = max over the legal finite scores (all
      finite scores when no legal rung is finite) before cap * tanh((s - m) / cap),
      so the best legal rung sits at 0.0 and worse rungs in [-cap, 0.0]."""
    if anchor not in ("zero", "best"):
        raise ValueError(f"anchor must be 'zero' or 'best', not {anchor!r}")
    if not cap > 0.0:
        return [float(s) if math.isfinite(s) else 0.0 for s in scores]
    if anchor == "zero":
        return [cap * math.tanh(float(s) / cap) if math.isfinite(s) else 0.0 for s in scores]
    if legal is not None and len(legal) == len(scores):
        idxs = [i for i, (s, ok) in enumerate(zip(scores, legal)) if ok and math.isfinite(s)]
    else:
        idxs = []
    if not idxs:
        idxs = [i for i, s in enumerate(scores) if math.isfinite(s)]
    m = max((float(scores[i]) for i in idxs), default=0.0)
    return [cap * math.tanh((float(s) - m) / cap) if math.isfinite(s) else 0.0 for s in scores]


def _weighted_median(ys: list, ws: list) -> float:
    """First y (ascending) whose cumulative weight reaches half the total."""
    order = sorted(zip(ys, ws), key=lambda t: t[0])
    half = 0.5 * sum(ws)
    acc = 0.0
    for y, w in order:
        acc += w
        if acc >= half:
            return float(y)
    return float(order[-1][0])


class StructuredL0Bayes:
    """Conjugate Gaussian fit of the bill-minus-forecast residual per hold
    to theta = [c_0, w_inv, w_lin] on phi(K), and Thompson draws of the
    slopes."""

    def __init__(self, k_rungs: list, slope_prec: float = 1.0, obs_std: float = 1.0,
                 ts_scale: float = 0.25, eff_turns: float = 16.0, decay_turns: float = 48.0,
                 seed: int = 0, huber_delta: float = 0.0):
        ks = [float(k) for k in k_rungs]
        if not ks or any(not (k > 0 and math.isfinite(k)) for k in ks) or ks != sorted(set(ks)):
            raise ValueError(f"k_rungs must be ascending positive numbers, not {k_rungs!r}")
        if (isinstance(huber_delta, bool) or not math.isfinite(huber_delta)
                or huber_delta < 0.0):
            raise ValueError(f"huber_delta must be a finite number >= 0, not {huber_delta!r}")
        self.huber_delta = float(huber_delta)
        self.k_rungs = ks
        self.inv_span = max(1e-9, 1.0 / ks[0] - 1.0 / ks[-1])
        self.lin_span = max(1e-9, ks[-1] - ks[0])
        self.k_nat = None
        self.slope_prec = float(slope_prec)
        self.obs_std = float(obs_std)
        self.ts_scale = float(ts_scale)
        self.eff_turns = float(eff_turns)
        self.decay_turns = float(decay_turns)
        self.rng = np.random.default_rng(int(seed) ^ RNG_SALT)
        self.holds = []          # (k_held, b_bar, turns, t_end, prior_pt)
        self.w_draw = np.zeros(2)
        self.draws = 0
        self.guarded = False
        self.mu = np.zeros(3)
        self.cov = np.diag([1e3, 1.0 / self.slope_prec, 1.0 / self.slope_prec])

    def set_k_nat(self, k_nat: float) -> None:
        if not (k_nat > 0 and math.isfinite(k_nat)):
            raise ValueError(f"k_nat must be positive, not {k_nat!r}")
        self.k_nat = float(k_nat)

    def phi(self, k: float) -> np.ndarray:
        """[1, (1/K - 1/K_nat) / inv_span, (K - K_nat) / lin_span]: any K > 0."""
        if self.k_nat is None:
            raise ValueError("k_nat is unset (turn_start's k_cfg)")
        k = float(k)
        return np.array([1.0, (1.0 / k - 1.0 / self.k_nat) / self.inv_span,
                         (k - self.k_nat) / self.lin_span])

    def add_hold(self, k_held: float, b_bar: float, turns: int, t_end: int,
                 prior_pt: float) -> None:
        """A closed hold at K = k_held: mean bill b_bar per turn, and the
        curve's own forecast as prior_pt = -(mean forecast), so the residual
        is forecast minus bill whatever the run's baseline."""
        self.holds.append((float(k_held), float(b_bar), int(turns), int(t_end), float(prior_pt)))

    def fit(self, lspread: float, t_now: int) -> tuple[np.ndarray, np.ndarray]:
        lam = np.diag([1e-3, self.slope_prec, self.slope_prec])
        rhs = np.zeros(3)
        inv_var = 1.0 / (self.obs_std * self.obs_std)
        rows = []
        for k_held, b_bar, turns, t_end, prior_pt in self.holds:
            w = min(1.0, turns / self.eff_turns) * 0.5 ** (max(0, t_now - t_end) / self.decay_turns)
            if w <= 1e-6:
                continue
            x = self.phi(k_held)
            y = (-b_bar - prior_pt) / lspread
            if self.huber_delta > 0.0:
                rows.append((x, y, w))
                continue
            lam += inv_var * w * np.outer(x, x)
            rhs += inv_var * w * y * x
        if self.huber_delta > 0.0 and rows:
            mu = np.array([_weighted_median([r[1] for r in rows], [r[2] for r in rows]), 0.0, 0.0])
            for _ in range(4):
                lam = np.diag([1e-3, self.slope_prec, self.slope_prec])
                rhs = np.zeros(3)
                for x, y, w in rows:
                    res = y - float(x @ mu)
                    hw = 1.0 if abs(res) <= self.huber_delta else self.huber_delta / abs(res)
                    wt = inv_var * w * hw
                    lam += wt * np.outer(x, x)
                    rhs += wt * y * x
                inv = np.linalg.inv(lam)
                mu = inv @ rhs
            self.mu = mu
            self.cov = 0.5 * (inv + inv.T)
            return self.mu, self.cov
        inv = np.linalg.inv(lam)
        self.mu = inv @ rhs
        self.cov = 0.5 * (inv + inv.T)
        return self.mu, self.cov

    def sync(self, lspread: float, t_now: int, redraw: bool) -> None:
        """Refit; with `redraw`, a fresh draw of the slopes (their posterior
        mean when ts_scale is 0) pinned until the next."""
        self.guarded = False
        mu, cov = self.fit(lspread, t_now)
        if not redraw:
            return
        mu_w, cov_w = mu[1:], cov[1:, 1:]
        if self.ts_scale > 0:
            chol = np.linalg.cholesky(cov_w + 1e-12 * np.eye(2))
            self.w_draw = mu_w + self.ts_scale * (chol @ self.rng.standard_normal(2))
        else:
            self.w_draw = np.array(mu_w)
        self.draws += 1

    def hold_native(self) -> None:
        """The zero-signal guard: no correction, and bias all 0."""
        self.w_draw = np.zeros(2)
        self.guarded = True

    def export_bias(self, prior_score: list) -> list:
        """L0's score per K rung: the curve's score plus the drawn slopes."""
        if self.guarded:
            return [0.0] * len(self.k_rungs)
        return [float(prior_score[r]) + float(self.phi(k)[1:] @ self.w_draw)
                for r, k in enumerate(self.k_rungs)]


class L0Spread:
    """L0's bill spread per turn (money/turn): successive differences of
    hold means first, then of turn bills scaled to a hold, then plain
    standard deviations, then |mean| / 5, then 1."""

    def __init__(self, hold_turns: int):
        from learner.deep_prior import LocalDiffSpread
        from learner.turn_trainer import Running
        self.hold_turns = int(hold_turns)
        self.hold_diff = LocalDiffSpread()
        self.turn_diff = LocalDiffSpread()
        self.hold_b = Running(1)
        self.turn_b = Running(1)

    def add_turn(self, bill: float) -> None:
        if math.isfinite(bill):
            self.turn_diff.add(bill)
            self.turn_b.add([-bill])

    def add_hold(self, b_bar: float, k_int: int, settled: bool) -> None:
        if math.isfinite(b_bar):
            self.hold_diff.add(b_bar, group=k_int, settled=settled)
            self.hold_b.add([-b_bar])

    def turn_spread(self) -> float:
        root = math.sqrt(self.hold_turns)
        s = self.hold_diff.std(min_pairs=2)
        if s is not None:
            return max(s, MIN_SPREAD)
        s = self.turn_diff.std(min_pairs=2)
        if s is not None:
            return max(s / root, MIN_SPREAD)
        if self.hold_b.n >= 2:
            s = self.hold_b.std()[0]
            if math.isfinite(s) and s > MIN_SPREAD:
                return s
        if self.turn_b.n >= 2:
            s = self.turn_b.std()[0] / root
            if math.isfinite(s) and s > MIN_SPREAD:
                return s
        if self.turn_b.n >= 1:
            m = abs(self.turn_b.mean[0]) * 0.2
            if math.isfinite(m) and m > MIN_SPREAD:
                return m
        return 1.0
