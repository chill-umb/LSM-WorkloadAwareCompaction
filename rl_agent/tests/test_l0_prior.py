"""L0 on target rungs (learner/l0_prior.py; turn_l0_target_rungs 1): the
tiered L0 cost curve against its formulas and cost model 2, L0's own bill
(charged as bytes reach L0, telescoping over a cycle), the structured
Bayesian correction (its basis, no false collapse, phase-shift immunity),
the zero-signal guard and the cap, and the trainer end to end in both modes
with no PyTorch loaded."""

from __future__ import annotations

import dataclasses
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

from learner import l0_prior as L0P  # noqa: E402
from learner import learned2 as L2  # noqa: E402
from learner import turn_weights as TW  # noqa: E402
from learner.prices import from_plugin_config  # noqa: E402
from tests import learner_fixtures as fx  # noqa: E402

cm = L2.cm
M = 1 << 20
K_RUNGS = [2.0, 3.0, 4.0, 6.0, 8.0]
RL_AGENT = Path(__file__).resolve().parents[1]


def pricing():
    return from_plugin_config(fx.plugin_config())


def rho(seed: float = 1.0) -> dict:
    return {x: 1e-9 * seed * (i + 1) for i, x in enumerate(cm.STEP_TYPES)}


def l0_job(s, o, x):
    return cm.Job(kind="l0", level=0, s=float(s), o=float(o), x=float(x))


def warmed_prior(k_now=4.0, n0=None, r_lin=2e-6, r_hst=1e-6, flush=16 * M, files=1, m1_c1=256 * M,
                 jobs=None, rho_t=None):
    pr = L0P.L0PriorV2(pricing(), half_life=16.0)
    pr.update(k_now, 0.5 * k_now if n0 is None else n0, m1_c1, r_lin, r_hst, flush, files,
              jobs if jobs is not None else [], rho_t if rho_t is not None else rho())
    return pr


class PriorTest(unittest.TestCase):
    def test_reads_scale_linearly_and_hidden_steps_quadratically_with_the_queue(self):
        # P1 (2026-12-14): the cycle holds (K - 1) / 2 files on average when no
        # merge runs (no flush yet: b = 0), so the queue is 5 - 1.5 = 3.5.
        pr = warmed_prior(k_now=4.0, n0=5.0, r_lin=3.0, r_hst=2.0, flush=0.0, files=0)
        nq = 5.0 - 0.5 * (4.0 - 1.0)
        self.assertAlmostEqual(pr.nq, nq)
        self.assertAlmostEqual(pr.n_obs_ema, 5.0)
        n_ref = 5.0
        for k in (2.0, 5.0, 8.0):                   # 5: a K between rungs (the live cap)
            ratio = (nq + 0.5 * (k - 1.0)) / n_ref
            total, r0, direct, interf = pr.predict_turn_cost(k)
            self.assertAlmostEqual(r0, 3.0 * ratio + 2.0 * ratio * ratio)
            self.assertEqual((direct, interf), (0.0, 0.0))       # no flush yet: reads alone
            self.assertAlmostEqual(total, r0)
        self.assertAlmostEqual(pr.predict_turn_cost(4.0)[1], 5.0)  # the trigger in force: as measured

    def p1_prior(self, k_ema, n_obs, t_dev_share):
        """A prior in a given state whose merges take t_dev_share[K] of a turn."""
        pr = L0P.L0PriorV2(pricing(), half_life=16.0)
        pr.turns, pr.k_ema, pr.n_obs_ema, pr.r0_lin, pr.r0_hst = 5, k_ema, n_obs, 1.0, 0.0
        t_turn = pr.turn_ops_ema / pr.p.q_bar
        pr._merge_stats = lambda K: (0.0, 0.0, t_dev_share.get(K, 0.0) * t_turn)
        return pr

    def test_p1_steady_state_k2_against_k3(self):
        # At K 2 an L0 merge runs 14% of the turn, at K 3 9.5% (the l0v2 runs).
        share = {2.0: 0.14, 3.0: 0.095}
        pr = self.p1_prior(2.0, 0.5 + 0.5 * 0.14 * 3.0, share)   # steady state: n_obs = n_cycle(2)
        self.assertAlmostEqual(0.71, pr._n_cycle(2.0), places=6)
        self.assertAlmostEqual(1.19, pr._n_cycle(3.0), places=6)
        rho3 = pr.predict_turn_cost(3.0)[1]                 # r0_lin 1: the read ratio
        self.assertAlmostEqual(1.19 / 0.71, rho3, places=6)
        self.assertAlmostEqual(1.68, rho3, delta=0.01)       # K / 2 gave 1.50
        self.assertAlmostEqual(1.0, pr.predict_turn_cost(2.0)[1], places=6)

    def test_p1_update_adds_the_merge_term_from_the_turns_l0_jobs(self):
        pr = L0P.L0PriorV2(pricing(), half_life=16.0)
        job = cm.Job(kind="l0", level=0, s=1.0, o=1.0, x=1.0, span_s=0.14)
        pr.update(2.0, 0.5, 256 * M, 1.0, 0.0, 0.0, 0, [job], rho(), turn_ops=64000.0, turn_s=1.0)
        # n0 leaves out the K files being merged: b K added back (owner 2026-12-14).
        self.assertAlmostEqual(0.5 + 0.14 * 2.0, pr.n_obs_ema)         # the first turn sets it
        pr = L0P.L0PriorV2(pricing(), half_life=16.0)
        pr.update(8.0, 3.0, 256 * M, 1.0, 0.0, 0.0, 0, [job], rho(), turn_ops=64000.0, turn_s=0.5)
        self.assertAlmostEqual(3.0 + 0.28 * 8.0, pr.n_obs_ema)
        self.assertEqual(64000.0, pr.turn_ops_ema)

    def test_p1_startup_on_an_empty_l0_at_k8(self):
        # A tree starting at K 8 with L0 empty: n0 0, 0, 1, 1 and no merge yet.
        pr = L0P.L0PriorV2(pricing(), half_life=16.0)
        for n0 in (0.0, 0.0, 1.0, 1.0):
            pr.update(8.0, n0, 256 * M, 1.0, 0.0, 0.0, 0, [], rho())
        self.assertLess(pr.n_obs_ema, 1.0)
        self.assertEqual(0.0, pr.nq)
        step_new = pr.predict_turn_cost(3.0)[1] - pr.predict_turn_cost(2.0)[1]
        # The old reference was K / 2 = 4 files: a file cost 1 / 4 of the reads.
        step_old = (0.5 * 3.0 - 0.5 * 2.0) / (0.5 * 8.0)
        self.assertGreaterEqual(step_new, 4.0 * step_old)

    def test_p1_no_phantom_queue_when_l0_cycles_at_k8(self):
        pr = L0P.L0PriorV2(pricing(), half_life=16.0)
        old_nq = 0.0
        alpha = 1.0 - 0.5 ** (1.0 / 16.0)
        for t in range(400):
            n0 = float(t % 8)                    # 0 .. 7, no backlog
            pr.update(8.0, n0, 256 * M, 1.0, 0.0, 0.0, 0, [], rho())
            old_nq = max(0.0, n0 - 4.0) if t == 0 else (1 - alpha) * old_nq + alpha * max(0.0, n0 - 4.0)
        self.assertLess(pr.nq, 0.3)
        self.assertGreater(old_nq, 0.5)          # K / 2 counted ~0.75 files of queue

    def test_merge_overlap_falls_as_one_over_k_and_the_charges_are_cost_model_2s(self):
        p = pricing()
        v2 = p.v2
        f = 16 * M
        m1_c1 = 256 * M
        # One L0 merge of 4 flushes at K 4 that rewrites a quarter of L1:
        # o_ratio = (O / merged) * K / (m1 C1) = 1, sat = 1, rx = X / (S + O).
        job = l0_job(4 * f, 64 * M, 4 * f + 64 * M)
        pr = warmed_prior(k_now=4.0, flush=4 * f, files=4, m1_c1=m1_c1, jobs=[job], rho_t=rho(3.0))
        self.assertAlmostEqual(pr.o_ratio, (64 * M / 4) * 4 / m1_c1)
        self.assertAlmostEqual(pr.sat0, 1.0)
        self.assertAlmostEqual(pr.rx, 1.0)
        # At K 4 the turn is exactly that one job: cost model 2's charge.
        total, r0, direct, interf = pr.predict_turn_cost(4.0)
        i_rd, i_wr = cm.charge(v2, p.q_bar, job, pr.rho)
        self.assertAlmostEqual(direct, p.beta_w * cm.job_price(v2, job), delta=1e-12 * abs(direct))
        self.assertAlmostEqual(interf, p.beta_r * i_rd + p.beta_w * i_wr, delta=1e-9 * abs(interf))
        self.assertAlmostEqual(total, r0 + direct + interf)
        # O per turn = (flushes / K) o_ratio m1 C1: doubling K halves it.
        def overlap(pr, k):
            return (pr.i0 / pr.f_bytes / k) * pr.o_ratio * pr.m1_c1
        self.assertAlmostEqual(overlap(pr, 8.0), overlap(pr, 4.0) / 2)
        # L1 at half its size halves the overlap an L0 merge rewrites.
        half = warmed_prior(k_now=4.0, flush=4 * f, files=4, m1_c1=m1_c1, jobs=[job], rho_t=rho(3.0))
        half.update(4.0, 2.0, m1_c1 / 2, 2e-6, 1e-6, 4 * f, 4, [], rho(3.0))
        self.assertAlmostEqual(overlap(half, 4.0) / half.o_ratio, overlap(pr, 4.0) / pr.o_ratio / 2,
                               delta=1e-6 * overlap(pr, 4.0))
        # Fewer merges at higher K: the merge part of the curve falls with K.
        self.assertGreater(pr.predict_turn_cost(2.0)[2], pr.predict_turn_cost(8.0)[2])

    def test_the_first_merge_sets_the_ratios_and_later_ones_move_them_slowly(self):
        f = 16 * M
        pr = warmed_prior(k_now=4.0, flush=f, files=1, jobs=[l0_job(4 * f, 64 * M, 4 * f + 64 * M)])
        first = pr.o_ratio
        pr.update(4.0, 2.0, 256 * M, 0, 0, f, 1, [l0_job(4 * f, 128 * M, 4 * f + 128 * M)], rho())
        self.assertAlmostEqual(pr.o_ratio, 0.85 * first + 0.15 * 2 * first)
        self.assertTrue(pr.has_l0_merge)

    def test_l0_read_counts_charges_false_positives_only_and_uses_l0_price(self):
        # Fix 3 (2026-12-16): L0 block reads count false positives only
        # (filter_passes - filter_hits, clamped at 0), and L0's own quiet reads
        # use Pricing.l0_price while compaction interference keeps pooled v2.base.
        block = {"probes": [10000], "filter_passes": [1000], "filter_hits": [850],
                 "seeks": [200], "get_reopens": [1], "iter_reopens": [2],
                 "hidden_steps": [50]}
        counts = L0P.l0_read_counts(block)
        self.assertEqual(counts["block"], 150.0)
        self.assertEqual(counts["probe"], 10000.0)
        self.assertEqual(counts["seek"], 200.0)
        self.assertEqual(counts["reopen"], 3.0)
        self.assertEqual(counts["step"], 50.0)

        # Synthetic filter_hits > filter_passes clamps to 0.
        clamped = dict(block, filter_hits=[1200])
        self.assertEqual(L0P.l0_read_counts(clamped)["block"], 0.0)

        base_p = pricing()
        p_dev = base_p.v2.p_dev
        ssd_base = dict(base_p.v2.base, block=150e-6 * p_dev, seek=60e-6 * p_dev)
        v2_ssd = dataclasses.replace(base_p.v2, base=ssd_base)
        l0_base = {"block": 2.5e-6 * p_dev, "seek": 1.7e-6 * p_dev}
        p_split = dataclasses.replace(base_p, v2=v2_ssd, l0_base=l0_base)

        r_lin, r_hst = L0P.l0_read_parts(p_split, block)
        want_lin = p_split.beta_r * (
            ssd_base["probe"] * 10000.0 + l0_base["block"] * 150.0 +
            l0_base["seek"] * 200.0 + ssd_base["reopen"] * 3.0
        )
        want_hst = p_split.beta_r * ssd_base["step"] * 50.0
        self.assertAlmostEqual(r_lin, want_lin, delta=1e-12 * max(1.0, abs(want_lin)))
        self.assertAlmostEqual(r_hst, want_hst, delta=1e-12 * max(1.0, abs(want_hst)))

        # In L0PriorV2(raw_counts=True): r0 uses l0_price (RAM), interference uses v2.base (SSD).
        f = 16 * M
        m1_c1 = 256 * M
        job = l0_job(4 * f, 64 * M, 4 * f + 64 * M)
        rho_c = {x: 0.0 for x in cm.STEP_TYPES}
        rho_c["block"] = 0.02
        rho_c["seek"] = 0.01
        pr_split = L0P.L0PriorV2(p_split, half_life=16.0, raw_counts=True, duty_cap=False)
        pr_split.update(4.0, 2.0, m1_c1, r_lin, r_hst, 4 * f, 4, [job], {},
                        l0_counts=counts, rho_counts=rho_c)
        p_pooled = dataclasses.replace(p_split, l0_base=None)
        pr_pooled = L0P.L0PriorV2(p_pooled, half_life=16.0, raw_counts=True, duty_cap=False)
        pr_pooled.update(4.0, 2.0, m1_c1, r_lin, r_hst, 4 * f, 4, [job], {},
                         l0_counts=counts, rho_counts=rho_c)
        _, r0_split, dir_split, inf_split = pr_split.predict_turn_cost(4.0)
        _, r0_pool, dir_pool, inf_pool = pr_pooled.predict_turn_cost(4.0)
        # r0 matches RAM l0_base (much smaller than SSD pooled); direct & interference match SSD pooled!
        self.assertAlmostEqual(r0_split, want_lin + want_hst, delta=1e-12 * max(1.0, abs(r0_split)))
        self.assertLess(r0_split, 0.1 * r0_pool)
        self.assertAlmostEqual(dir_split, dir_pool, delta=1e-12 * max(1.0, abs(dir_pool)))
        self.assertAlmostEqual(inf_split, inf_pool, delta=1e-12 * max(1.0, abs(inf_pool)))
        self.assertGreater(inf_split, 0.0)


class BillTest(unittest.TestCase):
    B = [20 * M, 110 * M, 360 * M, 950 * M, 2000 * M, 0]

    def test_bytes_are_charged_as_they_reach_l0_and_refunded_as_they_leave(self):
        f = 16 * M
        pr = warmed_prior(k_now=4.0, flush=f, files=1)
        bill = L0P.L0OwedCleanBill(self.B)
        # Cold start: before any merge the price is the curve's per flushed byte.
        _, _, direct, interf = pr.predict_turn_cost(4.0)
        q = bill.turn(f, [], 1.0, 0.0, 0.0, 0.0, pr, 4.0)
        self.assertAlmostEqual(q["p_use"], (direct + interf) / pr.i0)
        self.assertAlmostEqual(q["owed_delta"], f * q["p_use"])
        self.assertFalse(bill.p_l0_init)
        # The first merge sets the running price; the next ones move it by 0.15.
        s = 4 * f
        job = (0, 1, s, 64 * M, s + 64 * M, 0.0)
        q = bill.turn(0.0, [job], 1.0, 0.0, 2.0 * s, s, pr, 4.0)
        self.assertEqual(bill.p_l0_per_s, 2.0)
        self.assertAlmostEqual(q["owed_delta"], -s * 2.0)          # its bytes left L0 this turn
        bill.turn(0.0, [job], 0.0, 0.0, 4.0 * s, s, pr, 4.0)
        self.assertAlmostEqual(bill.p_l0_per_s, 0.85 * 2.0 + 0.15 * 4.0)

    def test_over_a_cycle_at_one_price_the_bill_is_reads_plus_merges(self):
        f = 16 * M
        pr = warmed_prior(k_now=4.0, flush=f, files=1)
        bill = L0P.L0OwedCleanBill(self.B)
        p = 3.0
        s = 4 * f
        job = (0, 1, s, 64 * M, s + 64 * M, 0.0)
        bill.turn(0.0, [job], 0.0, 0.0, p * s, s, pr, 4.0)        # sets the price at p
        b0_start = bill.b0()
        total, reads, merges = 0.0, 0.0, 0.0
        # Four flushes, then a merge that finishes a turn later: in flight
        # the bytes stay in L0 and charge nothing more.
        for t in range(6):
            flush = f if t < 4 else 0.0
            jobs = [job] if t == 5 else []
            m0 = p * s if t == 5 else 0.0
            r = 0.5 + 0.1 * t
            q = bill.turn(flush, jobs, r, 0.2, m0, s if jobs else 0.0, pr, 4.0)
            total += q["bill"]
            reads += r + 0.2
            merges += m0
            if t == 4:
                self.assertAlmostEqual(q["owed_delta"], 0.0)       # a merge in flight: no change
        self.assertAlmostEqual(bill.b0(), b0_start)
        self.assertAlmostEqual(total, reads + merges)               # the owed term telescopes away


class BayesTest(unittest.TestCase):
    def learner(self, **kw):
        lr = L0P.StructuredL0Bayes(K_RUNGS, **kw)
        lr.set_k_nat(8.0)
        return lr

    def test_the_basis_is_zero_at_native_and_takes_any_k(self):
        lr = self.learner()
        np.testing.assert_array_equal(lr.phi(8.0), [1.0, 0.0, 0.0])
        five = lr.phi(5.0)                                          # the live cap between rungs
        self.assertTrue(all(math.isfinite(v) for v in five))
        self.assertAlmostEqual(five[1], (1 / 5 - 1 / 8) / (1 / 2 - 1 / 8))
        self.assertAlmostEqual(five[2], (5 - 8) / 6)
        lr.add_hold(5.0, 1.0, 8, 8, -1.0)
        lr.sync(1.0, 8, redraw=True)
        self.assertEqual(lr.draws, 1)
        with self.assertRaises(ValueError):
            L0P.StructuredL0Bayes(K_RUNGS).phi(4.0)                 # no k_nat yet

    def test_holds_at_native_teach_the_level_nothing_about_other_rungs(self):
        lr = self.learner(slope_prec=2.0, ts_scale=0.0)
        for t in range(50):
            lr.add_hold(8.0, 1.0 + 0.01 * t, 8, 8 * (t + 1), -1.0)
        mu, cov = lr.fit(1.0, 400)
        np.testing.assert_allclose(np.diag(cov)[1:], [0.5, 0.5])   # still the prior's 1 / slope_prec
        np.testing.assert_allclose(mu[1:], [0.0, 0.0], atol=1e-12)
        lr.sync(1.0, 400, redraw=True)
        self.assertEqual(lr.export_bias([0.0] * 5), [0.0] * 5)

    def test_a_phase_shift_moves_only_the_baseline_not_the_slopes(self):
        lr = self.learner(ts_scale=0.0)
        sigma = 0.5
        t = 0
        for _ in range(6):                     # phase 1 at native: forecast 10, bill 10
            t += 8
            lr.add_hold(8.0, 10.0, 8, t, -10.0)
        for k, bill in ((2.0, 2.0 - 2 * sigma), (8.0, 2.0), (2.0, 2.0 - 2 * sigma), (8.0, 2.0)):
            t += 8                             # phase 3: forecast 2 at every K; K 2 really 2 sigma cheaper
            lr.add_hold(k, bill, 8, t, -2.0)
        lr.sync(sigma, t, redraw=True)
        bias = lr.export_bias([0.0] * 5)
        self.assertEqual(bias[-1], 0.0)
        self.assertGreater(bias[0], 0.2)       # beats native by more than the switch margin
        self.assertEqual(max(range(5), key=lambda r: bias[r]), 0)

    def test_old_holds_fade(self):
        lr = self.learner(ts_scale=0.0, decay_turns=8.0)
        lr.add_hold(2.0, 0.0, 8, 0, -1.0)
        lr.sync(1.0, 8, redraw=True)
        fresh = lr.export_bias([0.0] * 5)[0]
        lr.sync(1.0, 400, redraw=True)
        self.assertLess(abs(lr.export_bias([0.0] * 5)[0]), abs(fresh) * 1e-6)

    def test_thompson_draws_are_seeded_and_scaled(self):
        a, b = self.learner(seed=7), self.learner(seed=7)
        for lr in (a, b):
            lr.add_hold(2.0, 0.0, 8, 8, -1.0)
            lr.sync(1.0, 8, redraw=True)
        np.testing.assert_array_equal(a.w_draw, b.w_draw)
        mean = self.learner(ts_scale=0.0)
        mean.add_hold(2.0, 0.0, 8, 8, -1.0)
        mean.sync(1.0, 8, redraw=True)
        np.testing.assert_allclose(mean.w_draw, mean.mu[1:])

    def test_the_guard_holds_native_and_the_cap_bounds_the_curve(self):
        lr = self.learner()
        lr.add_hold(2.0, 0.0, 8, 8, -5.0)
        lr.sync(1.0, 8, redraw=True)
        lr.hold_native()
        self.assertEqual(lr.export_bias([1.0, 2.0, 3.0, 0.5, 0.0]), [0.0] * 5)
        capped = L0P.cap_scores([1e12, -1e12, 0.0, math.nan], 3.0)
        self.assertTrue(all(abs(v) < 3.0 + 1e-12 for v in capped))
        self.assertEqual(capped[2:], [0.0, 0.0])
        self.assertEqual(L0P.cap_scores([5.0], 0.0), [5.0])


class SpreadTest(unittest.TestCase):
    def test_the_fallback_chain(self):
        sp = L0P.L0Spread(8)
        self.assertEqual(sp.turn_spread(), 1.0)
        sp.add_turn(4.0)
        self.assertAlmostEqual(sp.turn_spread(), 0.8)                   # |mean| / 5
        sp.add_turn(6.0)
        self.assertAlmostEqual(sp.turn_spread(), 1.0 / math.sqrt(8))    # plain std per hold
        sp.add_turn(4.0)
        sp.add_turn(6.0)
        d = math.sqrt(0.5 * 4.0)                                        # successive differences
        self.assertAlmostEqual(sp.turn_spread(), d / math.sqrt(8))
        for b in (1.0, 2.0, 1.0):
            sp.add_hold(b, 8, True)
        self.assertAlmostEqual(sp.turn_spread(), math.sqrt(0.5))        # settled same-K holds win


# ------------------------------------------------------------- the trainer
TURN, TURNS, LEVELS = 10000, 40, 6
C = [0.0, 100 * M, 300 * M, 900 * M, 2700 * M, 8100 * M]
READ_KEYS = ("probes", "filter_passes", "filter_hits", "seeks", "get_reopens",
             "iter_reopens", "reopen_nanos", "hidden_steps")


def fg(op):
    return [op, op // 10, 0, 0, 0, 0, op // 2, 0, op // 2, 0, 0]


FG = ["rocksdb.point.sst.probe", "rocksdb.bloom.filter.full.positive", "rocksdb.sorted.run.seek",
      "rocksdb.read.table.reopen", "rocksdb.number.db.next.found", "rocksdb.number.iter.skip",
      "rocksdb.number.keys.read", "rocksdb.number.db.seek", "rocksdb.number.keys.written",
      "rocksdb.read.table.reopen.nanos", "rocksdb.rl.scan.setup.nanos"]


def host_log():
    """Snaps every 500 operations; per turn a 16 MiB flush, and an L0 merge of
    four flushes every second turn; the drain at the last turn's end."""
    recs = [{"type": "header", "fg": FG},
            {"type": "stamp", "name": "measure_start", "op": 0, "t_us": 0, "h": 1e9,
             "tickers": dict(zip(FG, fg(0)))}]
    job = 1
    for op in range(500, TURN * TURNS + 1, 500):
        recs.append({"type": "snap", "op": op, "t_us": op * 20, "fg": fg(op)})
        t, k = divmod(op, TURN)
        if k == 1000:
            recs.append({"type": "flush_begin", "job": job, "op": op, "t_us": op * 20, "fg": fg(op)})
            recs.append({"type": "flush_end", "job": job, "op": op + 1, "t_us": op * 20 + 900,
                         "x": 16 * M, "files": 1, "fg": fg(op + 1)})
            job += 1
        if k == 1500 and t % 2 == 1:
            recs.append({"type": "job_begin", "job": job, "op": op, "t_us": op * 20, "fg": fg(op)})
            recs.append({"type": "job_end", "job": job, "op": op + 2000, "t_us": op * 20 + 40000,
                         "start_level": 0, "output_level": 1, "trivial": 0, "s": 32 * M,
                         "o": 50 * M, "x": 82 * M, "ok": 1, "fg": fg(op + 2000)})
            recs.append({"type": "h", "op": op + 2000, "h": 1e9 + op})
            job += 1
    recs.append({"type": "stamp", "name": "drain_start", "op": TURN * TURNS,
                 "t_us": TURN * TURNS * 20, "tickers": dict(zip(FG, fg(TURN * TURNS)))})
    return recs


def plugin_config(acting: int) -> dict:
    cfg = fx.plugin_config()
    cfg.update({"mode": "turn", "turn_arch": "vdn", "turn_acting": acting, "turn_decay": 0,
                "level_reads": 1, "turn_k_rungs": "2:3:4:6:8", "turn_l0_target_rungs": 1,
                "turn_l0_switch_margin": 0.2, "beta_w": 10.0})
    if acting == 1:
        cfg.update({"turn_periods": "1", "turn_slow_explore_decisions": 1})
    else:
        cfg.update({"turn_periods": "1:2:4:4", "turn_slow_explore_decisions": 4,
                    "turn_m_rungs": "0.5:0.7071067811865476:1:1.4142135623730951:2",
                    "turn_target_rungs": 1})
    return cfg


def settings(acting: int, **changes) -> dict:
    s = {"gamma": 0.99, "n_step": 4, "batch": 8, "steps_per_turn": 2, "min_replay": 6,
         "lr": 1e-3, "grad_clip": 10.0, "huber": 1.0, "tau": 0.01, "push_every_turns": 5,
         "clip": 5.0, "hidden_factored": 16, "hidden_vdn": 8, "layers": 2, "c_set": 0.5,
         "seed": 1, "torch_threads": 1, "l0_warmup_turns": 8, "l0_refresh_turns": 8,
         "l0_hold_turns": 4}
    if acting > 1:
        s.update(level_bill3=1, level_bill3_a4="none", level_bill3_a3=0, level_bill3_owed="capped",
                 level_bill3_m_scope="local", level_bill3_l1_m0_baseline_turns=4, deep_ts_turns=4,
                 slow_min_replay=2, slow_batch=4)
    s.update(changes)
    return s


def decisions(acting: int) -> list:
    names = TW.feature_names(acting)
    start = {"type": "turn_start", "arch": "vdn", "acting": acting, "features": names,
             "k_cfg": 8, "l0_target_rungs": 1, "l0_switch_margin": 0.2}
    if acting > 1:
        start["target_rungs"] = 1
    lines = [start]
    B = [20 * M, 110 * M, 360 * M, 950 * M, 2000 * M, 0]
    for t in range(TURNS):
        final = t == TURNS - 1
        k = 8 if t < 22 else 4                               # one move, inside a hold
        x = {n: 0.01 * ((i * 7 + t) % 13) for i, n in enumerate(names)}
        x["l0_files_k"] = (1 + t % 4) / 8
        line = {"type": "turn", "t": t, "op0": t * TURN, "op1": (t + 1) * TURN, "final": int(final),
                "x": x, "masks": [[1, 1, 0, 1]] * LEVELS, "owed": [0.0] * LEVELS, "mid_applies": 0,
                "inflow": [0] * LEVELS,
                "decided": [1, int(t % 2 == 1), int(t % 4 == 3), int(t % 4 == 3), 1, 1] if acting > 1
                else [1] * LEVELS,
                "B": B, "C": C, "applied_k": k, "rung_k": k, "base_k": 8,
                "applied_m": [1.0] * LEVELS, "rung_m": [1.0] * LEVELS,
                "level_reads": {key: [(i + 1) * (t + 2) * (n + 1) for n in range(LEVELS)]
                                for i, key in enumerate(READ_KEYS)}}
        if acting > 1:
            line["slow_x"] = [[0.0] * TW.N_SLOW] + [[0.4, 0.1, 0.8 + 0.01 * t, 0.7, 0.6]
                                                     for _ in range(1, acting)]
        if not final:
            line.update({"action": ["hold"] * LEVELS, "set": 0, "explored": -1, "eps": 0.1})
        lines.append(line)
    return lines + [{"type": "stop"}]


def write(path, records):
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in records))


DRIVER = """
import dataclasses
import json, sys
sys.path.insert(0, {root!r})
from learner import turn_trainer as T
sys.argv = ["turn_trainer"] + {argv!r}
try:
    code = T.main()
except SystemExit as e:
    code = e.code
print(json.dumps({{"torch": "torch" in sys.modules, "code": code}}))
"""


class TrainerTest(unittest.TestCase):
    def run_trainer(self, tmp: str, acting: int) -> tuple:
        d = Path(tmp)
        (d / "plugin_config.json").write_text(json.dumps(plugin_config(acting)))
        (d / "settings.json").write_text(json.dumps({"trainer": settings(acting)}))
        write(d / "decisions.jsonl", decisions(acting))
        write(d / "host_log.jsonl", host_log())
        (d / "weights").mkdir()
        argv = ["--plugin-config", str(d / "plugin_config.json"), "--decisions", str(d / "decisions.jsonl"),
                "--host-log", str(d / "host_log.jsonl"), "--weights", str(d / "weights.bin"),
                "--settings", str(d / "settings.json"), "--log", str(d / "log.jsonl"),
                "--summary", str(d / "summary.json"), "--archive", str(d / "weights")]
        env = dict(os.environ, PYTHONPATH="")
        out = subprocess.run([sys.executable, "-I", "-c", DRIVER.format(root=str(RL_AGENT), argv=argv)],
                             capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        verdict = json.loads(out.stdout.strip().splitlines()[-1])
        log = [json.loads(line) for line in (d / "log.jsonl").read_text().splitlines()]
        return verdict, log, d

    def check_common(self, verdict, log, d, acting):
        self.assertFalse(verdict["torch"], "PyTorch was imported")
        raw = (d / "weights.bin").read_bytes()
        self.assertEqual(raw[:8], TW.MAGIC_V4)
        w = TW.decode(raw)
        self.assertEqual((w.arch, w.acting, w.heads, w.nets), (1, acting, 1, []))
        self.assertEqual(len(w.l0_bias), len(K_RUNGS))
        self.assertGreaterEqual(w.version, 3)
        self.assertTrue(all(math.isfinite(v) for v in w.l0_bias))
        self.assertFalse(any(r["type"] == "train" for r in log))
        self.assertTrue(all(r["td"] == 0.0 for r in log if r["type"] == "turn"))
        holds = [r for r in log if r["type"] == "l0_hold"]
        self.assertTrue(holds)
        self.assertTrue(any(h["is_stay"] == 1 for h in holds))
        self.assertTrue(any(h["is_stay"] == 0 for h in holds))      # the hold the move fell in
        for h in holds:
            parts = h["r0_lin"] + h["r0_hst"] + h["m0_total"] + h["owed_delta"]
            self.assertAlmostEqual(h["bill_per_turn"], parts, delta=1e-9 * max(1.0, abs(parts)))
        ts = [r for r in log if r["type"] == "l0_ts"]
        self.assertTrue(ts)
        self.assertTrue(all(r["t"] >= 8 and r["t"] % 8 == 0 for r in ts))
        self.assertTrue(any(r["drew"] == 1 for r in ts))
        self.assertEqual(ts[0]["k_nat"], 8.0)
        for r in ts:
            self.assertTrue(all(abs(v) < 3.0 + 1e-12 for v in r["prior_score"]))
            self.assertEqual(r["prior_score"][-1], 0.0)                  # native is the reference
        pushes = [r for r in log if r["type"] == "push"]
        self.assertTrue(all(r["rltw"] == 4 for r in pushes))
        self.assertEqual(pushes[-1]["l0_bias"], w.l0_bias)
        levels = next(r for r in log if r["type"] == "levels")
        self.assertEqual((levels["l0_target_rungs"], levels["zero_mlp"]), (1, 1))
        self.assertEqual(levels["l0_draws"], sum(r["drew"] for r in ts))
        archived = sorted((d / "weights").iterdir())
        self.assertTrue(archived)
        for f in archived:
            self.assertEqual(f.read_bytes()[:8], TW.MAGIC_V4)
        return w

    def test_l0_alone_writes_rltw0004_without_pytorch(self):
        with tempfile.TemporaryDirectory() as tmp:
            verdict, log, d = self.run_trainer(tmp, 1)
            w = self.check_common(verdict, log, d, 1)
            self.assertIsNone(w.deep_rungs)

    def test_l0_and_the_deep_levels_write_rltw0004_without_pytorch(self):
        with tempfile.TemporaryDirectory() as tmp:
            verdict, log, d = self.run_trainer(tmp, 4)
            w = self.check_common(verdict, log, d, 4)
            self.assertEqual(len(w.deep_rungs), 3)
            self.assertTrue(any(r["type"] == "deep_ts" for r in log))


class SettingsTest(unittest.TestCase):
    def test_the_l0_keys_and_their_checks(self):
        from learner import level_bills as LB
        got = LB.l0_ts_settings({}, True)
        self.assertEqual(got["l0_hold_turns"], 8)
        self.assertEqual(got["l0_ts_scale"], 0.25)
        self.assertEqual(LB.l0_ts_settings({}, False), {})
        with self.assertRaisesRegex(ValueError, "turn_l0_target_rungs 1"):
            LB.l0_ts_settings({"l0_ts_scale": 0.1}, False)
        for key, bad in (("l0_hold_turns", 0), ("l0_hold_turns", 2.5), ("l0_ts_obs_std", 0.0),
                         ("l0_prior_cap", -1.0), ("l0_ts_require_signal", 2), ("l0_ts_scale", math.nan),
                         ("l0_warmup_turns", True)):
            with self.assertRaises(ValueError, msg=key):
                LB.l0_ts_settings({key: bad}, True)


class CapAnchorTest(unittest.TestCase):
    RAW = [-37.5, -12.5, 0.0, 12.5, 18.75]

    def test_cap_scores_best_anchor_preserves_top_gap(self):
        z = L0P.cap_scores(self.RAW, 3.0)
        self.assertLess(z[4] - z[3], 0.01)
        b = L0P.cap_scores(self.RAW, 3.0, anchor="best")
        self.assertEqual(b[4], 0.0)
        self.assertGreater(b[4] - b[3], 2.8)
        self.assertTrue(all(abs(v) <= 3.0 for v in b))

    def test_cap_scores_best_anchor_respects_legal_mask(self):
        out = L0P.cap_scores([-10.0, -4.0, 0.0, 6.0, 10.0], 3.0, anchor="best",
                             legal=[True, True, True, False, False])
        self.assertEqual(out[2], 0.0)
        self.assertGreater(out[2] - out[1], 2.5)
        self.assertTrue(all(abs(v) <= 3.0 for v in out))

    def test_cap_scores_best_anchor_all_zero_is_all_zero(self):
        self.assertEqual(L0P.cap_scores([0.0] * 5, 3.0, anchor="best"), [0.0] * 5)
        self.assertEqual(L0P.cap_scores([0.0] * 5, 3.0, anchor="best", legal=[False] * 5), [0.0] * 5)

    def test_cap_scores_anchor_is_checked_and_zero_is_legacy(self):
        with self.assertRaises(ValueError):
            L0P.cap_scores([1.0], 3.0, anchor="top")
        self.assertEqual(L0P.cap_scores(self.RAW, 3.0, anchor="zero", legal=[True] * 5),
                         [3.0 * math.tanh(v / 3.0) for v in self.RAW])


class HuberTest(unittest.TestCase):
    def learner(self, **kw):
        lr = L0P.StructuredL0Bayes(K_RUNGS, **kw)
        lr.set_k_nat(8.0)
        return lr

    def test_huber_irls_matches_ols_without_outliers(self):
        a, b = self.learner(huber_delta=0.0), self.learner(huber_delta=3.0)
        t = 0
        for k, bill in ((8.0, 0.2), (6.0, -0.4), (4.0, 0.7), (8.0, -0.3), (6.0, 0.5), (4.0, -0.6)):
            t += 8
            for lr in (a, b):
                lr.add_hold(k, bill, 8, t, 0.0)
        mu_a, cov_a = a.fit(1.0, t)
        mu_b, cov_b = b.fit(1.0, t)
        np.testing.assert_allclose(mu_a, mu_b, atol=1e-9)
        np.testing.assert_allclose(cov_a, cov_b, atol=1e-9)

    def test_huber_irls_limits_warmup_outlier_slope(self):
        def build(delta):
            lr = self.learner(huber_delta=delta)
            t = 0
            for k, bill in ((4.0, -20.0), (4.0, -20.0), (8.0, 0.0), (8.0, 0.0), (8.0, 0.0),
                            (6.0, 0.0), (6.0, 0.0), (8.0, 0.0)):
                t += 8
                lr.add_hold(k, bill, 8, t, 0.0)
            return lr.fit(1.0, t)[0]
        ols, hub = build(0.0), build(3.0)
        self.assertGreater(float(np.abs(ols[1:]).max()), 3.0)
        self.assertLess(float(np.abs(hub[1:]).max()), 1.5)
        self.assertLess(abs(hub[0]), 1.0)

    def test_huber_delta_is_checked(self):
        for bad in (-1.0, math.nan, math.inf, True):
            with self.assertRaises(ValueError, msg=bad):
                L0P.StructuredL0Bayes(K_RUNGS, huber_delta=bad)


if __name__ == "__main__":
    unittest.main()
