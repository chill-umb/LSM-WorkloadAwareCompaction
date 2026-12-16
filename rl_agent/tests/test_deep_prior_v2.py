"""Tests for the s2v2 deep-level learner pieces in learner/deep_prior.py:
- `phi_merge_v2`: equals v1 on a calm level, scales with backlog, and prices
  clean-up with a rung-free ratio (spec tests 1, 2).
- `MergePriorTracker.delta_rungs_v2`: zero until the level has merged out this
  run, then the live k_byte with no fallback constant; the gate is one-way and
  stays open while the running mean of merges out fades (spec test 3 and the
  gate fix).
- Net surviving inflow and the saturation factor.
- `cap_scores`: the tanh cap.
- `RungThompsonLearner(joint=True)`: a level parked on one rung keeps its
  prior width, data with both rungs moves the offset, and each hold keeps the
  prior it closed under (spec tests 4, 5).
"""

import math
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from learner import deep_prior as DP  # noqa: E402

RUNGS = [0.5, math.sqrt(0.5), 1.0, math.sqrt(2.0), 2.0]
NATIVE = 2
MiB = 1024.0 * 1024.0


def _st(n=4):
    return {"n": n, "full": [True, True, True, False, False], "push": [1e-13] * 5}


class PhiMergeV2Test(unittest.TestCase):
    def test_calm_level_equals_v1(self):
        Cn = [0.0, 100e6, 600e6, 3600e6, 21600e6]
        B = [0.0, 100e6, 600e6, 3000e6, 20000e6]
        st = _st()
        w, f, u, k = 2e-14, 3e6, 1e-6, 0.7
        for j in (1, 2):
            for m in RUNGS:
                v1 = DP.phi_merge_cal(j, m * Cn[j], B, Cn, 6.0, st["n"], st["full"], st["push"],
                                      w, f, u, k, H=128.0)
                # B_j == Cn_j: b_ema == Cn_j, ov_in_pt == u (fill 1), s_sat 1, f_net == f_in
                v2 = DP.phi_merge_v2(j, m, B, Cn, 6.0, st["n"], st["full"], st["push"],
                                     w, f, u, Cn[j], 1.0, k, H=128.0)
                self.assertAlmostEqual(v1, v2, delta=1e-9 * max(1.0, abs(v1)), msg=(j, m))

    def test_backlog_scales_incoming_and_r_win(self):
        Cn = [0.0, 100e6, 600e6, 3600e6, 21600e6]
        j, H, ov, w, k = 2, 128.0, 1e-6, 2e-14, 0.5
        B3 = [0.0, 100e6, 3 * 600e6, 3600e6, 20000e6]
        # no inflow and no outgoing (bottom level): only the incoming term
        v1 = DP.phi_merge_v2(j, 1.0, B3, Cn, 6.0, j, [True] * 5, [0.0] * 5, w, 0.0, ov, Cn[j], 3.0, k, H=H)
        self.assertAlmostEqual(v1, H * ov * 3.0)          # B_avg = B_eq = 3 Cn over b_ema = Cn
        # r_win = B_(j+1) / (3 m Cn_j): check against a hand computation at m = 2
        m = 2.0
        f = 0.0
        v = DP.phi_merge_v2(j, m, B3, Cn, 6.0, 4, [True] * 5, [0.0] * 5, w, f, 0.0, Cn[j], 3.0, k, H=H)
        b_eq = 3.0 * m * Cn[j]
        b_end = B3[j]                                      # f_net == 0: the level stays where it is
        out_cln = max(0.0, b_end - 3.0 * Cn[j])
        r_cln = min(B3[j + 1] / (3.0 * Cn[j]), 12.0)
        self.assertGreater(b_eq, B3[j])
        self.assertAlmostEqual(v, out_cln * w * (1 + k * r_cln), delta=1e-12)
        # shrink to 0.5x with backlog 3: B_eq = 1.5 Cn < B_j -> drains to B_eq, r_win uses B_eq
        m = 0.5
        v = DP.phi_merge_v2(j, m, B3, Cn, 6.0, 4, [True] * 5, [0.0] * 5, w, 0.0, 0.0, Cn[j], 3.0, k, H=H)
        b_eq = 3.0 * m * Cn[j]
        out_win = B3[j] - b_eq
        out_cln = max(0.0, b_eq - 3.0 * Cn[j])
        r_win = min(B3[j + 1] / b_eq, 12.0)
        r_cln = min(B3[j + 1] / (3.0 * Cn[j]), 12.0)
        self.assertAlmostEqual(v, out_win * w * (1 + k * r_win) + out_cln * w * (1 + k * r_cln),
                               delta=1e-12)

    def test_saturated_shrink_gets_no_phantom_cleanup_refund(self):
        Cn = [0.0, 100e6, 600e6, 3600e6, 21600e6]
        j, H, w, k = 2, 128.0, 2e-14, 0.5
        B = [0.0, 100e6, 3 * Cn[j], 3600e6, 20000e6]

        def cost(m, inflow, overlap):
            return DP.phi_merge_v2(j, m, B, Cn, 6.0, 4, [True] * 5, [0.0] * 5,
                                   w, inflow, 0.0, Cn[j], 3.0, overlap, H=H)

        r_win = B[j + 1] / (1.5 * Cn[j])
        self.assertEqual(cost(1.0, 0, k), 0.0)
        self.assertAlmostEqual(cost(0.5, 0, k) - cost(1.0, 0, k),
                               1.5 * Cn[j] * w * (1 + k * r_win), delta=1e-15)
        # With equal prices for outgoing and clean-up bytes, the total cost
        # divided by w measures their sum directly. Include partial fills.
        for f in (3e6, 10e6, 20e6):
            for m in (1.0, math.sqrt(2), 2.0):
                with self.subTest(f=f, m=m):
                    self.assertAlmostEqual(cost(m, f, 0.0) / w, B[j] + f * H - 3 * Cn[j], delta=1e-5)

    def test_cleanup_is_rung_free(self):
        """For m >= 1 with tiny f_net: out_win + out_cln is the same at every
        rung and the clean-up price p_cln does not move with the rung."""
        Cn = [0.0, 100e6, 600e6, 3600e6, 21600e6]
        B = [0.0, 100e6, 700e6, 3600e6, 20000e6]
        j, H, w, k, f = 2, 128.0, 2e-14, 0.8, 1.0      # f_net 1 byte/turn: nothing fills
        totals = []
        for m in (1.0, math.sqrt(2.0), 2.0):
            b_eq = m * Cn[j]
            b_end = min(b_eq, B[j] + f * H) if b_eq > B[j] else b_eq
            out_win = max(0.0, B[j] + f * H - b_end)
            out_cln = max(0.0, b_end - Cn[j])
            totals.append(out_win + out_cln)
            v = DP.phi_merge_v2(j, m, B, Cn, 6.0, 4, [True] * 5, [0.0] * 5, w, f, 0.0, Cn[j], 1.0, k, H=H)
            p_cln = w * (1 + k * min(B[j + 1] / Cn[j], 12.0))
            p_win = w * (1 + k * min(B[j + 1] / b_eq, 12.0))
            self.assertAlmostEqual(v, out_win * p_win + out_cln * p_cln, delta=1e-12)
        for t in totals[1:]:
            self.assertAlmostEqual(t, totals[0], delta=1e-3)


class TrackerV2Test(unittest.TestCase):
    Cn = [0.0, 100e6, 600e6, 3600e6, 21600e6]
    B = [0.0, 100e6, 600e6, 3000e6, 20000e6]

    def _turn(self, tr, mergeout2=0.0, fed2=0.0, paid1=1e-6, moved1=5e6, B=None):
        tr.update(B or self.B, self.Cn, [0, paid1, 1e-6, 0, 0], [0, moved1, 4e6, 0, 0],
                  [0, 8e6, fed2, 0, 0], [0, 4e6, mergeout2, 0, 0], C_app=list(self.Cn))

    def test_gate_closed_until_level_merges_out(self):
        tr = DP.MergePriorTracker((1, 2, 3), len(self.Cn), 6.0)
        st, w = _st(), 2e-14
        for _ in range(10):
            self._turn(tr, fed2=10e6)                   # L2 is fed but merges nothing out
        self.assertFalse(tr.merged_out(2))
        self.assertIsNone(tr.k_byte_live(2))
        self.assertEqual(tr.delta_rungs_v2(2, RUNGS, self.B, self.Cn, st, w), [0.0] * 5)
        # v1 on the same state still guesses (k_byte 1.0)
        self.assertNotEqual(tr.delta_rungs(2, RUNGS, self.B, self.Cn, st, w), [0.0] * 5)
        # the bottom level (j == n) is not gated: it has no outgoing merge to wait for
        self.assertNotEqual(tr.delta_rungs_v2(3, RUNGS, self.B, self.Cn, DP_st3(), w), [0.0] * 5)

    def test_live_k_byte_once_merged_no_fallback_constant(self):
        tr = DP.MergePriorTracker((1, 2, 3), len(self.Cn), 6.0)
        st, w = _st(), 2e-14
        self._turn(tr, mergeout2=20e6, fed2=40e6)
        self.assertTrue(tr.merged_out(2))
        k = tr.k_byte_live(2)
        bj_e = max(tr.b_e[2] / tr.b_w, 1.0)
        r_mod = min((tr.b_e[3] / tr.b_w) / bj_e, 12.0)
        r_real = (tr.fed_e[2] - tr.sout_e[2]) / tr.sout_e[2]
        self.assertAlmostEqual(k, min(1.5, max(0.05, r_real / r_mod)))
        self.assertEqual(k, tr.k_byte(2, w))         # same live ratio as v1 once v1 has evidence
        self.assertNotEqual(tr.delta_rungs_v2(2, RUNGS, self.B, self.Cn, st, w), [0.0] * 5)

    def test_gate_is_one_way_while_merges_fade(self):
        """The gate fix: sout_e fades below MIN_BYTES while a raised level
        fills and merges nothing out; the gate must stay open."""
        tr = DP.MergePriorTracker((1, 2, 3), len(self.Cn), 6.0)
        st, w = _st(), 2e-14
        self._turn(tr, mergeout2=64 * MiB, fed2=128 * MiB)
        for _ in range(500):
            self._turn(tr)
        self.assertLessEqual(tr.sout_e[2], DP.MIN_BYTES)   # the running mean has faded
        self.assertTrue(tr.merged_out(2))
        self.assertIsNotNone(tr.k_byte_live(2))
        self.assertEqual(tr.k_byte(2, w), 1.0)              # v1 has fallen back to its guess
        self.assertNotEqual(tr.delta_rungs_v2(2, RUNGS, self.B, self.Cn, st, w), [0.0] * 5)

    def test_net_inflow_removes_overwrites_and_saturation(self):
        tr = DP.MergePriorTracker((1, 2, 3), len(self.Cn), 6.0)
        # first turn: no previous size -> the whole inflow
        self._turn(tr, moved1=10e6)
        self.assertAlmostEqual(tr.f_net(2), 10e6)
        # next: 10e6 in, level grew 2e6 and sent 4e6 out -> 6e6 survived
        B2 = list(self.B)
        B2[2] += 2e6
        tr2 = DP.MergePriorTracker((1, 2, 3), len(self.Cn), 6.0)
        self._turn(tr2, moved1=10e6)
        self._turn(tr2, moved1=10e6, B=B2)
        lam = DP.LAM32
        self.assertAlmostEqual(tr2.f_net(2), (lam * 10e6 + 6e6) / (lam + 1.0))
        self.assertLess(tr2.f_net(2), tr2.f_in(2))
        # calm level (B_2 == Cn_2): s_sat 1; a level held 3x above its target: s_sat 3
        self.assertAlmostEqual(tr.s_sat(2, self.Cn), 1.0)
        tr3 = DP.MergePriorTracker((1, 2, 3), len(self.Cn), 6.0)
        B3 = list(self.B)
        B3[2] = 3 * self.Cn[2]
        for _ in range(5):
            self._turn(tr3, B=B3)
        self.assertAlmostEqual(tr3.s_sat(2, self.Cn), 3.0)


def DP_st3():
    return {"n": 3, "full": [True] * 5, "push": [1e-13] * 5}


class CapTest(unittest.TestCase):
    def test_tanh_cap_bounds_and_keeps_small_scores(self):
        raw = DP.prior_to_per_turn_reward([-1e9, 0.0, 5.0, 1e9], 128.0, 1e-12)
        capped = DP.cap_scores(raw, 3.0)
        self.assertTrue(all(abs(v) <= 3.0 for v in capped))   # tanh reaches 1.0 in floating point
        self.assertAlmostEqual(DP.cap_scores([0.5], 3.0)[0], 3.0 * math.tanh(0.5 / 3.0))
        self.assertGreater(DP.cap_scores([0.5], 3.0)[0], 0.49)
        self.assertEqual(DP.cap_scores([1.0, -2.0], 0.0), [1.0, -2.0])


class CapAnchorTest(unittest.TestCase):
    def test_deep_cap_scores_best_anchor(self):
        raw = [-30.0, -10.0, 0.0, 5.0, 12.0]
        out = DP.cap_scores(raw, 3.0, anchor="best")
        self.assertEqual(out[4], 0.0)
        self.assertTrue(all(-3.0 <= v <= 0.0 for v in out))
        legal = DP.cap_scores(raw, 3.0, anchor="best", legal=[True, True, True, True, False])
        self.assertEqual(legal[3], 0.0)
        self.assertEqual(DP.cap_scores([0.0] * 5, 3.0, anchor="best"), [0.0] * 5)
        self.assertEqual(DP.cap_scores(raw, 3.0), [3.0 * math.tanh(v / 3.0) for v in raw])
        with self.assertRaises(ValueError):
            DP.cap_scores(raw, 3.0, anchor="x")


class JointLearnerTest(unittest.TestCase):
    def _lr(self, **kw):
        return DP.RungThompsonLearner(5, 5, obs_std=1.0, prior_prec=2.0, ts_scale=0.25,
                                      use_slow_features=False, joint=True, native=NATIVE, **kw)

    def test_parked_on_one_rung_keeps_prior_width(self):
        lr = self._lr()
        for t in range(100):
            lr.add_hold([0.0] * 5, 4, 1.0, turns=16, t_end=t)
        mu, cov, c = lr.fit_joint(1.0)
        self.assertLess(abs(mu[4]), 1e-2)
        self.assertAlmostEqual(math.sqrt(cov[3, 3]), 1.0 / math.sqrt(2.0), delta=1e-3)
        self.assertAlmostEqual(c, -1.0, delta=1e-2)       # the baseline takes the level's cost
        self.assertEqual(mu[NATIVE], 0.0)
        # cheaper native holds and dearer 2x holds: the 2x offset turns strongly negative
        for t in range(5):
            lr.add_hold([0.0] * 5, NATIVE, 0.2, turns=16, t_end=100 + t)
        for t in range(20):
            lr.add_hold([0.0] * 5, 4, 1.6, turns=16, t_end=105 + t)
        mu, cov, c = lr.fit_joint(1.0)
        self.assertLess(mu[4], -0.5)

    def test_holds_keep_their_own_prior(self):
        """Old holds keep the prior they closed under; a later prior change
        does not re-price them."""
        lr = self._lr()
        for t in range(10):
            lr.add_hold([0.0] * 5, 4, -10.0, turns=16, t_end=t, prior_pt=10.0)
        for t in range(10):
            lr.add_hold([0.0] * 5, NATIVE, 0.0, turns=16, t_end=10 + t, prior_pt=0.0)
        mu_a, _, _ = lr.fit_joint(1.0)
        # y = -b - prior: 2x holds 0, native holds 0 -> no residual offset
        self.assertAlmostEqual(mu_a[4], 0.0, delta=1e-9)
        # sync with a different current prior: the fit does not change
        lr.sync([0.0, 0.0, 0.0, 0.0, -50.0], 1.0, [0.0] * 5, [1.0] * 5, 5.0,
                redraw=True, rng=np.random.default_rng(3))
        mu_b, _, _ = lr.fit_joint(1.0)
        self.assertTrue(np.array_equal(mu_a, mu_b))

    def test_sync_draws_native_zero_and_pins_draw(self):
        lr = self._lr()
        self.assertFalse(lr.redraw([0.0] * 5, 1.0, [0.0] * 5, [1.0] * 5, 5.0, np.random.default_rng(1)))
        for t in range(6):
            lr.add_hold([0.0] * 5, 3 if t % 2 else NATIVE, 0.5, turns=16, t_end=t, prior_pt=0.1)
        self.assertTrue(lr.redraw([0.0] * 5, 1.0, [0.0] * 5, [1.0] * 5, 5.0, np.random.default_rng(1)))
        self.assertEqual(float(lr.delta_theta[NATIVE][0]), 0.0)
        first = [float(d[0]) for d in lr.delta_theta]
        self.assertTrue(lr.sync([0.0] * 5, 1.0, [0.0] * 5, [1.0] * 5, 5.0, redraw=False))
        self.assertEqual([float(d[0]) for d in lr.delta_theta], first)
        bias, w = lr.export_params([0.0, 0.0, 0.0, 0.5, 0.0])
        self.assertAlmostEqual(bias[3], 0.5 + first[3])
        self.assertEqual(w, [[0.0] * 5 for _ in range(5)])
        lr.hold_native()
        self.assertEqual([float(d[0]) for d in lr.delta_theta], [0.0] * 5)
        self.assertFalse(lr.sync([0.0] * 5, 1.0, [0.0] * 5, [1.0] * 5, 5.0, redraw=False))

    def test_joint_refusals(self):
        with self.assertRaises(ValueError):
            DP.RungThompsonLearner(5, 5, use_slow_features=True, joint=True, native=NATIVE)
        with self.assertRaises(ValueError):
            DP.RungThompsonLearner(5, 5, use_slow_features=False, joint=True, native=None)


if __name__ == "__main__":
    unittest.main()
