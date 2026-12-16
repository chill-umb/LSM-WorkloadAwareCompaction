"""Online prices (zero calibration, phase 2): every cost-model-2 price measured
live from the run's own host log (schema 5 "cost" records, job records and
fg counters), so a controller run needs no machine calibration.

Spec ~/node_ops/drafts/2026-12-15-zero-calibration-online-pricing-spec.md §2,
with its changes after gate zcgate-20261215 (
~/node_ops/diag/2026-12-15-rl-cost-sampler-check/):
- c_f is the all-level negative probe (kProbeNeg) with no inner-timer
  subtraction (the probe timer restarts after the sampler's bookkeeping, so
  the timer's extra time is outside each probe); extra_timer_ns and the L0
  subset c_f_l0 are telemetry only.
- Once a metric has 30 samples, each drain's (cost record's) quiet mean is
  winsorized to [0.25, 4] x the current estimate before it enters the
  16-turn EMA (a single 0.6 ms writeback stall cannot move a price). Put
  and get_fixed instead clip to [0.5, 2] x the median of their last 64
  quiet drain means once 8 are in (Tier 3 R&D fix 2: in W4 ~15% of quiet
  Put drains hold a 1-8 ms memtable-switch pause, and clipping to 4x the
  EMA let the clipped spikes ratchet the EMA from 0.74 to 3-4 us).
- Slowdowns are per unit: a block read (probe_pos), a sorted-run seek
  (run_seek) and a scan step (scan_steps); the filter probe and the Put get
  0 (a Put is faster during a flush: the new memtable is empty).
- Jobs: solo jobs (overlap <= 5% of their span) weigh 1, overlapping ones
  0.1; the per-kind job prices shrink toward the seeds with weight 5
  (flush, deep) or 20 (L0: its fixed part is not identifiable beside c_w
  at 0.5-1.6 GB per merge) and are clamped to [0.5, 25] ms (Tier 3 R&D
  fix 3).
- c_set sums SetOptions over all five buckets.
- c_get0 is kGetFixed (a timed Get less its timed parts and one clock read
  per part, inside the same Get) less the inner timers' remaining extra
  time per Get, inner parts x (extra_timer_ns - clk_ns), with extra_timer_ns
  bounded (Tier 3 R&D fix 1: the closure untimed Get less a different timed
  Get's parts swung 0.02-10 us in W4, where Gets read the SSD).
Opt-in only (trainer setting online_prices 1); nothing here runs otherwise.
Tier 3 R&D fixes: ~/node_ops/diag/2026-12-16-tier3-prices/rd_analysis_tier3.md §6.
"""

from __future__ import annotations

import math
from collections import deque

from .prices import Pricing, cost_model_v2 as cm

COST_METRICS = ("get_clean", "get_timed", "get_inner_calls", "memtable",
                "probe_neg", "probe_pos", "probe_neg_l0", "get_fixed",
                "run_seek", "scan_seek", "scan_steps", "put", "set_options",
                "probe_pos_l0", "run_seek_l0")
M = {name: i for i, name in enumerate(COST_METRICS)}
VALID_COST_ROWS = (13, len(COST_METRICS))
BUCKETS = ("quiet", "l0", "deep", "flush", "multi")
NB = len(BUCKETS)
LOADED = (1, 2, 3, 4)
KIND_BUCKET = {"l0": 1, "deep": 2, "flush": 3}

# Hardware-neutral seeds (spec §2.1.1), core-seconds; only the prior of a
# price with few live samples.
SEED_CORE_SECONDS = {
    "probe": 2.0e-7, "block": 2.5e-6, "seek": 2.0e-6, "reopen": 1.0e-5,
    "step": 4.0e-7, "iblock": 0.0, "memtable": 4.0e-7, "get0": 4.0e-7,
    "scan0": 2.0e-6, "put": 1.2e-6, "c_w": 1.5e-9, "c_cr": 0.0,
    "job_flush": 0.005, "job_l0": 0.008, "job_deep": 0.007, "job_move": 0.005,
    "c_set": 0.002,
}
# Per-unit slowdown seeds (R&D addendum §4.2.3).
SEED_KAPPA = {"probe_pos": 0.15, "run_seek": 0.12, "scan_steps": 0.03}
KAPPA_UNITS = tuple(SEED_KAPPA)
# Cost model 2 step type -> the unit whose slowdown it takes (None: 0).
KAPPA_OF_TYPE = {"probe": None, "block": "probe_pos", "memtable": "probe_pos",
                 "get0": "probe_pos", "reopen": "probe_pos", "seek": "run_seek",
                 "scan0": "run_seek", "step": "scan_steps", "iblock": "scan_steps",
                 "put": None}

FG_HALF_LIFE = 16.0          # turns
FG_N0 = 30.0                 # pseudo-samples toward the seed
WINSOR = (0.25, 4.0)
WINSOR_MIN = 30.0
# Put and get_fixed: clip each quiet drain mean to these multiples of the
# median of the last MEDIAN_WINDOW quiet drain means, once MEDIAN_MIN are in.
MEDIAN_METRICS = ("put", "get_fixed")
MEDIAN_WINSOR = (0.5, 2.0)
MEDIAN_WINDOW = 64
MEDIAN_MIN = 8
# c_get0: extra_timer_ns is bounded to [clk, max(clk + 50, 2.5 clk)] ns, and
# is EXTRA_TIMER_FALLBACK_NS (at most 2.5 clk) until it can be measured.
EXTRA_TIMER_SPAN_NS = 50.0
EXTRA_TIMER_FALLBACK_NS = 55.0
KAPPA_WINDOW = 4             # turns
KAPPA_MIN = 16               # samples per bucket in the window
KAPPA_MAX = 3.0
KAPPA_PRIOR_ANY = 30.0
KAPPA_PRIOR_KIND = 200.0
JOB_DECAY = 0.5 ** (1.0 / 200.0)
JOB_SOLO_FRAC = 0.05
JOB_OVERLAP_WEIGHT = 0.1
JOB_PRIOR = {"flush": 5.0, "l0": 20.0, "deep": 5.0}   # pseudo-jobs toward the seed
JOB_CLAMP = (0.0005, 0.025)  # seconds, flush / l0 / deep
MOVE_PRIOR = 5.0
C_W_MIN = 1e-11
RATE_HALF_LIFE = 16.0
JOB_KINDS = ("flush", "l0", "deep")


def _decay(half_life: float) -> float:
    return 0.5 ** (1.0 / half_life)


def _ok(r: dict) -> bool:
    return r.get("ok", 1) in (True, 1, "1", "true")


def cost_rows(r: dict) -> list:
    """A cost record's rows, checked: 13 (schema 5) or 15 (schema 6) rows,
    each [nanos, count] per bucket and the multi bucket's job count."""
    rows = r.get("m")
    if not isinstance(rows, list) or len(rows) not in VALID_COST_ROWS or \
            any(not isinstance(row, list) or len(row) != 2 * NB + 1 for row in rows):
        raise ValueError(f"cost record at op {r.get('op')} is not schema 5/6's 13 or 15 x 11")
    return rows


def _union_length(spans: list) -> float:
    total, end = 0.0, -math.inf
    for a, b in sorted(spans):
        if b <= end:
            continue
        total += b - max(a, end)
        end = b
    return total


# ----------------------------------------------------------------- jobs
class OnlineJobFitter:
    """span_s = c_job[kind] + c_w x for flushes, L0 merges and deep merges
    (one c_w; c_cr folded in, 0), a decayed weighted least squares over every
    finished job with the seeds as a prior; trivial moves: a decayed mean."""

    def __init__(self):
        self.seed = {k: SEED_CORE_SECONDS["job_" + k] for k in JOB_KINDS}
        self.A = [[0.0] * 4 for _ in range(4)]
        self.b = [0.0] * 4
        self.c_w0 = None
        self.x_ref = None
        self.move_w = self.move_s = 0.0
        self.running = {}        # ("f"|"c", job) -> begin t_us, non-trivial only
        self.done = deque()      # (t_begin, t_end) of finished non-trivial jobs
        self.n = {k: 0 for k in (*JOB_KINDS, "move")}
        self.n_solo = 0
        self.last = None
        self.c_w = SEED_CORE_SECONDS["c_w"]
        self.job = {**self.seed, "move": SEED_CORE_SECONDS["job_move"]}

    def _overlap(self, key, t0: float, t1: float) -> float:
        spans = [(max(t0, a), min(t1, b)) for a, b in self.done if b > t0 and a < t1]
        spans += [(max(t0, a), t1) for k, a in self.running.items()
                  if k != key and k[0] != "m" and a < t1]
        span = t1 - t0
        return _union_length([s for s in spans if s[1] > s[0]]) / span if span > 0 else 0.0

    def add(self, r: dict) -> None:
        t = r.get("type")
        if t == "flush_begin":
            self.running[("f", r["job"])] = float(r["t_us"])
        elif t == "job_begin":
            if not int(r.get("trivial", 0)):
                self.running[("c", r["job"])] = float(r["t_us"])
            else:
                self.running.pop(("m", r["job"]), None)
                self.running[("m", r["job"])] = float(r["t_us"])
        elif t in ("flush_end", "job_end"):
            trivial = t == "job_end" and int(r.get("trivial", 0))
            key = ("f" if t == "flush_end" else ("m" if trivial else "c"), r["job"])
            t0 = self.running.get(key)
            t1 = float(r["t_us"])
            if trivial:
                self.running.pop(key, None)
                if t0 is not None and _ok(r) and t1 > t0:
                    self.move_w = JOB_DECAY * self.move_w + 1.0
                    self.move_s = JOB_DECAY * self.move_s + (t1 - t0) / 1e6
                    self.n["move"] += 1
                    self.finish_moves()
                return
            if t0 is None:
                return
            ov = self._overlap(key, t0, t1)
            self.running.pop(key, None)
            self.done.append((t0, t1))
            while len(self.done) > 64:
                self.done.popleft()
            span = (t1 - t0) / 1e6
            if not _ok(r) or span <= 0:
                return
            kind = "flush" if t == "flush_end" else ("l0" if int(r.get("start_level", -1)) == 0
                                                     else "deep")
            self._fit(kind, float(r.get("x", 0.0)), span, ov)

    def _fit(self, kind: str, x: float, span: float, ov: float) -> None:
        if x > 0 and self.c_w0 is None:
            # Bootstrap (spec §2.1.2): the first job with bytes sets c_w's prior.
            self.c_w0 = max(C_W_MIN, (span - 0.005) / x if span > 0.007 else 0.7 * span / x)
            self.x_ref = x
        w = 1.0 if ov <= JOB_SOLO_FRAC else JOB_OVERLAP_WEIGHT
        if w == 1.0:
            self.n_solo += 1
        phi = [0.0, 0.0, 0.0, x]
        phi[JOB_KINDS.index(kind)] = 1.0
        for i in range(4):
            self.b[i] = JOB_DECAY * self.b[i] + w * phi[i] * span
            for j in range(4):
                self.A[i][j] = JOB_DECAY * self.A[i][j] + w * phi[i] * phi[j]
        self.n[kind] += 1
        self.last = {"kind": kind, "x": x, "span_s": span, "ov_frac": ov, "w": w}
        self._solve()

    def _solve(self) -> None:
        A = [row[:] for row in self.A]
        b = self.b[:]
        for i, k in enumerate(JOB_KINDS):
            A[i][i] += JOB_PRIOR[k]
            b[i] += JOB_PRIOR[k] * self.seed[k]
        if self.c_w0 is not None:
            lw = self.x_ref * self.x_ref
            A[3][3] += lw
            b[3] += lw * self.c_w0
        else:
            A[3][3] += 1.0
            b[3] += SEED_CORE_SECONDS["c_w"]
        # Scale c_w's column down by x_ref so the 4x4 system is well conditioned.
        s = (1.0 / self.x_ref) if (self.x_ref and self.x_ref > 0.0) else 1.0
        for i in range(4):
            A[i][3] *= s
            A[3][i] *= s
        b[3] *= s
        theta = _solve4(A, b)
        if theta is None:
            return
        theta[3] *= s
        self.c_w = max(C_W_MIN, theta[3])
        for i, k in enumerate(JOB_KINDS):
            self.job[k] = min(JOB_CLAMP[1], max(JOB_CLAMP[0], theta[i]))
        self.job["move"] = ((self.move_s + MOVE_PRIOR * SEED_CORE_SECONDS["job_move"]) /
                            (self.move_w + MOVE_PRIOR))

    def finish_moves(self) -> None:
        self.job["move"] = ((self.move_s + MOVE_PRIOR * SEED_CORE_SECONDS["job_move"]) /
                            (self.move_w + MOVE_PRIOR))


def _solve4(A: list, b: list):
    """Gaussian elimination with partial pivoting; None when singular."""
    n = len(b)
    m = [A[i][:] + [b[i]] for i in range(n)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-300:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(c + 1, n):
            f = m[r][c] / m[c][c]
            for k in range(c, n + 1):
                m[r][k] -= f * m[c][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (m[r][n] - sum(m[r][k] * x[k] for k in range(r + 1, n))) / m[r][r]
    return x


# ------------------------------------------------------------ foreground
class OnlineForegroundFitter:
    """Quiet prices per step type: 16-turn EMAs of winsorized nanos and
    counts per metric, shrunk toward the seeds with 30 pseudo-samples."""

    def __init__(self, clk_ns: float = 0.0):
        self.lam = _decay(FG_HALF_LIFE)
        self.clk_ns = float(clk_ns)
        self.n = [0.0] * len(COST_METRICS)      # EMA nanos, quiet
        self.c = [0.0] * len(COST_METRICS)      # EMA count, quiet
        self.seen = [0.0] * len(COST_METRICS)   # all quiet samples so far
        self.loaded_n = [0.0] * len(COST_METRICS)
        self.loaded_c = [0.0] * len(COST_METRICS)
        self.set_n = self.set_c = 0.0           # SetOptions, all buckets
        self.open_n = self.open_c = 0.0         # reopens (fg counters)
        self.setup_n = self.setup_c = 0.0       # scan setup nanos per seek
        self.clipped = 0
        self.turns = 0
        self.has_l0_timers = False
        # Raw quiet drain means (ns) of put and get_fixed, newest last.
        self.recent = {M[m]: deque(maxlen=MEDIAN_WINDOW) for m in MEDIAN_METRICS}

    def mean(self, m: str) -> float:
        i = M[m]
        return self.n[i] / self.c[i] if self.c[i] > 0 else math.nan

    def update(self, records: list, fg_delta: dict | None = None) -> None:
        """One turn: its cost records (in order) and its fg counter deltas
        ({"seeks", "setup_nanos", "reopens", "reopen_nanos"})."""
        self.turns += 1
        tn = [0.0] * len(COST_METRICS)
        tc = [0.0] * len(COST_METRICS)
        ln = [0.0] * len(COST_METRICS)
        lc = [0.0] * len(COST_METRICS)
        sn = sc = 0.0
        for r in records:
            rows = cost_rows(r)
            if len(rows) == len(COST_METRICS):
                self.has_l0_timers = True
            for i, row in enumerate(rows):
                n, c = float(row[0]), float(row[1])
                if i == M["set_options"]:
                    sn += sum(float(row[2 * b]) for b in range(NB))
                    sc += sum(float(row[2 * b + 1]) for b in range(NB))
                    continue
                for b in LOADED:
                    ln[i] += float(row[2 * b])
                    lc[i] += float(row[2 * b + 1])
                if c <= 0:
                    continue
                recent = self.recent.get(i)
                if recent is not None and len(recent) >= MEDIAN_MIN:
                    med = _median(recent)
                    recent.append(n / c)
                    lo, hi = MEDIAN_WINSOR[0] * med * c, MEDIAN_WINSOR[1] * med * c
                    if med > 0 and (n < lo or n > hi):
                        self.clipped += 1
                        n = min(hi, max(lo, n))
                else:
                    if recent is not None:
                        recent.append(n / c)
                    cur = self.n[i] / self.c[i] if self.c[i] > 0 else math.nan
                    if self.seen[i] >= WINSOR_MIN and cur > 0 and i != M["get_inner_calls"]:
                        lo, hi = WINSOR[0] * cur * c, WINSOR[1] * cur * c
                        if n < lo or n > hi:
                            self.clipped += 1
                            n = min(hi, max(lo, n))
                tn[i] += n
                tc[i] += c
                self.seen[i] += c
        # Decay quiet EMAs only when new quiet samples arrive in the metric's
        # coupled group, so busy-only stretches hold the machine's learned
        # estimate instead of decaying back toward the hardware-neutral seeds.
        get_timed_grp = (M["get_timed"], M["get_inner_calls"], M["memtable"],
                         M["probe_neg"], M["probe_pos"], M["probe_neg_l0"], M["get_fixed"])
        scan_seek_grp = (M["scan_seek"], M["run_seek"])
        decay_q = [tc[i] > 0 for i in range(len(COST_METRICS))]
        if any(tc[i] > 0 for i in get_timed_grp):
            for i in get_timed_grp:
                decay_q[i] = True
        if any(tc[i] > 0 for i in scan_seek_grp):
            for i in scan_seek_grp:
                decay_q[i] = True
        for i in range(len(COST_METRICS)):
            if decay_q[i]:
                self.n[i] = self.lam * self.n[i] + tn[i]
                self.c[i] = self.lam * self.c[i] + tc[i]
            if lc[i] > 0:
                self.loaded_n[i] = self.lam * self.loaded_n[i] + ln[i]
                self.loaded_c[i] = self.lam * self.loaded_c[i] + lc[i]
        if sc > 0:
            self.set_n = self.lam * self.set_n + sn
            self.set_c = self.lam * self.set_c + sc
        if fg_delta:
            oc = float(fg_delta.get("reopens", 0.0))
            if oc > 0:
                self.open_n = self.lam * self.open_n + float(fg_delta.get("reopen_nanos", 0.0))
                self.open_c = self.lam * self.open_c + oc
            skc = float(fg_delta.get("seeks", 0.0))
            if skc > 0:
                self.setup_n = self.lam * self.setup_n + float(fg_delta.get("setup_nanos", 0.0))
                self.setup_c = self.lam * self.setup_c + skc

    def _shrunk(self, m: str, seed_s: float, kappa: float = 0.0) -> float:
        """Core-seconds: the quiet EMA shrunk toward the seed; when quiet
        samples are scarce (< FG_N0), de-slowed loaded samples smoothly fill
        in before falling back to the seed."""
        i = M[m]
        n, c = self.n[i], self.c[i]
        if c < FG_N0 and self.loaded_c[i] > 0:
            w_load = (1.0 - c / FG_N0) * self.loaded_c[i]
            loaded_mean = (self.loaded_n[i] / self.loaded_c[i]) / (1.0 + max(0.0, kappa))
            n = n + w_load * loaded_mean
            c = c + w_load
        return (n * 1e-9 + FG_N0 * seed_s) / (c + FG_N0)

    def prices(self, kappa_any: dict) -> dict:
        """Core-seconds per step type (cost model 2's base)."""
        ka = kappa_any
        c_f = self._shrunk("probe_neg", SEED_CORE_SECONDS["probe"])
        pos = self._shrunk("probe_pos", SEED_CORE_SECONDS["probe"] + SEED_CORE_SECONDS["block"],
                           ka.get("probe_pos", 0.0))
        c_blk = max(1e-7, pos - c_f)
        c_mt = self._shrunk("memtable", SEED_CORE_SECONDS["memtable"], ka.get("probe_pos", 0.0))
        # c_get0: get_fixed (paired inside each timed Get) less the inner
        # timers' extra time beyond the clock read it already takes off.
        i_f, i_t = M["get_fixed"], M["get_timed"]
        if self.c[i_f] > 0 and self.c[i_t] > 0:
            inner = self.c[M["get_inner_calls"]] / self.c[i_t]
            obs = max(10.0, self.n[i_f] / self.c[i_f] -
                      inner * max(0.0, self.bounded_extra_timer_ns() - self.clk_ns)) * 1e-9
            w = self.c[i_f]
            get0 = (obs * w + FG_N0 * SEED_CORE_SECONDS["get0"]) / (w + FG_N0)
        else:
            get0 = SEED_CORE_SECONDS["get0"]
        c_sk = self._shrunk("run_seek", SEED_CORE_SECONDS["seek"], ka.get("run_seek", 0.0))
        c_st = self._shrunk("scan_steps", SEED_CORE_SECONDS["step"], ka.get("scan_steps", 0.0))
        i_s, i_r = M["scan_seek"], M["run_seek"]
        if self.c[i_s] > 0:
            runs = self.c[i_r] / self.c[i_s]
            seek_part = max(0.0, self.n[i_s] / self.c[i_s] * 1e-9 - runs * (c_sk + self.clk_ns * 1e-9))
            setup = self.setup_n / self.setup_c * 1e-9 if self.setup_c > 0 else 0.0
            w = self.c[i_s]
            sc0 = ((seek_part + setup) * w + FG_N0 * SEED_CORE_SECONDS["scan0"]) / (w + FG_N0)
        else:
            sc0 = SEED_CORE_SECONDS["scan0"]
        put = self._shrunk("put", SEED_CORE_SECONDS["put"])
        c_open = ((self.open_n * 1e-9 + FG_N0 * SEED_CORE_SECONDS["reopen"]) /
                  (self.open_c + FG_N0))
        return {"probe": c_f, "block": c_blk, "seek": c_sk, "reopen": c_open, "step": c_st,
                "iblock": 0.0, "memtable": c_mt, "get0": get0, "scan0": sc0, "put": put}

    def l0_prices(self, kappa_any: dict) -> dict[str, float] | None:
        """L0's own quiet block-read and run-seek prices (core-seconds), from
        schema 6's kProbePosL0 and kRunSeekL0. Returns None on schema-5 logs
        (so Pricing.l0_price falls back to all-level pooled prices)."""
        if not self.has_l0_timers:
            return None
        c_f_l0 = self._shrunk("probe_neg_l0", SEED_CORE_SECONDS["probe"])
        pos_l0 = self._shrunk("probe_pos_l0",
                              SEED_CORE_SECONDS["probe"] + SEED_CORE_SECONDS["block"],
                              kappa_any.get("probe_pos", 0.0))
        c_blk_l0 = max(1e-7, pos_l0 - c_f_l0)
        c_sk_l0 = self._shrunk("run_seek_l0", SEED_CORE_SECONDS["seek"],
                               kappa_any.get("run_seek", 0.0))
        return {"block": c_blk_l0, "seek": c_sk_l0}

    def c_set(self) -> float:
        return self.set_n / self.set_c * 1e-9 if self.set_c > 0 else SEED_CORE_SECONDS["c_set"]

    def extra_timer_ns(self) -> float:
        i_t, i_c, i_i = M["get_timed"], M["get_clean"], M["get_inner_calls"]
        if self.c[i_t] <= 0 or self.c[i_c] <= 0:
            return math.nan
        inner = self.c[i_i] / self.c[i_t]
        return (self.n[i_t] / self.c[i_t] - self.n[i_c] / self.c[i_c]) / max(inner, 1.0)

    def bounded_extra_timer_ns(self) -> float:
        """extra_timer_ns within [clk, max(clk + 50, 2.5 clk)]: it is a
        difference of two different Gets, so SSD reads make it noisy."""
        clk = self.clk_ns
        et = self.extra_timer_ns()
        if not math.isfinite(et):
            et = min(EXTRA_TIMER_FALLBACK_NS, 2.5 * clk)
        return min(max(clk + EXTRA_TIMER_SPAN_NS, 2.5 * clk), max(clk, et))


# --------------------------------------------------------------- kappa
class OnlineKappaFitter:
    """Slowdown per running job of one block read, one sorted-run seek and
    one scan step, from a 4-turn window of quiet vs loaded samples (so a
    slow drift in the quiet price cancels), smoothed over 16 turns and
    shrunk: pooled toward the seed, per job kind toward the pooled."""

    def __init__(self):
        self.lam = _decay(FG_HALF_LIFE)
        self.window = deque(maxlen=KAPPA_WINDOW)
        self.W = {u: {k: 0.0 for k in ("any", *KIND_BUCKET)} for u in KAPPA_UNITS}
        self.S = {u: {k: 0.0 for k in ("any", *KIND_BUCKET)} for u in KAPPA_UNITS}
        self.last = {}

    def update(self, records: list) -> None:
        turn = {u: [[0.0, 0.0] for _ in range(NB)] + [0.0] for u in KAPPA_UNITS}
        for r in records:
            rows = cost_rows(r)
            for u in KAPPA_UNITS:
                row = rows[M[u]]
                for b in range(NB):
                    turn[u][b][0] += float(row[2 * b])
                    turn[u][b][1] += float(row[2 * b + 1])
                turn[u][NB] += float(row[-1])
        self.window.append(turn)
        nw = float(len(self.window))
        for u in KAPPA_UNITS:
            win = [[sum(t[u][b][0] for t in self.window), sum(t[u][b][1] for t in self.window)]
                   for b in range(NB)]
            jobs_multi = sum(t[u][NB] for t in self.window)
            nq = win[0][1]
            if nq < KAPPA_MIN:
                continue
            mq = win[0][0] / nq
            if mq <= 0:
                continue
            any_w = any_s = 0.0
            for b in LOADED:
                nk = win[b][1]
                if nk < KAPPA_MIN:
                    continue
                mk = win[b][0] / nk
                jobs = jobs_multi / nk if b == 4 else 1.0
                # Allow negative per-window noise down to -1 so zero-slowdown
                # buckets average symmetrically instead of rectifying upward;
                # any()/kind() clamp the shrunk estimate to [0, KAPPA_MAX].
                s = min(KAPPA_MAX, max(-1.0, (mk / mq - 1.0) / max(jobs, 1.0)))
                w = (nq * nk / (nq + nk)) / nw
                any_w += w
                any_s += w * s
                if b != 4:
                    kind = BUCKETS[b]
                    self.W[u][kind] = self.lam * self.W[u][kind] + w
                    self.S[u][kind] = self.lam * self.S[u][kind] + w * s
                self.last[(u, BUCKETS[b])] = s
            if any_w > 0.0:
                self.W[u]["any"] = self.lam * self.W[u]["any"] + any_w
                self.S[u]["any"] = self.lam * self.S[u]["any"] + any_s

    def any(self, u: str) -> float:
        raw = ((self.S[u]["any"] + KAPPA_PRIOR_ANY * SEED_KAPPA[u]) /
               (self.W[u]["any"] + KAPPA_PRIOR_ANY))
        return min(KAPPA_MAX, max(0.0, raw))

    def kind(self, u: str, k: str) -> float:
        a = self.any(u)
        raw = (self.S[u][k] + KAPPA_PRIOR_KIND * a) / (self.W[u][k] + KAPPA_PRIOR_KIND)
        return min(KAPPA_MAX, max(0.0, raw))

    def kappa_j(self) -> dict:
        """Cost model 2's kappa^J: step type -> job kind -> slowdown."""
        out = {}
        for x in cm.STEP_TYPES:
            u = KAPPA_OF_TYPE[x]
            out[x] = {k: (self.kind(u, k) if u is not None and k in KIND_BUCKET else 0.0)
                      for k in cm.KINDS}
        return out


# ---------------------------------------------------------------- rate
class OnlineRateTracker:
    """The run's own operations per active second (stalls left out)."""

    def __init__(self):
        self.lam = _decay(RATE_HALF_LIFE)
        self.us_n = self.us_w = 0.0

    def update(self, turn_ops: float, turn_s: float, stall_frac: float = 0.0) -> None:
        if not (turn_ops > 0 and turn_s and turn_s > 0):
            return
        active = max(turn_s * (1.0 - min(0.95, max(0.0, float(stall_frac)))), 1e-4)
        self.us_n = self.lam * self.us_n + active * 1e6 / turn_ops
        self.us_w = self.lam * self.us_w + 1.0

    def q_active(self, default: float) -> float:
        if self.us_w <= 0:
            return default
        return 1e6 / max(self.us_n / self.us_w, 0.1)


# ----------------------------------------------------------- estimator
class OnlinePriceEstimator:
    """All four fitters over the host log, a turn at a time: update_turn
    reads the records up to the turn's end and returns its Pricing."""

    def __init__(self, p_dev: float, c_s: float, beta_w: float, beta_r: float,
                 beta_s: float, n_win: int, clk_ns: float = 0.0, q_seed: float = 100000.0):
        for name, v in (("p_dev", p_dev), ("c_s", c_s), ("beta_w", beta_w),
                        ("beta_r", beta_r), ("beta_s", beta_s)):
            if not (isinstance(v, (int, float)) and v > 0 and math.isfinite(v)):
                raise ValueError(f"{name} must be positive; got {v!r}")
        self.p_dev, self.c_s = float(p_dev), float(c_s)
        self.betas = (float(beta_w), float(beta_r), float(beta_s))
        self.n_win = int(n_win)
        self.q_seed = float(q_seed)
        self.jobs = OnlineJobFitter()
        self.fg = OnlineForegroundFitter(clk_ns)
        self.kappa = OnlineKappaFitter()
        self.rate = OnlineRateTracker()
        self.cursor = 0
        self.fg_prev = None      # (op, fg counts) at the last turn's end
        self.turns = 0
        self.pricing = self._pricing()

    def _pricing(self) -> Pricing:
        ka = {u: self.kappa.any(u) for u in KAPPA_UNITS}
        base_s = self.fg.prices(ka)
        p = self.p_dev
        v2 = cm.Prices(
            base={x: base_s[x] * p for x in cm.STEP_TYPES},
            job={k: self.jobs.job[k] * p for k in cm.KINDS},
            c_w=self.jobs.c_w * p, c_cr=0.0, p_dev=p, lam=0.0,
            kappa_b={x: 0.0 for x in cm.STEP_TYPES}, kappa_j=self.kappa.kappa_j(),
            n_win=self.n_win)
        bw, br, bs = self.betas
        l0_s = self.fg.l0_prices(ka)
        l0_base = {x: v * p for x, v in l0_s.items()} if l0_s is not None else None
        return Pricing(v2=v2, c_w=v2.c_w, c_s=self.c_s, q_bar=self.rate.q_active(self.q_seed),
                       beta_w=bw, beta_r=br, beta_s=bs, l0_base=l0_base)

    def update_turn(self, recs: list, names: list, lo: int, hi: int,
                    stall_frac: float = 0.0) -> Pricing:
        """The turn between host-log records lo and hi (HostLogPricer.bounds):
        every record up to hi feeds the fitters once, in order."""
        cost = []
        for r in recs[self.cursor:hi + 1]:
            t = r.get("type")
            if t == "cost":
                cost.append(r)
            elif t in ("flush_begin", "flush_end", "job_begin", "job_end"):
                self.jobs.add(r)
        self.cursor = max(self.cursor, hi + 1)
        a, b = recs[lo], recs[hi]
        fg_delta = None
        if names:
            raw_b = _fg(b, names)
            raw_a = self.fg_prev if self.fg_prev is not None else _fg(a, names)
            if raw_a is not None and raw_b is not None:
                d = {k: raw_b[k] - raw_a[k] for k in raw_b}
                fg_delta = {"seeks": d.get("rocksdb.number.db.seek", 0.0),
                            "setup_nanos": d.get("rocksdb.rl.scan.setup.nanos", 0.0),
                            "reopens": d.get("rocksdb.read.table.reopen", 0.0),
                            "reopen_nanos": d.get("rocksdb.read.table.reopen.nanos", 0.0)}
                if min(fg_delta.values()) < 0:
                    fg_delta = None
            self.fg_prev = raw_b
        self.fg.update(cost, fg_delta)
        self.kappa.update(cost)
        ops = float(b["op"]) - float(a["op"])
        secs = (float(b["t_us"]) - float(a["t_us"])) / 1e6 if "t_us" in a and "t_us" in b else 0.0
        self.rate.update(ops, secs, stall_frac)
        self.turns += 1
        self.pricing = self._pricing()
        return self.pricing

    def current_pricing(self) -> Pricing:
        return self.pricing

    def current_c_set(self) -> float:
        """Money per SetOptions."""
        return self.fg.c_set() * self.p_dev

    def telemetry(self) -> dict:
        p = self.pricing
        us = {x: p.v2.base[x] / self.p_dev * 1e6 for x in cm.STEP_TYPES}
        kj = p.v2.kappa_j
        fg = self.fg
        return {
            "turns": self.turns,
            "prices_us": us,
            "c_w_ns_per_byte": self.jobs.c_w * 1e9,
            "job_ms": {k: self.jobs.job[k] * 1e3 for k in cm.KINDS},
            "kappa": {u: {"any": self.kappa.any(u),
                          **{k: self.kappa.kind(u, k) for k in KIND_BUCKET}} for u in KAPPA_UNITS},
            "kappa_get_l0": kj["block"]["l0"], "kappa_get_deep": kj["block"]["deep"],
            "q_active": p.q_bar, "c_set_us": fg.c_set() * 1e6,
            "extra_timer_ns": fg.extra_timer_ns(),
            "extra_timer_bounded_ns": fg.bounded_extra_timer_ns(),
            "c_f_l0_us": fg.mean("probe_neg_l0") / 1e3,
            "c_blk_l0_us": p.l0_price("block") / self.p_dev * 1e6,
            "c_sk_l0_us": p.l0_price("seek") / self.p_dev * 1e6,
            "get_fixed_us": fg.mean("get_fixed") / 1e3,
            "quiet_samples": {m: fg.c[M[m]] for m in ("get_clean", "probe_neg", "probe_pos",
                                                       "probe_pos_l0", "run_seek", "run_seek_l0",
                                                       "scan_steps", "put")},
            "clipped": fg.clipped,
            "jobs": dict(self.jobs.n), "solo_jobs": self.jobs.n_solo,
        }


def _median(values) -> float:
    v = sorted(values)
    n = len(v)
    return v[n // 2] if n % 2 else 0.5 * (v[n // 2 - 1] + v[n // 2])


def _fg(record: dict, names: list):
    """A record's raw fg counters by name (stamps: from their ticker map)."""
    v = record.get("fg")
    if isinstance(v, list) and len(v) == len(names):
        return {n: float(x) for n, x in zip(names, v)}
    tick = record.get("tickers")
    if isinstance(tick, dict):
        return {n: float(tick.get(n, 0)) for n in names}
    return None
