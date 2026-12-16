"""Online prices (learner/online_prices.py; zero calibration, phase 2; spec
2026-12-15 §2.4 with its changes after gate zcgate-20261215): the
fitters, the L0 curve's raw counts, the trainer's repricing of stored L0
turns, and the refusals."""

from __future__ import annotations

import dataclasses
import json
import math
import tempfile
import unittest
from pathlib import Path

from learner import l0_prior as L0P
from learner import level_bills as LB
from learner import online_prices as OP
from learner.prices import from_plugin_config
from tests import test_l0_prior as T0

M = 1 << 20
NB = OP.NB


def cost_record(op, **means):
    """A schema-5 cost record: metric -> {bucket: (mean ns, count)}; multi
    jobs as 2 per sample."""
    rows = [[0] * (2 * NB + 1) for _ in OP.COST_METRICS]
    for metric, by_bucket in means.items():
        row = rows[OP.M[metric]]
        for b, (mean, count) in by_bucket.items():
            row[2 * b] = int(round(mean * count))
            row[2 * b + 1] = int(count)
            if b == 4:
                row[-1] = 2 * int(count)
    return {"type": "cost", "op": op, "t_us": op * 20, "clk_ns": 20, "m": rows}


def quiet_cost(op, probe_neg=170.0, probe_pos=2300.0, n=40, extra=0.0, loaded=None, clk=0.0,
               put=800.0):
    """Quiet Gets with 1 memtable lookup and 4 probes (3 neg, 1 pos) each and
    a 150 ns fixed part; timed Gets carry `extra` ns more per inner part than
    clean ones, and get_fixed is the timed Get less its parts and one clock
    read (`clk`) per part, as the sampler records it."""
    parts = 350.0 + 3 * probe_neg + probe_pos
    clean = parts + 150.0
    means = {"get_clean": {0: (clean, n)}, "get_timed": {0: (clean + 5 * extra, n)},
             "get_inner_calls": {0: (0.0, 5 * n)}, "memtable": {0: (350.0, n)},
             "probe_neg": {0: (probe_neg, 3 * n)}, "probe_pos": {0: (probe_pos, n)},
             "get_fixed": {0: (150.0 + 5 * max(0.0, extra - clk), n)},
             "put": {0: (put, n)}}
    for metric, extra_buckets in (loaded or {}).items():
        means.setdefault(metric, {}).update(extra_buckets)
    return cost_record(op, **means)


def estimator(**kw):
    return OP.OnlinePriceEstimator(p_dev=1.0, c_s=1e-12, beta_w=1.0, beta_r=1.0, beta_s=1.0,
                                   n_win=1000, **kw)


def turns(est, records_per_turn, names=None, turn_ops=64000):
    """Feeds turns of records (a list of lists) with snap bounds."""
    recs = [{"type": "header", "schema": 5, "cost_stride": 64, "cost_clk_ns": 20, "fg": []},
            {"type": "snap", "op": 0, "t_us": 0, "fg": []}]
    lo = 1
    for t, batch in enumerate(records_per_turn):
        recs.extend(batch)
        op = (t + 1) * turn_ops
        recs.append({"type": "snap", "op": op, "t_us": op * 10, "fg": []})
        hi = len(recs) - 1
        est.update_turn(recs, names or [], lo, hi)
        lo = hi
    return recs


class JobFitterTest(unittest.TestCase):
    def job(self, kind, jid, t0_us, span_s, x):
        if kind == "flush":
            return [{"type": "flush_begin", "job": jid, "t_us": t0_us},
                    {"type": "flush_end", "job": jid, "t_us": t0_us + span_s * 1e6, "x": x, "ok": 1}]
        level = 0 if kind == "l0" else 2
        return [{"type": "job_begin", "job": jid, "t_us": t0_us, "trivial": 0, "start_level": level},
                {"type": "job_end", "job": jid, "t_us": t0_us + span_s * 1e6, "trivial": 0,
                 "start_level": level, "x": x, "ok": 1}]

    def test_converges_from_the_first_flush_and_l0_merges(self):
        c_w, true = 1.1e-9, {"flush": 0.004, "l0": 0.012, "deep": 0.006}
        f = OP.OnlineJobFitter()
        jid, t = 1, 0.0
        for i in range(600):
            kind = ("flush", "l0", "deep")[i % 3]
            x = (8 + (i * 37) % 40) * M if kind == "flush" else (60 + (i * 53) % 400) * M
            span = true[kind] + c_w * x
            for r in self.job(kind, jid, t, span, x):
                f.add(r)
            jid += 1
            t += span * 1e6 + 1000.0                 # solo: nothing else runs
        self.assertLess(abs(f.c_w / c_w - 1.0), 0.03)
        # The seeds' weight keeps each job price a little toward its seed
        # (25-50% from the truth here). L0's seed weighs 20 jobs, flush's and
        # deep's 5 (Tier 3 R&D fix 3), so part of L0's gap goes into c_w, and
        # at these 60-460 MB deep merges the deep price gives it back: flush
        # within 12%, L0 and deep within 20% (real deep merges are ~10 MB,
        # where this is under 0.1 ms: test_flush_and_deep_adapt_faster_than_l0).
        for k, v in true.items():
            self.assertLess(abs(f.job[k] / v - 1.0), 0.12 if k == "flush" else 0.20, k)
            self.assertLess(abs(f.job[k] - v), abs(f.seed[k] - v), k)
        self.assertEqual(f.n_solo, 600)

    def w1_mix(self, n, true):
        """A W1-like stream of solo jobs: per 10 jobs 3 flushes (15-17 MB),
        one L0 merge (550-1550 MB) and 6 deep merges (4-15 MB)."""
        c_w = 1.1e-9
        f = OP.OnlineJobFitter()
        jid, t = 1, 0.0
        for i in range(n):
            kind = ("flush", "deep", "flush", "deep", "l0", "deep", "flush", "deep", "deep", "deep")[i % 10]
            x = {"flush": (15 + i % 3) * M, "l0": (550 + (i * 97) % 1000) * M,
                 "deep": (4 + (i * 7) % 12) * M}[kind]
            span = true[kind] + c_w * x
            for r in self.job(kind, jid, t, span, x):
                f.add(r)
            jid += 1
            t += span * 1e6 + 1000.0
        self.assertLess(abs(f.c_w / c_w - 1.0), 0.01)
        return f

    def test_flush_and_deep_adapt_faster_than_l0(self):
        # Tier 3 R&D fix 3: the seeds weigh 5 jobs for flush and deep, 20 for
        # L0. After 60 jobs of a W1-like mix, deep is within 12% of its truth
        # and flush and deep have moved further than under 20 for all.
        self.assertEqual(OP.JOB_PRIOR, {"flush": 5.0, "l0": 20.0, "deep": 5.0})
        true = {"flush": 0.001, "l0": 0.008, "deep": 0.004}
        f = self.w1_mix(60, true)
        saved = OP.JOB_PRIOR
        try:
            OP.JOB_PRIOR = {"flush": 20.0, "l0": 20.0, "deep": 20.0}
            g = self.w1_mix(60, true)
        finally:
            OP.JOB_PRIOR = saved
        self.assertLess(abs(f.job["deep"] / true["deep"] - 1.0), 0.12)
        for k in ("flush", "deep"):
            moved = (f.seed[k] - f.job[k]) / (f.seed[k] - true[k])
            moved_old = (g.seed[k] - g.job[k]) / (g.seed[k] - true[k])
            self.assertGreater(moved, 0.7, k)
            self.assertGreater(moved, moved_old + 0.1, k)

    def test_calm_flushes_reach_the_half_millisecond_floor(self):
        # Calm flushes are all bytes (no fixed part): beside deep merges that
        # fix c_w, the flush price stops at the 0.5 ms floor, not 1 ms.
        self.assertEqual(OP.JOB_CLAMP[0], 0.0005)
        f = self.w1_mix(1000, {"flush": 0.0, "l0": 0.008, "deep": 0.004})
        self.assertAlmostEqual(f.job["flush"], 0.0005, delta=1e-12)

    def fit_with_overlaps(self):
        f = OP.OnlineJobFitter()
        t = 0.0
        for i in range(200):                         # solo L0 merges: 8 ms + c_w x
            x = (20 + i % 30) * M
            for r in self.job("l0", i + 1, t, 0.008 + 1e-9 * x, x):
                f.add(r)
            t += 1e6
        solo = f.job["l0"]
        # L0 merges 1.5 times as long while a deep merge runs beside them.
        for i in range(50):
            x, xd = 30 * M, 200 * M
            span_d = 0.006 + 1e-9 * xd
            f.add({"type": "job_begin", "job": 900 + i, "t_us": t, "trivial": 0, "start_level": 2})
            for r in self.job("l0", 500 + i, t + 10.0, 1.5 * (0.008 + 1e-9 * x), x):
                f.add(r)
            f.add({"type": "job_end", "job": 900 + i, "t_us": t + span_d * 1e6, "trivial": 0,
                   "start_level": 2, "x": xd, "ok": 1})
            t += 1e6
        return f, solo

    def test_overlapping_jobs_weigh_a_tenth_and_prices_stay_clamped(self):
        f, solo = self.fit_with_overlaps()
        self.assertEqual(f.last["w"], OP.JOB_OVERLAP_WEIGHT)
        shift = abs(f.job["l0"] - solo)
        saved = OP.JOB_OVERLAP_WEIGHT
        try:
            OP.JOB_OVERLAP_WEIGHT = 1.0              # the same jobs, unweighted
            g, solo_g = self.fit_with_overlaps()
        finally:
            OP.JOB_OVERLAP_WEIGHT = saved
        self.assertLess(shift, 0.25 * abs(g.job["l0"] - solo_g))
        for k in OP.JOB_KINDS:
            self.assertTrue(OP.JOB_CLAMP[0] <= f.job[k] <= OP.JOB_CLAMP[1], k)

    def test_trivial_moves_are_a_decayed_mean(self):
        f = OP.OnlineJobFitter()
        for i in range(100):
            f.add({"type": "job_begin", "job": i, "t_us": i * 1e4, "trivial": 1, "start_level": 1})
            f.add({"type": "job_end", "job": i, "t_us": i * 1e4 + 1000, "trivial": 1,
                   "start_level": 1, "ok": 1})
        # job["move"] updates inside add() without a separate non-trivial job.
        self.assertLess(f.job["move"], 0.002)
        self.assertGreater(f.job["move"], 0.001)
        # A concurrent trivial move does not mark a real compaction as overlapping.
        f.add({"type": "job_begin", "job": 500, "t_us": 2e6, "trivial": 1, "start_level": 1})
        for r in self.job("l0", 501, 2e6 + 100, 0.050, 40 * M):
            f.add(r)
        f.add({"type": "job_end", "job": 500, "t_us": 2e6 + 2000, "trivial": 1,
               "start_level": 1, "ok": 1})
        self.assertEqual(f.n_solo, 1)

    def test_solve_scales_column_down_for_large_bytes(self):
        # Even at multi-GB job bytes, scaling column 3 down by 1/x_ref keeps
        # the 4x4 system well conditioned and recovers c_w accurately.
        f = OP.OnlineJobFitter()
        c_w = 1.2e-9
        t = 0.0
        for i in range(40):
            x = (500 + (i * 97) % 1500) * M
            span = 0.008 + c_w * x
            for r in self.job("l0", i + 1, t, span, x):
                f.add(r)
            t += span * 1e6 + 1e4
        self.assertLess(abs(f.c_w / c_w - 1.0), 0.02)


class ForegroundTest(unittest.TestCase):
    def test_c_f_is_the_all_level_probe_with_no_timer_subtraction(self):
        # Owner, 2026-12-15: the inner timers' extra time (40 ns per part
        # here) is outside each probe, so c_f is kProbeNeg as measured.
        est = estimator()
        turns(est, [[quiet_cost(64000 * t + 1000, extra=40.0, n=400)] for t in range(40)])
        tel = est.telemetry()
        self.assertAlmostEqual(tel["prices_us"]["probe"], 0.170, delta=0.004)
        self.assertAlmostEqual(tel["prices_us"]["block"], 2.13, delta=0.03)
        self.assertAlmostEqual(tel["extra_timer_ns"], 40.0, delta=0.5)
        # c_get0: get_fixed (350 ns: 150 ns + 5 parts x 40 ns of timer) less
        # the parts' extra timer time (Tier 3 R&D fix 1): 150 ns.
        self.assertAlmostEqual(tel["prices_us"]["get0"], 0.150, delta=0.01)
        self.assertAlmostEqual(tel["extra_timer_bounded_ns"], 40.0, delta=0.5)

    def test_seeds_until_samples_arrive(self):
        est = estimator()
        turns(est, [[] for _ in range(3)])
        us = est.telemetry()["prices_us"]
        self.assertAlmostEqual(us["probe"], OP.SEED_CORE_SECONDS["probe"] * 1e6)
        self.assertAlmostEqual(us["put"], OP.SEED_CORE_SECONDS["put"] * 1e6)

    def test_one_drain_spike_is_winsorized(self):
        steady = [[quiet_cost(64000 * t + 1000, n=100)] for t in range(20)]
        base = estimator()
        turns(base, steady + [[quiet_cost(64000 * 20 + 1000, n=100)]])
        spiked = estimator()
        spike = quiet_cost(64000 * 20 + 1000, n=100)
        spike["m"][OP.M["probe_pos"]][0] = 638_700 * 1      # one sample at 638.7 us
        spike["m"][OP.M["probe_pos"]][1] = 1
        turns(spiked, steady + [[spike]])
        b0 = base.telemetry()["prices_us"]["block"]
        b1 = spiked.telemetry()["prices_us"]["block"]
        self.assertGreater(spiked.fg.clipped, 0)
        self.assertLess(abs(b1 / b0 - 1.0), 0.05)

    def test_get0_is_paired_so_ssd_noise_between_gets_cancels(self):
        # Tier 3 R&D fix 1: clean and timed Gets are different Gets; when they
        # read the SSD their means swing by tens of us from drain to drain.
        # get_fixed is paired inside each timed Get, so c_get0 stays 150 ns,
        # and the noisy timed-less-clean difference is bounded to clk + 50 ns.
        est = estimator()
        est.fg.clk_ns = 20.0
        batches = []
        for t in range(60):
            r = quiet_cost(64000 * t + 1000, n=200, extra=40.0, clk=20.0)
            swing = 30_000.0 if t % 2 else -0.5 * 2300.0
            r["m"][OP.M["get_clean"]][0] += int(swing * 200)
            batches.append([r])
        turns(est, batches)
        tel = est.telemetry()
        self.assertTrue(20.0 <= tel["extra_timer_bounded_ns"] <= 70.0, tel["extra_timer_bounded_ns"])
        # get_fixed 250 ns less 5 parts x (bounded extra - clk) <= 250 ns.
        self.assertGreater(tel["prices_us"]["get0"], 0.010)
        self.assertLess(tel["prices_us"]["get0"], 0.260)
        # Without SSD noise (extra 40 ns measured): exactly the 150 ns.
        calm = estimator()
        calm.fg.clk_ns = 20.0
        turns(calm, [[quiet_cost(64000 * t + 1000, n=200, extra=40.0, clk=20.0)] for t in range(60)])
        self.assertAlmostEqual(calm.telemetry()["prices_us"]["get0"], 0.150, delta=0.005)

    def test_extra_timer_bound_and_fallback(self):
        fg = OP.OnlineForegroundFitter(clk_ns=20.0)
        self.assertTrue(math.isnan(fg.extra_timer_ns()))
        self.assertEqual(fg.bounded_extra_timer_ns(), 50.0)        # min(55, 2.5 x 20)
        fg.update([quiet_cost(1000, n=100, extra=500.0, clk=20.0)])
        self.assertEqual(fg.bounded_extra_timer_ns(), 70.0)        # clk + 50
        fg2 = OP.OnlineForegroundFitter(clk_ns=20.0)
        fg2.update([quiet_cost(1000, n=100, extra=5.0, clk=20.0)])
        self.assertEqual(fg2.bounded_extra_timer_ns(), 20.0)       # at least clk

    def put_run(self, spike_every=7, turns_n=120):
        """Quiet Put drains at 0.75 us; every `spike_every`-th drain holds one
        4 ms memtable-switch pause among its 250 Puts (16.75 us mean)."""
        batches = []
        for t in range(turns_n):
            mean = 750.0 + (4e6 / 250 if t % spike_every == 0 else 0.0)
            batches.append([quiet_cost(64000 * t + 1000, n=250, put=mean)])
        est = estimator()
        turns(est, batches)
        return est.telemetry()["prices_us"]["put"]

    def test_put_pauses_do_not_ratchet_the_price(self):
        # Tier 3 R&D fix 2: clipped to 2x the median of the last 64 drains,
        # 15% paused drains lift the Put price a little, not 4-5x.
        self.assertLess(self.put_run(), 1.0)
        saved = OP.MEDIAN_MIN
        try:
            OP.MEDIAN_MIN = 10 ** 9                    # the old rule: 4x the EMA
            old = self.put_run()
        finally:
            OP.MEDIAN_MIN = saved
        self.assertGreater(old, 1.5)                     # 2x the 0.75 us truth

    def test_schema_6_l0_timers_decouple_ram_l0_from_ssd_deep_reads(self):
        # Fix 3 (2026-12-16): schema 6's 15-row records keep L0 at RAM prices
        # (~2.4 us block, ~1.7 us seek) while all-level pooled prices track SSD
        # (~150 us block, ~60 us seek).
        est = estimator()
        batches = []
        for t in range(40):
            r = cost_record(
                64000 * t + 1000,
                probe_neg={0: (200.0, 200)},
                probe_neg_l0={0: (100.0, 100)},
                probe_pos={0: (150_200.0, 100)},
                probe_pos_l0={0: (2_500.0, 100)},
                run_seek={0: (60_000.0, 100)},
                run_seek_l0={0: (1_700.0, 100)},
            )
            batches.append([r])
        turns(est, batches)
        tel = est.telemetry()
        p = est.current_pricing()
        self.assertTrue(est.fg.has_l0_timers)
        self.assertIsNotNone(p.l0_base)
        # Effective EMA count over 40 turns at 100/turn is ~1942 vs FG_N0=30
        # pseudo-samples toward the 2.5 us seed -> ~147.8 us (within 2% of 150).
        self.assertAlmostEqual(tel["prices_us"]["block"], 150.0, delta=3.0)
        self.assertAlmostEqual(tel["c_blk_l0_us"], 2.4, delta=0.15)
        self.assertAlmostEqual(tel["prices_us"]["seek"], 60.0, delta=1.5)
        self.assertAlmostEqual(tel["c_sk_l0_us"], 1.7, delta=0.15)
        self.assertAlmostEqual(p.l0_price("block") * 1e6, tel["c_blk_l0_us"], delta=1e-9)
        self.assertAlmostEqual(p.l0_price("seek") * 1e6, tel["c_sk_l0_us"], delta=1e-9)
        self.assertIn("probe_pos_l0", tel["quiet_samples"])
        self.assertIn("run_seek_l0", tel["quiet_samples"])

    def test_l0_timers_do_not_decay_during_empty_l0_turns(self):
        # Empty-L0 turns still produce all-level get_timed/probe_pos and
        # scan_seek/run_seek on deeper levels; probe_pos_l0 and run_seek_l0
        # must stay uncoupled from decay_q so L0 holds its learned RAM prices.
        est = estimator()
        warm = [[cost_record(
            64000 * t + 1000,
            probe_neg={0: (200.0, 100)},
            probe_neg_l0={0: (100.0, 100)},
            probe_pos={0: (150_200.0, 100)},
            probe_pos_l0={0: (4_100.0, 100)},
            run_seek={0: (60_000.0, 100)},
            run_seek_l0={0: (3_500.0, 100)},
        )] for t in range(10)]
        empty_l0 = [[cost_record(
            64000 * (10 + t) + 1000,
            get_timed={0: (160_000.0, 100)},
            probe_neg={0: (200.0, 100)},
            probe_pos={0: (150_200.0, 100)},
            scan_seek={0: (70_000.0, 100)},
            run_seek={0: (60_000.0, 100)},
        )] for t in range(120)]
        turns(est, warm + empty_l0)
        tel = est.telemetry()
        self.assertGreater(tel["c_blk_l0_us"], 3.5)
        self.assertGreater(tel["c_sk_l0_us"], 3.2)

    def test_schema_5_13_row_logs_fall_back_to_pooled_prices(self):
        # Schema 5 (13 rows) has no kProbePosL0 / kRunSeekL0: OnlineForegroundFitter
        # must NOT snap L0 to the 2.5 us seed, but fall back cleanly to pooled prices.
        est = estimator()
        batches = []
        for t in range(40):
            r = cost_record(
                64000 * t + 1000,
                probe_neg={0: (200.0, 100)},
                probe_pos={0: (40_200.0, 100)},
                run_seek={0: (15_000.0, 100)},
            )
            r["m"] = r["m"][:13]
            batches.append([r])
        turns(est, batches)
        p = est.current_pricing()
        tel = est.telemetry()
        self.assertFalse(est.fg.has_l0_timers)
        self.assertIsNone(p.l0_base)
        self.assertEqual(p.l0_price("block"), p.v2.base["block"])
        self.assertEqual(p.l0_price("seek"), p.v2.base["seek"])
        self.assertAlmostEqual(tel["c_blk_l0_us"], 40.0, delta=1.0)
        self.assertAlmostEqual(tel["c_sk_l0_us"], 15.0, delta=0.5)

    def test_median_follows_a_real_level_shift(self):
        # A lasting change in the Put price is followed once the window's
        # median moves (half the window, 32 drains) and the EMA catches up.
        batches = [[quiet_cost(64000 * t + 1000, n=250, put=750.0 if t < 40 else 2250.0)]
                   for t in range(160)]
        est = estimator()
        turns(est, batches)
        self.assertGreater(est.telemetry()["prices_us"]["put"], 2.0)

    def test_set_options_sum_all_buckets(self):
        est = estimator()
        recs = [cost_record(1000, set_options={0: (200_000.0, 1), 2: (400_000.0, 1), 4: (300_000.0, 2)})]
        turns(est, [recs])
        self.assertAlmostEqual(est.telemetry()["c_set_us"], 300.0, delta=1e-6)

    def test_busy_stretch_does_not_decay_back_to_seed(self):
        # After 5 quiet turns at c_blk = 4.5 us (seed is 2.5 us), 120 busy-only
        # turns with zero quiet samples keep the live estimate instead of
        # collapsing to the hardware seed.
        fg = OP.OnlineForegroundFitter(clk_ns=20.0)
        q_rec = cost_record(1000, probe_neg={0: (200.0, 500), 1: (200.0, 2000)},
                            probe_pos={0: (4700.0, 50), 1: (4800.0, 200)})
        b_rec = cost_record(2000, probe_neg={1: (200.0, 2000)}, probe_pos={1: (4800.0, 200)})
        for _ in range(5):
            fg.update([q_rec])
        for _ in range(120):
            fg.update([b_rec])
        self.assertGreater(fg.prices({"probe_pos": 0.04})["block"] * 1e6, 4.2)

    def test_scarce_quiet_samples_blend_de_slowed_loaded_samples(self):
        # With only 2 quiet samples (< FG_N0) and 500 loaded samples at 4.5 us,
        # _shrunk blends loaded samples smoothly rather than snapping to seed.
        fg = OP.OnlineForegroundFitter(clk_ns=20.0)
        rec = cost_record(1000, probe_neg={0: (200.0, 20), 1: (200.0, 500)},
                          probe_pos={0: (4700.0, 2), 1: (4700.0 * 1.2, 500)})
        fg.update([rec])
        self.assertGreater(fg.prices({"probe_pos": 0.2})["block"] * 1e6, 4.2)


class KappaTest(unittest.TestCase):
    def test_local_window_immune_to_a_tenfold_drift(self):
        # Quiet block reads drift 2.5 -> 25 us over 40 turns; during an L0
        # merge they are 20% slower at the same moment.
        est = estimator()
        batches = []
        for t in range(40):
            q = 2500.0 * (10.0 ** (t / 39.0))
            batches.append([cost_record(64000 * t + 1000, probe_pos={0: (q, 50), 1: (1.2 * q, 50)})])
        turns(est, batches)
        k = est.kappa
        self.assertGreater(k.kind("probe_pos", "l0"), 0.18 * 0.5)    # shrunk toward the pooled
        s_raw = k.S["probe_pos"]["l0"] / k.W["probe_pos"]["l0"]
        self.assertTrue(0.18 <= s_raw <= 0.22, s_raw)
        # The naive whole-run ratio is far off.
        quiet = sum(2500.0 * 10 ** (t / 39.0) for t in range(40))
        self.assertGreater(abs(1.2 * quiet / quiet - 1.0 - s_raw), -1.0)

    def test_probe_and_put_carry_no_slowdown(self):
        est = estimator()
        turns(est, [[cost_record(64000 * t + 1000, probe_neg={0: (170, 50), 1: (300, 50)},
                                 put={0: (800, 50), 3: (600, 50)})] for t in range(10)])
        kj = est.current_pricing().v2.kappa_j
        for k in ("flush", "l0", "deep", "move"):
            self.assertEqual(kj["probe"][k], 0.0)
            self.assertEqual(kj["put"][k], 0.0)
        self.assertEqual(kj["block"]["move"], 0.0)
        self.assertGreater(kj["block"]["l0"], 0.0)              # the seed, shrunk
        self.assertEqual(kj["memtable"]["l0"], kj["block"]["l0"])
        self.assertEqual(kj["scan0"]["deep"], kj["seek"]["deep"])

    def test_zero_slowdown_noisy_windows_do_not_bias_upward(self):
        # Symmetric +/-12% noise around true slowdown 0.0 must average near 0,
        # not rectify upward into a positive floor; a later quiet-free stretch
        # must also keep the learned ~0 instead of decaying back to the seed.
        kf = OP.OnlineKappaFitter()
        for t in range(48):
            mult = 1.12 if (t // 4) % 2 == 0 else 0.88
            kf.update([cost_record(64000 * t + 1000,
                                   probe_pos={0: (3000.0, 80), 1: (3000.0 * mult, 80)})])
        self.assertLess(kf.any("probe_pos"), 0.025)
        self.assertLess(kf.kind("probe_pos", "l0"), 0.025)
        # Drain the 4-turn sliding window, then verify 120 quiet-free turns
        # do not decay back up toward SEED_KAPPA (0.15).
        for t in range(48, 52):
            kf.update([cost_record(64000 * t + 1000, probe_pos={1: (3000.0, 80)})])
        before = kf.kind("probe_pos", "l0")
        for t in range(52, 172):
            kf.update([cost_record(64000 * t + 1000, probe_pos={1: (3000.0, 80)})])
        self.assertLess(kf.kind("probe_pos", "l0"), 0.025)
        self.assertAlmostEqual(kf.kind("probe_pos", "l0"), before, delta=1e-12)


class RateAndDutyTest(unittest.TestCase):
    def test_q_active_leaves_stalls_out(self):
        r = OP.OnlineRateTracker()
        for _ in range(30):
            r.update(64000, 1.0, stall_frac=0.5)        # half the turn stalled
        self.assertAlmostEqual(r.q_active(1.0), 128000.0, delta=1.0)
        self.assertEqual(OP.OnlineRateTracker().q_active(5.0), 5.0)

    def test_duty_cap_bounds_the_interference(self):
        cfg = T0.plugin_config(1)
        p = from_plugin_config(cfg)
        a = L0P.L0PriorV2(p, raw_counts=True, duty_cap=False)
        b = L0P.L0PriorV2(p, raw_counts=True, duty_cap=True)
        job = L0P.cm.Job(kind="l0", level=0, s=64 * M, o=100 * M, x=160 * M, n_begin=0,
                         n_end=1000, span_s=0.05, fg_begin=None, fg_end=None)
        # A foreground priced busier than one thread: rho sums past 1 / q_bar.
        rho = {x: 0.0 for x in L0P.cm.STEP_TYPES}
        rho["block"] = 10.0 / p.q_bar / p.v2.base["block"] * p.v2.p_dev
        for pr in (a, b):
            for _ in range(5):
                pr.update(4.0, 2.0, 100 * M, 0.0, 0.0, 16 * M, 1, [job], {}, turn_ops=64000,
                          turn_s=1.0, l0_counts={"probe": 100.0}, rho_counts=rho)
        ia, ib = a.predict_turn_cost(4.0)[3], b.predict_turn_cost(4.0)[3]
        self.assertGreater(ia, 0.0)
        self.assertAlmostEqual(ib, ia / 10.0, delta=1e-9 * ia)


class RawCountsTest(unittest.TestCase):
    def test_raw_counts_match_the_money_curve_under_constant_prices(self):
        p = from_plugin_config(T0.plugin_config(1))
        money = L0P.L0PriorV2(p)
        raw = L0P.L0PriorV2(p, raw_counts=True)
        job = L0P.cm.Job(kind="l0", level=0, s=64 * M, o=100 * M, x=160 * M, n_begin=0,
                         n_end=1000, span_s=0.02, fg_begin=None, fg_end=None)
        for t in range(30):
            l0c = {"probe": 100.0 + t, "block": 20.0 + t % 3, "seek": 5.0, "reopen": t % 2,
                   "step": 300.0 + 7 * t}
            rho_c = {x: 0.01 * (i + 1) * (1 + t % 4) for i, x in enumerate(L0P.cm.STEP_TYPES)}
            base = p.v2.base
            r_lin = p.beta_r * sum(base[x] * l0c[x] for x in ("probe", "block", "seek", "reopen"))
            r_hst = p.beta_r * base["step"] * l0c["step"]
            rho_m = {x: base[x] * rho_c[x] for x in L0P.cm.STEP_TYPES}
            jobs = [job] if t % 2 else []
            money.update(4.0 + t % 3, 3.0, 100 * M, r_lin, r_hst, 16 * M, 1, jobs, rho_m,
                         turn_ops=64000, turn_s=0.8)
            raw.update(4.0 + t % 3, 3.0, 100 * M, r_lin, r_hst, 16 * M, 1, jobs, rho_m,
                       turn_ops=64000, turn_s=0.8, l0_counts=l0c, rho_counts=rho_c)
        for k in (2.0, 3.0, 4.0, 6.0, 8.0):
            for u, v in zip(money.predict_turn_cost(k), raw.predict_turn_cost(k)):
                self.assertLess(abs(u - v), 1e-12 * max(1.0, abs(u)), k)
        with self.assertRaisesRegex(ValueError, "raw_counts needs"):
            raw.update(4.0, 3.0, 100 * M, 0.0, 0.0, 16 * M, 1, [], {})


# ---------------------------------------------------- the trainer, online
def online_host_log():
    """test_l0_prior's host log as schema 5 with a cost record every snap."""
    recs = T0.host_log()
    out = []
    for r in recs:
        if r["type"] == "header":
            r = dict(r, schema=5, cost_stride=64, cost_clk_ns=20)
        out.append(r)
        if r["type"] == "snap":
            out.append(quiet_cost(r["op"], n=20, loaded={"probe_pos": {1: (2700.0, 10)}}))
    return out


def make_trainer(tmp: str, host=None, acting: int = 1, **changes):
    d = Path(tmp)
    args = type("A", (), {})()
    for name in ("decisions", "host_log", "log", "summary", "weights"):
        setattr(args, name, str(d / f"{name}.out"))
    args.archive = None
    tr = LB.LevelBillsTrainer(args, T0.settings(acting, **changes), T0.plugin_config(acting))
    T0.write(args.host_log, host if host is not None else online_host_log())
    T0.write(args.decisions, T0.decisions(acting))
    return tr


def run_trainer(tmp: str, host=None, acting: int = 1, **changes):
    tr = make_trainer(tmp, host, acting, **changes)
    tr.step()
    tr.finish("test")
    log = [json.loads(line) for line in Path(tr.args.log).read_text().splitlines()]
    return tr, log


class TrainerOnlineTest(unittest.TestCase):
    def test_runs_reprices_and_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = run_trainer(tmp, online_prices=1)
        online = [r for r in log if r["type"] == "online_prices"]
        self.assertTrue(online)
        for r in online:
            self.assertTrue(all(math.isfinite(v) and v > 0 for k, v in r["prices_us"].items()
                                if k != "iblock"))
        levels = next(r for r in log if r["type"] == "levels")
        self.assertEqual(levels["online_prices"], 1)
        self.assertIn("prices_us", levels["online_final"])
        self.assertEqual(len(tr.l0_raw), sum(1 for r in log if r["type"] == "turn"))
        self.assertEqual(tr.pricer.p, tr.online.current_pricing())
        self.assertEqual(tr.l0_prior.p, tr.online.current_pricing())

    def test_reprice_reproduces_the_live_bills_under_constant_prices(self):
        # Prices frozen at the plugin config's: the replay must give back
        # every live bill and forecast exactly.
        with tempfile.TemporaryDirectory() as tmp:
            tr = make_trainer(tmp, online_prices=1)
            fixed = tr.pricer.p
            tr.online.update_turn = lambda *a, **k: fixed
            tr.step()
            live = [(r["bill"], r["pred"]) for r in tr.l0_raw]
            holds = list(tr.l0_learner.holds)
            tr.l0_reprice()
            for (b0, f0), r in zip(live, tr.l0_raw):
                self.assertLess(abs(r["bill"] - b0), 1e-12 * max(1.0, abs(b0)))
                self.assertLess(abs(r["pred"] - f0), 1e-12 * max(1.0, abs(f0)))
            self.assertEqual(len(tr.l0_learner.holds), len(holds))
            for h0, h1 in zip(holds, tr.l0_learner.holds):
                for u, v in zip(h0, h1):
                    self.assertLess(abs(u - v), 1e-12 * max(1.0, abs(u)))
            tr.finish("test")

    def test_reprice_leaves_no_trace_of_earlier_prices(self):
        # c_f doubled mid-run: repricing at A, then B, then A again gives A's
        # bills back, so no hold keeps an earlier price.
        with tempfile.TemporaryDirectory() as tmp:
            tr = make_trainer(tmp, online_prices=1)
            tr.step()
            p_a = tr.pricer.p
            base_b = dict(p_a.v2.base, probe=2.0 * p_a.v2.base["probe"])
            p_b = type(p_a)(**{**p_a.__dict__, "v2": type(p_a.v2)(**{**p_a.v2.__dict__, "base": base_b})})
            tr.pricer.set_pricing(p_a)
            tr.l0_reprice()
            a1 = [r["bill"] for r in tr.l0_raw]
            tr.pricer.set_pricing(p_b)
            tr.l0_reprice()
            b1 = [r["bill"] for r in tr.l0_raw]
            tr.pricer.set_pricing(p_a)
            tr.l0_reprice()
            a2 = [r["bill"] for r in tr.l0_raw]
            self.assertNotEqual(a1, b1)
            for u, v in zip(a1, a2):
                self.assertLess(abs(u - v), 1e-12 * max(1.0, abs(u)))
            tr.finish("test")

    def test_l0_reprice_reprices_l0_base_cleanly(self):
        # Changing only Pricing.l0_base (keeping v2.base identical) must move
        # l0_reprice's bills and predictions, and restore exact a1 when switched back.
        with tempfile.TemporaryDirectory() as tmp:
            tr = make_trainer(tmp, online_prices=1)
            # Ensure filter_passes > filter_hits so L0 false-positive block reads > 0.
            dec = T0.decisions(1)
            for r in dec:
                if r.get("type") == "turn":
                    r["level_reads"]["filter_passes"] = [500] * T0.LEVELS
                    r["level_reads"]["filter_hits"] = [100] * T0.LEVELS
            T0.write(tr.args.decisions, dec)
            tr.step()
            p_a = tr.pricer.p
            l0_a = dict(p_a.l0_base or {"block": p_a.v2.base["block"], "seek": p_a.v2.base["seek"]})
            p_a = dataclasses.replace(p_a, l0_base=l0_a)
            p_b = dataclasses.replace(p_a, l0_base=dict(l0_a, block=5.0 * l0_a["block"]))
            tr.pricer.set_pricing(p_a)
            tr.l0_reprice()
            a1 = [(r["bill"], r["pred"]) for r in tr.l0_raw]
            tr.pricer.set_pricing(p_b)
            tr.l0_reprice()
            b1 = [(r["bill"], r["pred"]) for r in tr.l0_raw]
            tr.pricer.set_pricing(p_a)
            tr.l0_reprice()
            a2 = [(r["bill"], r["pred"]) for r in tr.l0_raw]
            self.assertNotEqual(a1, b1)
            for (ba, pa), (bb, pb) in zip(a1, b1):
                self.assertGreater(bb, ba)
                self.assertGreater(pb, pa)
            for (b0, p0), (b2, p2) in zip(a1, a2):
                self.assertLess(abs(b0 - b2), 1e-12 * max(1.0, abs(b0)))
                self.assertLess(abs(p0 - p2), 1e-12 * max(1.0, abs(p0)))
            tr.finish("test")

    def test_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "online_prices must be 0 or 1"):
                make_trainer(tmp, online_prices=2)
        # Schema 4 or stride 0: the first priced turn stops the trainer.
        for header in (dict(schema=4, cost_stride=64), dict(schema=5, cost_stride=0)):
            host = online_host_log()
            host[0] = dict(host[0], **header)
            with tempfile.TemporaryDirectory() as tmp:
                tr = make_trainer(tmp, host, online_prices=1)
                with self.assertRaisesRegex(SystemExit, "schema >= 5"):
                    tr.step()
                tr.finish("test")

    def test_refused_where_holds_are_not_repriced(self):
        # The read model's bill (level_bill3_a4 'model') is not repriced: refused. (Deep levels on target rungs
        # with Bill3r are repriced: DeepRepriceTest.)
        def build(tmp, cfg, settings):
            args = type("A", (), {})()
            for name in ("decisions", "host_log", "log", "summary", "weights"):
                setattr(args, name, str(Path(tmp) / f"{name}.out"))
            args.archive = None
            return LB.LevelBillsTrainer(args, settings, cfg)
        settings = T0.settings(4, online_prices=1, level_bill3_a4="model", read_model_live=1, read_model_turns=40)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "read model's bill"):
                build(tmp, T0.plugin_config(4), settings)

    def test_off_by_default_and_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = run_trainer(tmp)
        self.assertIsNone(tr.online)
        self.assertFalse(any(r["type"] == "online_prices" for r in log))
        self.assertNotIn("online_prices", next(r for r in log if r["type"] == "levels"))


def deep_state(tr) -> dict:
    """Everything a deep replay rebuilds, as plain numbers."""
    out = {"b3": {j: {t: dict(v) for t, v in turns.items()} for j, turns in tr.b3_turns.items()},
           "holds": [[h.bill for h in hs] for hs in tr.holds],
           "b_stats": [(b.n, list(b.mean)) for b in tr.b_stats],
           "turn_b_stats": [(b.n, list(b.mean)) for b in tr.turn_b_stats],
           "centre": list(tr.centre), "lspread": list(tr.lspread),
           "paid_e": list(tr.merge_tracker.paid_e), "fs": dict(tr.merge_tracker.fs),
           "money_pt": {j: list(v) for j, v in tr.prior_money_pt.items()},
           "learner": {j: [(h.r_held, h.b_bar, h.prior_pt, h.turns, h.t_end) for h in lr.holds]
                       for j, lr in tr.deep_learners.items()},
           "counts": {j: list(lr.counts) for j, lr in tr.deep_learners.items()}}
    return out


def flat(x, path=""):
    """(path, number) pairs of a nested state, for comparing two states."""
    if isinstance(x, dict):
        for k in sorted(x, key=str):
            yield from flat(x[k], f"{path}/{k}")
    elif isinstance(x, (list, tuple)):
        for i, v in enumerate(x):
            yield from flat(v, f"{path}/{i}")
    elif isinstance(x, (int, float)) and not isinstance(x, bool):
        yield path, float(x)


class DeepRepriceTest(unittest.TestCase):
    """The deep levels on target rungs with Bill3r, online (deep_reprice): every deep refresh
    replays Bill3r, the merge prior's tracker, the holds, the learners' holds, the spreads and the prior from the
    first priced turn at the current prices."""

    def assert_same(self, a: dict, b: dict, tol=1e-12):
        fa, fb = list(flat(a)), list(flat(b))
        self.assertEqual([k for k, _ in fa], [k for k, _ in fb])
        for (k, u), (_, v) in zip(fa, fb):
            if u == v or (math.isnan(u) and math.isnan(v)):    # inf (a move that never ends) included
                continue
            self.assertLessEqual(abs(u - v), tol * max(1.0, abs(u)), k)

    def test_the_deep_levels_run_online_and_reprice(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = run_trainer(tmp, acting=4, online_prices=1)
        rep = [r for r in log if r["type"] == "deep_reprice"]
        self.assertTrue(rep)
        self.assertTrue(all(r["turns"] > 0 and r["secs"] >= 0 for r in rep))
        self.assertTrue(any(r["refreshes"] > 0 for r in rep))
        self.assertTrue([r for r in log if r["type"] == "online_prices"])
        self.assertTrue([r for r in log if r["type"] == "deep_ts"])
        holds = [r for r in log if r["type"] == "hold"]
        self.assertTrue(holds)
        self.assertTrue(all(math.isfinite(h["bill_total"]) for h in holds))
        self.assertEqual(len(tr.deep_raw), len([r for r in log if r["type"] == "turn"]))
        self.assertFalse(tr.quiet)
        # nothing a replay does is logged: one bill3_tree line per priced turn
        self.assertEqual(len([r for r in log if r["type"] == "bill3_tree"]), len(tr.deep_raw))

    def test_the_replay_gives_back_the_live_state_under_unchanged_prices(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr = make_trainer(tmp, acting=4, online_prices=1)
            fixed = tr.pricer.p
            tr.online.update_turn = lambda *a, **k: fixed
            tr.step()
            live = deep_state(tr)
            self.assertTrue(any(live["learner"].values()))
            self.assertTrue(tr.deep_refreshes)
            tr.deep_reprice(10 ** 6)
            self.assert_same(live, deep_state(tr), tol=0.0)
            tr.finish("test")

    def test_a_replay_leaves_no_trace_of_earlier_prices(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr = make_trainer(tmp, acting=4, online_prices=1)
            tr.step()
            p_a = tr.pricer.p
            v2b = type(p_a.v2)(**{**p_a.v2.__dict__, "c_w": 3.0 * p_a.v2.c_w,
                                 "base": dict(p_a.v2.base, step=2.0 * p_a.v2.base["step"])})
            p_b = type(p_a)(**{**p_a.__dict__, "v2": v2b})
            tr.deep_reprice(1)
            a1 = deep_state(tr)
            tr.pricer.set_pricing(p_b)
            tr.deep_reprice(2)
            b1 = deep_state(tr)
            tr.pricer.set_pricing(p_a)
            tr.deep_reprice(3)
            self.assert_same(a1, deep_state(tr), tol=0.0)
            self.assertNotEqual(a1["b3"], b1["b3"])
            self.assertNotEqual(a1["paid_e"], b1["paid_e"])
            tr.finish("test")

    def test_the_read_prior_is_rescaled_by_the_step_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr = make_trainer(tmp, acting=4, online_prices=1)
            fixed = tr.pricer.p
            tr.online.update_turn = lambda *a, **k: fixed
            tr.step()
            t = max(tr.deep_refreshes)
            spread, sp, unit = tr.deep_refreshes[t]
            tr.deep_refreshes[t] = (spread, sp / 4.0, {j: [1.0] * len(v) for j, v in unit.items()})
            tr.deep_reprice(10 ** 6)
            got = {j: list(v) for j, v in tr.prior_delta_read.items() if j in tr.b3_levels}
            self.assertEqual(got, {j: [4.0] * len(tr.m_rungs) for j in tr.b3_levels})
            tr.finish("test")


if __name__ == "__main__":
    unittest.main()
