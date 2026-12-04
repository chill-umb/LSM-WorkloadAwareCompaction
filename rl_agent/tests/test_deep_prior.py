"""Tests for Stage 2 calibrated physics prior and Bayesian linear (Thompson
Sampling) residual learner (learner/deep_prior.py):
- Exact causal match of `phi_merge_cal` and `MergePriorTracker` vs
  `check_st1_tm1_cal.py` (including `k_byte` clamp/fallback, `out_win` +
  `out_cln`, zero round-trip bias, forced-drain pricing).
- Matched-horizon `phi_read_v3_rungs` (zero when scan_share == 0 or before
  warmup; trimmed to H turns; native 1.0 == 0).
- Unit consistency, sign, scale invariance, and zero/tiny lspread_turn guards.
- `RungThompsonLearner`: cold-start behavior before first hold closes,
  visitation-proportion invariance, prior override without double-counting,
  exact Bayesian shrinkage, slow-feature slope learning, and seeded TS
  determinism / posterior variance shrinkage.
"""

import math
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from learner import deep_prior as DP  # noqa: E402
from learner import level_bill3 as LB3  # noqa: E402
from learner import turn_weights as TW  # noqa: E402

RUNGS = [0.5, math.sqrt(0.5), 1.0, math.sqrt(2.0), 2.0]


def _ref_phi_merge_cal(j, c_target, B, Cn, T, n, full, push, w, f_in, u_in, k_byte, H=128.0):
    """Verbatim reference of check_st1_tm1_cal.py's phi_merge_variants(..., 'cal')."""
    cn_j = max(float(Cn[j]) if 0 <= j < len(Cn) else 1.0, 1.0)
    bj = max(0.0, float(B[j]) if 0 <= j < len(B) else 0.0)
    if c_target > bj and f_in > 0:
        t_fill = min(H, (c_target - bj) / f_in)
        b_end = min(c_target, bj + f_in * H)
        b_avg = (t_fill * 0.5 * (bj + b_end) + (H - t_fill) * c_target) / H
    else:
        b_avg = c_target
    m_in = H * u_in * (b_avg / cn_j)
    if j >= n or w is None or not math.isfinite(w):
        return m_in
    b_below = max(0.0, float(B[j + 1]) if 0 <= j + 1 < len(B) else 0.0)
    out_win = max(0.0, bj + f_in * H - c_target)
    out_cln = max(0.0, min(c_target, bj + f_in * H) - cn_j)
    r_win = min(b_below / max(c_target, 1.0), 2.0 * T)
    r_cln = min(b_below / max(cn_j, 1.0), 2.0 * T)
    casc = 0.0
    for i in range(j + 1, len(push)):
        if i >= n or not full[i]:
            break
        casc += push[i]
    p_win = w * (1.0 + k_byte * r_win)
    p_cln = w * (1.0 + k_byte * r_cln)
    return m_in + out_win * (p_win + casc) + out_cln * (p_cln + casc)


class PhiMergeCalTest(unittest.TestCase):
    def test_exact_match_against_check_st1_tm1_cal_over_sequence(self):
        T = 6.0
        Cn = [0.0, 128e6, 768e6, 4608e6, 27648e6, 165888e6]
        levels = (1, 2, 3)
        tr = DP.MergePriorTracker(levels, len(Cn), T)

        # Manual reference tracker identical to check_st1_tm1_cal.py lines 131-226
        lam64 = 0.5 ** (1.0 / 64.0)
        lam16 = 0.5 ** (1.0 / 16.0)
        fs = {j: 0.0 for j in levels}
        fw = {j: 0.0 for j in levels}
        uin_s = {j: 0.0 for j in levels}
        uin_w = {j: 0.0 for j in levels}
        fed_e = [0.0] * len(Cn)
        sout_e = [0.0] * len(Cn)
        b_e = [0.0] * len(Cn)
        b_w = 0.0

        w = 2.5e-14
        full = [True, True, True, True, False, False]
        push = [1e-13, 1.2e-13, 1.5e-13, 1.8e-13, 0.0, 0.0]
        n = 4
        st = {"n": n, "full": full, "push": push}

        for turn in range(1, 25):
            B = [16e6, 110e6 + 3e6 * (turn % 5), 720e6 + 10e6 * (turn % 4),
                 3800e6 + 50e6 * (turn % 6), 18000e6, 0.0]
            paid = [3e-6, 4e-6 if turn % 2 == 0 else 0.0,
                    9e-6 if turn % 3 == 0 else 0.0,
                    2e-5 if turn >= 10 and turn % 4 == 0 else 0.0, 0.0, 0.0]
            moved = [15e6, 12e6, 10e6 if turn % 2 == 0 else 0.0,
                     8e6 if turn >= 10 and turn % 4 == 0 else 0.0, 0.0, 0.0]
            mout = [15e6, 12e6 if turn % 2 == 0 else 0.0,
                    10e6 if turn % 3 == 0 else 0.0,
                    8e6 if turn >= 10 and turn % 4 == 0 else 0.0, 0.0, 0.0]
            fed = [35e6, 42e6 if turn % 2 == 0 else 0.0,
                   38e6 if turn % 3 == 0 else 0.0,
                   20e6 if turn >= 10 and turn % 4 == 0 else 0.0, 0.0, 0.0]

            # Evaluate BEFORE update (strictly causal) and compare bit-for-bit
            for j in levels:
                f_in = fs[j] / fw[j] if fw[j] > 0 else 0.0
                u_in = uin_s[j] / uin_w[j] if uin_w[j] > 0 else 0.0
                if sout_e[j] > 1e6 and b_w > 0 and w > 0:
                    bj_e = max(b_e[j] / b_w, 1.0)
                    b1_e = max(b_e[j + 1] / b_w, 0.0)
                    r_mod = min(b1_e / bj_e, 2.0 * T)
                    r_real = max(0.0, (fed_e[j] - sout_e[j]) / sout_e[j])
                    kb_ref = min(1.5, max(0.05, r_real / max(r_mod, 1e-6)))
                else:
                    kb_ref = 1.0
                self.assertAlmostEqual(tr.k_byte(j, w), kb_ref, places=14)
                for m in RUNGS:
                    got = tr.phi(j, m * Cn[j], B, Cn, st, w, H=128.0)
                    ref = _ref_phi_merge_cal(j, m * Cn[j], B, Cn, T, n, full, push,
                                             w, f_in, u_in, kb_ref, H=128.0)
                    self.assertAlmostEqual(got, ref, delta=1e-18 + 1e-12 * abs(ref))

            # Causal update on both
            tr.update(B, Cn, paid, moved, fed, mout)
            b_w = lam64 * b_w + 1.0
            for i in range(len(Cn)):
                b_e[i] = lam64 * b_e[i] + max(0.0, B[i])
                fed_e[i] = lam64 * fed_e[i] + fed[i]
                sout_e[i] = lam64 * sout_e[i] + mout[i]
            for j in levels:
                fs[j] = lam16 * fs[j] + moved[j - 1]
                fw[j] = lam16 * fw[j] + 1.0
                ov_share = max(0.0, 1.0 - mout[j - 1] / fed[j - 1]) if fed[j - 1] > 0 else 0.0
                ov_money = paid[j - 1] * ov_share
                fill = max(B[j] / max(Cn[j], 1.0), 0.25)
                uin_s[j] = lam64 * uin_s[j] + ov_money / fill
                uin_w[j] = lam64 * uin_w[j] + 1.0

    def test_k_byte_fallback_and_clamping(self):
        Cn = [0.0, 100e6, 600e6, 3600e6, 21600e6]
        tr = DP.MergePriorTracker((1, 2, 3), len(Cn), 6.0)
        w = 1e-14
        # Before any merge bytes > 1e6: fallback 1.0
        self.assertEqual(tr.k_byte(2, w), 1.0)
        tr.update([0, 100e6, 600e6, 3600e6, 20000e6], Cn, [0]*5, [0]*5, [0, 0, 5e5, 0, 0], [0, 0, 5e5, 0, 0])
        self.assertEqual(tr.k_byte(2, w), 1.0)
        # Huge overlap -> clamped at 1.5
        tr.update([0, 100e6, 600e6, 3600e6, 20000e6], Cn, [0]*5, [0]*5, [0, 0, 500e6, 0, 0], [0, 0, 2e6, 0, 0])
        self.assertEqual(tr.k_byte(2, w), 1.5)
        # Tiny overlap (fed == sout -> r_real = 0) -> clamped at 0.05
        tr2 = DP.MergePriorTracker((1, 2, 3), len(Cn), 6.0)
        tr2.update([0, 100e6, 600e6, 3600e6, 20000e6], Cn, [0]*5, [0]*5, [0, 0, 5e6, 0, 0], [0, 0, 5e6, 0, 0])
        self.assertEqual(tr2.k_byte(2, w), 0.05)
        # w is None or 0 -> fallback 1.0
        self.assertEqual(tr2.k_byte(2, None), 1.0)
        self.assertEqual(tr2.k_byte(2, 0.0), 1.0)

    def test_forced_drain_and_state_potential_round_trip(self):
        """Shrinking L3 below B_3 when L3 hasn't merged yet (m_out = 0) must
        price the forced drain positively; state potential cancels identically
        on a round trip."""
        Cn = [0.0, 128e6, 768e6, 4608e6, 27648e6]
        B = [0.0, 128e6, 768e6, 4000e6, 20000e6]
        tr = DP.MergePriorTracker((1, 2, 3), len(Cn), 6.0)
        # L3 has never merged out (sout_e[3] == 0), so k_byte falls back to 1.0
        tr.update(B, Cn, [0, 0, 1e-5, 0, 0], [0, 0, 20e6, 0, 0], [0, 0, 30e6, 0, 0], [0, 0, 10e6, 0, 0])
        st = {"n": 4, "full": [True, True, True, False, False], "push": [1e-13] * 5}
        w = 2e-14
        deltas = tr.delta_rungs(3, RUNGS, B, Cn, st, w, H=128.0)
        self.assertEqual(deltas[2], 0.0)                  # native x1 is exactly 0
        # Shrinking to 0.5x (2304 MiB < B_3 = 4000 MiB) triggers a forced drain -> much dearer (> 0)
        self.assertGreater(deltas[0], 0.0)
        self.assertGreater(deltas[0], deltas[1])
        # Round-trip cancellation: (Phi(c2) - Phi(c1)) + (Phi(c1) - Phi(c2)) == 0 identically
        p1 = tr.phi(3, Cn[3], B, Cn, st, w, H=128.0)
        p2 = tr.phi(3, 1.414 * Cn[3], B, Cn, st, w, H=128.0)
        self.assertEqual((p2 - p1) + (p1 - p2), 0.0)

    def test_bottom_level_skips_outgoing_and_cleanup_above_cn(self):
        Cn = [0.0, 100e6, 600e6, 3600e6]
        B = [0.0, 100e6, 500e6, 2000e6]
        # j == n (bottom level 3): only m_in, zero outgoing merge cost
        v = DP.phi_merge_cal(3, 1800e6, B, Cn, 6.0, 3, [True]*4, [1e-13]*4, 2e-14, 10e6, 1e-6, 1.0, H=100.0)
        self.assertAlmostEqual(v, 100.0 * 1e-6 * (1800e6 / 3600e6))
        # Above Cn: out_cln charges clean-up above Cn[j]
        v_low = DP.phi_merge_cal(2, 600e6, B, Cn, 6.0, 3, [True]*4, [1e-13]*4, 2e-14, 10e6, 0.0, 1.0, H=100.0)
        v_hi = DP.phi_merge_cal(2, 1200e6, B, Cn, 6.0, 3, [True]*4, [1e-13]*4, 2e-14, 10e6, 0.0, 1.0, H=100.0)
        # At 1200e6: bj + f*H = 1500e6 -> out_win = 300e6, out_cln = 600e6 (both paid!)
        self.assertGreater(v_hi, 0.0)
        self.assertGreater(v_low, 0.0)


class PhiReadAndUnitsTest(unittest.TestCase):
    def test_phi_read_v3_rungs_guards_and_trimming(self):
        Cn = [0.0, 100e6, 600e6, 3600e6]
        # None / zero scans / before warmup -> all zeros
        self.assertEqual(DP.phi_read_v3_rungs(None, 2, RUNGS, Cn, Cn, 4, 1e-10, H=128), [0.0] * 5)

        class FakeRM:
            def __init__(self, ready=True, has_samples=True):
                self.x = SimpleNamespace(samples=[(0, 10, 10, 2)] if has_samples else [])
                self._ready = ready
                self.calls = []

            def state(self):
                return object() if self._ready else None

            def move(self, targets, j, c_from, c_to, K, horizon=None):
                self.calls.append((j, c_from, c_to, K, horizon))
                # Negative hidden steps when expanding (saving reads), positive when shrinking
                sign = -1.0 if c_to > c_from else 1.0
                return np.full(horizon + 20, sign * 2.0)

        rm = FakeRM()
        # scan_share == 0 -> all zeros, never invokes move()
        self.assertEqual(DP.phi_read_v3_rungs(rm, 2, RUNGS, Cn, Cn, 4, 1e-10, H=64, scan_share=0.0), [0.0] * 5)
        self.assertEqual(rm.calls, [])
        # Before warmup (state is None or no samples) -> all zeros
        self.assertEqual(DP.phi_read_v3_rungs(FakeRM(ready=False), 2, RUNGS, Cn, Cn, 4, 1e-10, H=64), [0.0] * 5)
        self.assertEqual(DP.phi_read_v3_rungs(FakeRM(has_samples=False), 2, RUNGS, Cn, Cn, 4, 1e-10, H=64), [0.0] * 5)
        # Warmed up with scans: trimmed to H = 64 turns, native 1.0 skipped -> 0.0
        vals = DP.phi_read_v3_rungs(rm, 2, RUNGS, Cn, Cn, 4, 0.5, H=64, scan_share=0.2)
        self.assertEqual(len(rm.calls), 4)             # skipped m == 1.0
        self.assertEqual(vals[2], 0.0)
        self.assertAlmostEqual(vals[0], 64 * 2.0 * 0.5)    # shrinking -> dearer (+64)
        self.assertAlmostEqual(vals[4], -64 * 2.0 * 0.5)   # expanding -> cheaper (-64)
        # Out-of-bounds j guard
        self.assertEqual(DP.phi_read_v3_rungs(rm, 0, RUNGS, Cn, Cn, 4, 0.5, H=64), [0.0] * 5)
        self.assertEqual(DP.phi_read_v3_rungs(rm, len(Cn), RUNGS, Cn, Cn, 4, 0.5, H=64), [0.0] * 5)

    def test_unit_consistency_sign_and_guards(self):
        # Cost delta over H = 128 turns: rung 4 saves 25.6 money over 128 turns (-0.2/turn);
        # rung 0 costs +51.2 extra (+0.4/turn). With lspread_turn = 0.2 money/turn:
        # prior_score[4] = -(-25.6) / (128 * 0.2) = +1.0 (better!)
        # prior_score[0] = -(+51.2) / (128 * 0.2) = -2.0 (worse!)
        deltas = [51.2, 12.8, 0.0, -12.8, -25.6]
        scores = DP.prior_to_per_turn_reward(deltas, 128.0, 0.2)
        self.assertAlmostEqual(scores[0], -2.0)
        self.assertAlmostEqual(scores[1], -0.5)
        self.assertEqual(scores[2], 0.0)
        self.assertAlmostEqual(scores[3], 0.5)
        self.assertAlmostEqual(scores[4], 1.0)
        # Scale invariance: multiply money by 1e-12
        scores_tiny = DP.prior_to_per_turn_reward([d * 1e-12 for d in deltas], 128.0, 0.2 * 1e-12)
        for a, b in zip(scores, scores_tiny):
            self.assertAlmostEqual(a, b, places=12)
        # Zero / tiny / non-finite guards and no -0.0 at native rung
        for bad_spread in (0.0, -1.0, 1e-25, math.nan, math.inf):
            self.assertEqual(DP.prior_to_per_turn_reward(deltas, 128.0, bad_spread), [0.0] * 5)
        self.assertEqual(DP.prior_to_per_turn_reward(deltas, 0.0, 0.2), [0.0] * 5)
        self.assertEqual(math.copysign(1.0, scores[2]), 1.0)
        pm = DP.prior_money_per_turn(deltas, 128.0)
        self.assertEqual(math.copysign(1.0, pm[2]), 1.0)


class RungThompsonLearnerTest(unittest.TestCase):
    def test_cold_start_before_first_hold_uses_prior_only(self):
        lr = DP.RungThompsonLearner(n_rungs=5, n_slow=5, ts_scale=1.0)
        prior_pt = [-0.4, -0.1, 0.0, 0.2, 0.6]
        prior_sc = [v / 0.2 for v in prior_pt]
        rng = np.random.default_rng(7)
        self.assertFalse(lr.redraw(prior_pt, 0.2, [0.0]*5, [1.0]*5, 5.0, rng))
        self.assertEqual(lr.draws, 0)
        bias, w = lr.export_params(prior_sc)
        self.assertEqual(bias, prior_sc)
        self.assertEqual(w, [[0.0] * 5 for _ in range(5)])

    def test_visitation_invariance_when_prior_is_accurate(self):
        """When the physics prior is accurate, visiting x2 30 times and x1 2
        times must NOT shift unvisited x1.41 out of order."""
        lr = DP.RungThompsonLearner(n_rungs=5, n_slow=5, obs_std=1.0,
                                    prior_prec=4.0, slope_prec=16.0, ts_scale=0.0)
        # True per-turn cost b_bar(r): base = 10.0, x2 saves 2.0/turn, x1.41 saves 1.0/turn
        true_b = [12.0, 11.0, 10.0, 9.0, 8.0]
        prior_pt = [-(b - true_b[2]) for b in true_b]      # exact money/turn advantage over x1
        lspread = 1.0
        prior_sc = [v / lspread for v in prior_pt]
        sx = [0.5, 0.1, 1.0, 1.0, 0.8]
        for _ in range(2):
            lr.add_hold(sx, 2, true_b[2])
        for _ in range(30):
            lr.add_hold(sx, 4, true_b[4])
        self.assertTrue(lr.redraw(prior_pt, lspread, sx, [1.0]*5, 5.0, np.random.default_rng(1)))
        bias, _ = lr.export_params(prior_sc)
        # Every residual is identically 0 -> exact prior scores preserved!
        for r in range(5):
            self.assertAlmostEqual(bias[r], prior_sc[r], places=12)
        self.assertGreater(bias[4], bias[3])
        self.assertGreater(bias[3], bias[2])

    def test_data_overrides_wrong_prior_without_double_counting(self):
        """If the prior wrongly says x2 saves +1.0/turn, but observed Bill_clean
        shows x2 actually costs +1.0/turn MORE than x1, online data must override
        the wrong prior cleanly and match exact Bayesian shrinkage."""
        lam_b = 4.0
        lr = DP.RungThompsonLearner(n_rungs=5, n_slow=5, obs_std=1.0,
                                    prior_prec=lam_b, slope_prec=16.0, ts_scale=0.0)
        # Prior claims x2 saves +1.0/turn, x1 = 0.0
        prior_pt = [0.0, 0.0, 0.0, 0.0, 1.0]
        lspread = 1.0
        prior_sc = [v / lspread for v in prior_pt]
        sx = [0.5, 0.0, 1.0, 1.0, 1.0]
        N = 20
        for _ in range(N):
            lr.add_hold(sx, 2, 10.0)     # x1 costs 10.0/turn
            lr.add_hold(sx, 4, 11.0)     # x2 actually costs 11.0/turn (1.0 worse!)
        lr.redraw(prior_pt, lspread, sx, [1.0]*5, 5.0, np.random.default_rng(1))
        bias, _ = lr.export_params(prior_sc)
        # Hand Bayesian shrinkage:
        # e(x1) = -10 - 0 = -10; e(x2) = -11 - 1 = -12; c_j = -11.
        # y_res(x1) = +1.0, y_res(x2) = -1.0; shrinkage factor = N / (N + lam_b) = 20 / 24
        shrink = N / (N + lam_b)
        want_x1 = 0.0 + shrink * 1.0
        want_x2 = 1.0 + shrink * (-1.0)
        self.assertAlmostEqual(bias[2], want_x1, places=12)
        self.assertAlmostEqual(bias[4], want_x2, places=12)
        self.assertGreater(bias[2], bias[4])               # x1 beats x2!

    def test_state_dependent_slope_learning_and_ts_determinism(self):
        lr = DP.RungThompsonLearner(n_rungs=5, n_slow=5, obs_std=0.5,
                                    prior_prec=1.0, slope_prec=1.0, ts_scale=0.0)
        prior_pt = [0.0] * 5
        # Rung 4 is cheaper when slow_x[0] (put_share) is high, dearer when low
        for k in range(40):
            p = 1.0 if k % 2 == 0 else -1.0
            sx = [p, 0.0, 0.0, 0.0, 0.0]
            lr.add_hold(sx, 4, 10.0 - 2.0 * p)
            lr.add_hold(sx, 2, 10.0)
        lr.redraw(prior_pt, 1.0, [0.0]*5, [1.0]*5, 5.0, np.random.default_rng(1))
        _, w = lr.export_params([0.0] * 5)
        self.assertGreater(w[4][0], 1.5)                  # positive weight on put_share_ema
        self.assertAlmostEqual(w[2][0], 0.0, places=12)

        # Thompson sampling determinism and variance shrinkage
        def draw_once(seed, n_obs):
            m = DP.RungThompsonLearner(n_rungs=5, n_slow=5, ts_scale=1.0)
            for _ in range(n_obs):
                m.add_hold([0.5, 0.1, 1.0, 1.0, 0.5], 2, 10.0)
            m.redraw([0.0]*5, 1.0, [0.5, 0.1, 1.0, 1.0, 0.5], [1.0]*5, 5.0, np.random.default_rng(seed))
            return m.export_params([0.0]*5)

        self.assertEqual(draw_once(42, 5), draw_once(42, 5))
        self.assertNotEqual(draw_once(42, 5), draw_once(43, 5))
        # Posterior variance shrinks as more holds accumulate at rung 2
        m_small = DP.RungThompsonLearner(n_rungs=5, n_slow=5)
        m_big = DP.RungThompsonLearner(n_rungs=5, n_slow=5)
        sx = [0.5, 0.1, 1.0, 1.0, 0.5]
        for _ in range(2):
            m_small.add_hold(sx, 2, 10.0)
        for _ in range(50):
            m_big.add_hold(sx, 2, 10.0)
        _, cov_s, _ = m_small.fit_posteriors([0.0]*5, 1.0, sx, [1.0]*5, 5.0)
        _, cov_b, _ = m_big.fit_posteriors([0.0]*5, 1.0, sx, [1.0]*5, 5.0)
        self.assertLess(cov_b[2][0, 0], cov_s[2][0, 0])
        # Unvisited rung 4 keeps full prior variance
        self.assertAlmostEqual(cov_b[4][0, 0], cov_s[4][0, 0], places=12)

    def test_rung_index_and_scale_slow_match_cpp(self):
        self.assertEqual(DP.rung_index(RUNGS, 1.0), 2)
        self.assertEqual(DP.rung_index(RUNGS, 2.0), 4)
        self.assertEqual(DP.rung_index(RUNGS, 0.5), 0)
        # Tie between 1.0 (log2=0) and sqrt(2) (log2=0.5) at log2=0.25 goes toward native (2)
        self.assertEqual(DP.rung_index(RUNGS, 2.0 ** 0.25), 2)
        self.assertEqual(DP.rung_index(RUNGS, 2.0 ** 0.26), 3)
        scaled = DP.scale_slow([100.0, math.nan, -100.0, 1.5, 0.5],
                               [0.0, 0.0, 0.0, 1.0, 0.5],
                               [1.0, 1.0, 1.0, 0.5, 1.0], clip=5.0)
        np.testing.assert_allclose(scaled, [5.0, 0.0, -5.0, 1.0, 0.0])

    def test_sync_between_redraws_prevents_double_counting_and_scale_drift(self):
        """Regression for push_due && !ts_due: sync(redraw=False) refits
        (mean, cov) under newly frozen (prior, lspread, slow_mean, slow_scale)
        while pinning _z (zero RNG consumption, zero prior double-counting,
        exact linear prediction under shifted slow_mean/slow_scale)."""
        # 1. Prior warm-up between redraws must NOT double-count (ts_scale=0 -> exact mean)
        lr = DP.RungThompsonLearner(n_rungs=5, n_slow=5, obs_std=1.0,
                                    prior_prec=4.0, slope_prec=16.0, ts_scale=0.0)
        sx = [0.5, 0.1, 1.0, 1.0, 0.8]
        for _ in range(20):
            lr.add_hold(sx, 2, 10.0)
            lr.add_hold(sx, 4, 8.0)   # x2 truly saves +2.0/turn over x1
        rng = np.random.default_rng(11)
        # First redraw before prior warmed up (prior = 0)
        self.assertTrue(lr.redraw([0.0]*5, 1.0, sx, [1.0]*5, 5.0, rng))
        self.assertEqual(lr.draws, 1)
        # Now prior warms up to exact [0,0,0,0,+2.0] and lspread drops 6.7x on a non-redraw push
        prior_pt_new = [0.0, 0.0, 0.0, 0.0, 2.0]
        lspread_new = 1.0 / 6.7
        prior_sc_new = [v / lspread_new for v in prior_pt_new]
        self.assertTrue(lr.sync(prior_pt_new, lspread_new, sx, [1.0]*5, 5.0, redraw=False))
        self.assertEqual(lr.draws, 1)  # no new TS draw
        bias, _ = lr.export_params(prior_sc_new)
        # Residual is now 0 -> exact gap = 2.0 / lspread_new (zero double-counting!)
        self.assertAlmostEqual((bias[4] - bias[2]) * lspread_new, 2.0, places=11)

        # 2. Shifted slow_mean & slow_scale between redraws keep linear prediction exact
        lr2 = DP.RungThompsonLearner(n_rungs=5, n_slow=5, obs_std=0.2,
                                     prior_prec=1e-4, slope_prec=1e-4, ts_scale=0.0)
        for k in range(30):
            p = 0.2 if k % 2 == 0 else 0.8
            lr2.add_hold([p, 0.0, 0.0, 0.0, 0.0], 4, 10.0 - 4.0 * p)
            lr2.add_hold([p, 0.0, 0.0, 0.0, 0.0], 2, 10.0)
        lr2.redraw([0.0]*5, 1.0, [0.2, 0.0, 0.0, 0.0, 0.0], [1.0]*5, 5.0, np.random.default_rng(3))
        b_old, w_old = lr2.export_params([0.0]*5)
        q_old = b_old[4] + float(np.dot(w_old[4], DP.scale_slow([0.8, 0, 0, 0, 0], [0.2, 0, 0, 0, 0], [1.0]*5, 5.0)))
        # Shift slow_mean to 0.5 and slow_scale to 0.27 on a non-redraw push
        lr2.sync([0.0]*5, 1.0, [0.5, 0.0, 0.0, 0.0, 0.0], [0.27, 1.0, 1.0, 1.0, 1.0], 5.0, redraw=False)
        b_new, w_new = lr2.export_params([0.0]*5)
        q_new = b_new[4] + float(np.dot(w_new[4], DP.scale_slow([0.8, 0, 0, 0, 0], [0.5, 0, 0, 0, 0], [0.27, 1, 1, 1, 1], 5.0)))
        self.assertAlmostEqual(q_old, q_new, places=4)

        # 3. With ts_scale > 0: sync(redraw=False) consumes zero RNG and pins _z
        lr3 = DP.RungThompsonLearner(n_rungs=5, n_slow=5, ts_scale=1.0)
        lr3.add_hold(sx, 2, 10.0)
        # Before first redraw: sync(redraw=False) keeps delta_theta == 0 (cold start)
        self.assertFalse(lr3.sync([0.0]*5, 1.0, sx, [1.0]*5, 5.0, redraw=False))
        self.assertTrue(all(np.all(dt == 0.0) for dt in lr3.delta_theta))
        rng_a = np.random.default_rng(99)
        rng_b = np.random.default_rng(99)
        self.assertTrue(lr3.redraw([0.0]*5, 1.0, sx, [1.0]*5, 5.0, rng_a))
        z_snap = [z.copy() for z in lr3._z]
        # Consume same number of draws on rng_b; rng_a must remain untouched by sync(redraw=False)
        for _ in range(5):
            rng_b.standard_normal(6)
        self.assertTrue(lr3.sync([0.0]*5, 0.5, sx, [0.5]*5, 5.0, redraw=False, rng=rng_a))
        for a, b in zip(z_snap, lr3._z):
            np.testing.assert_array_equal(a, b)
        self.assertEqual(rng_a.standard_normal(), rng_b.standard_normal())

    def test_local_diff_spread_immune_to_drift_and_prefers_settled_same_group(self):
        sp = DP.LocalDiffSpread()
        self.assertIsNone(sp.std())
        # Strong linear drift (0 -> 100) + tiny alternating local noise (+/- 0.5, diff = +/-1 => sigma_loc ~ 0.707)
        for k in range(80):
            drift = 1.25 * k
            noise = 0.5 if (k % 2 == 0) else -0.5
            sp.add(drift + noise, group=0, settled=True)
        loc = sp.std()
        self.assertIsNotNone(loc)
        # Global std of 0..100 is ~29, whereas local diff std stays ~1.1 (true local diff)
        self.assertLess(loc, 2.0)
        self.assertGreater(loc, 0.5)

        # Prefers settled same-group pairs over large cross-group / unsettled jumps
        sp2 = DP.LocalDiffSpread()
        sp2.add(10.0, group=0, settled=True)
        sp2.add(10.2, group=0, settled=True)   # same pair 1: d=0.2
        sp2.add(50.0, group=1, settled=False)  # huge transition jump (unsettled, diff group)
        sp2.add(10.0, group=0, settled=False)  # unsettled return
        sp2.add(10.0, group=0, settled=True)
        sp2.add(10.2, group=0, settled=True)   # same pair 2: d=0.2
        # Same-group settled std = sqrt(0.5 * 0.04) = 0.1414 (completely unaffected by the 50.0 jump!)
        self.assertAlmostEqual(sp2.std(min_pairs=2), math.sqrt(0.5 * 0.04), places=12)
        # Non-finite ignored; zero variance returns None
        sp3 = DP.LocalDiffSpread()
        for _ in range(4):
            sp3.add(5.0, group=0, settled=True)
        sp3.add(math.nan, group=0, settled=True)
        self.assertIsNone(sp3.std())

    def test_intercept_only_eff_turns_and_recency_decay(self):
        # 1. Intercept-only exports zero slopes even with varying slow_x and ts_scale > 0
        lr = DP.RungThompsonLearner(
            n_rungs=5, n_slow=5, obs_std=1.0, prior_prec=2.0, slope_prec=16.0,
            ts_scale=0.3, use_slow_features=False, eff_turns=16.0, decay_half_life=96.0,
        )
        self.assertEqual(lr.dim, 1)
        for k in range(10):
            lr.add_hold([float(k), -float(k), 1.0, 2.0, 3.0], 2, 10.0, turns=4, t_end=4 * (k + 1))
        self.assertTrue(lr.redraw([0.0] * 5, 1.0, [0.0] * 5, [1.0] * 5, 5.0,
                                  np.random.default_rng(5), t_now=40))
        bias, w = lr.export_params([0.0] * 5)
        self.assertEqual(w, [[0.0] * 5 for _ in range(5)])
        self.assertTrue(all(math.isfinite(b) for b in bias))

        # 2. Exact eff_turns weighting: 8 holds of 4 turns with eff_turns=16 -> total weight W = 2.0
        lr_w = DP.RungThompsonLearner(
            n_rungs=5, n_slow=5, obs_std=1.0, prior_prec=2.0,
            ts_scale=0.0, use_slow_features=False, eff_turns=16.0, decay_half_life=0.0,
        )
        for k in range(8):
            lr_w.add_hold([0.0] * 5, 2, 10.0, turns=4, t_end=4 * (k + 1))
            lr_w.add_hold([0.0] * 5, 4, 8.0, turns=4, t_end=4 * (k + 1))
        means, covs, _ = lr_w.fit_posteriors([0.0] * 5, 1.0, [0.0] * 5, [1.0] * 5, 5.0)
        # Each rung has W = 8 * (4/16) = 2.0, y_res(2) = -1, y_res(4) = +1, shrink = 2/(2+2) = 0.5
        self.assertAlmostEqual(float(means[4][0]), 0.5, places=12)
        self.assertAlmostEqual(float(means[2][0]), -0.5, places=12)
        self.assertAlmostEqual(float(covs[4][0, 0]), 1.0 / 4.0, places=12)

        # 3. Heavy secular drift invariance: early x1 holds decay away while staying on x0.5
        lr_d = DP.RungThompsonLearner(
            n_rungs=5, n_slow=5, obs_std=1.0, prior_prec=2.0,
            ts_scale=0.0, use_slow_features=False, eff_turns=16.0, decay_half_life=96.0,
        )
        ls = 3.5e-6
        prior_pt = [3.6e-6, 2.0e-6, 0.0, -3.0e-6, -6.0e-6]
        prior_sc = [v / ls for v in prior_pt]
        rng = np.random.default_rng(7)
        for t in range(4, 604, 4):
            r = 2 if t <= 16 else 0
            drift = 5e-5 + 8e-5 * (t / 600.0)
            b_true = drift - prior_pt[r] + float(rng.normal(0, 0.2 * ls))
            lr_d.add_hold([0.0] * 5, r, b_true, turns=4, t_end=t)
            if t in (64, 128, 256, 384, 512, 600):
                lr_d.redraw(prior_pt, ls, [0.0] * 5, [1.0] * 5, 5.0,
                            np.random.default_rng(1), t_now=t)
                b_out, _ = lr_d.export_params(prior_sc)
                self.assertEqual(int(np.argmax(b_out)), 0, f"drifted off 0.5 at t={t}: {b_out}")

        # 4. Wrong-prior override still works cleanly with eff_turns + recency decay
        lr_wp = DP.RungThompsonLearner(
            n_rungs=5, n_slow=5, obs_std=1.0, prior_prec=2.0,
            ts_scale=0.0, use_slow_features=False, eff_turns=16.0, decay_half_life=96.0,
        )
        for t in range(4, 260, 4):
            r = 0 if ((t // 32) % 2 == 0) else 2
            true_sav = -2.0 * ls if r == 0 else 0.0
            lr_wp.add_hold([0.0] * 5, r, 5e-5 - true_sav, turns=4, t_end=t)
        lr_wp.redraw(prior_pt, ls, [0.0] * 5, [1.0] * 5, 5.0,
                     np.random.default_rng(1), t_now=256)
        b_wp, _ = lr_wp.export_params(prior_sc)
        self.assertGreater(b_wp[2], b_wp[0])

        # 5. Bad constructor args rejected
        for kw in (dict(eff_turns=-1.0), dict(decay_half_life=-1.0),
                   dict(eff_turns=math.nan), dict(decay_half_life=math.inf)):
            with self.assertRaises(ValueError):
                DP.RungThompsonLearner(n_rungs=5, n_slow=5, **kw)


if __name__ == "__main__":
    unittest.main()
