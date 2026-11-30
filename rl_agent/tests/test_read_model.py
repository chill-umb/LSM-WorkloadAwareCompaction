"""The read model (learner/read_model.py): its laws on small trees whose answers follow from the module's text."""
import math
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from learner import read_model as RM  # noqa: E402

REC = 1000.0


def bundle(levels=(0.1, 0.3, 0.6), ranges=2, cpr=(2, 1), N=1000, hist=None, keypos=(1, 0), pi=(0.8, 0.2), L=10.0,
           layout=None):
    """A tree of `ranges` key ranges of N keys; hist: keys per range by draw multiplicity (default all c = 1);
    levels: the loaded share of every cell's keys in L1, L2, .. (layout None)."""
    hist = list(hist) if hist is not None else [0, N]
    ncell = sum(cpr)
    if layout is None:
        layout = np.zeros((RM.NL, ncell))
        by_key = sorted(range(ranges), key=lambda r: keypos[r])
        cells = [r for r in by_key for _ in range(cpr[r])]
        for c, r in enumerate(cells):
            for i, f in enumerate(levels, start=1):
                layout[i, c] = f * REC * N / cpr[r]
        layout = layout.tolist()
    return {"heat": {"N": N, "pi": list(pi), "hist": hist, "mean_scan_len": L, "put_ratio": 0.5},
            "keypos": list(keypos), "cpr": list(cpr), "layout": layout, "rec": REC}


class TreeLawsTest(unittest.TestCase):
    def test_the_loaded_tree_has_its_layout_and_no_stale_copy(self):
        tr = RM.Tree(bundle())
        B = tr.sizes()
        for i, f in enumerate((0.1, 0.3, 0.6), start=1):
            self.assertAlmostEqual(B[i], f * REC * 2000, delta=1e-6 * REC * 2000)
        self.assertEqual(B[0], 0.0)
        self.assertAlmostEqual(tr.hidden(100.0), 0.0, delta=1e-9)

    def test_one_flush_makes_exactly_the_written_keys_stale(self):
        tr = RM.Tree(bundle())
        w = 300.0
        tr.flush(w)                  # one L0 file of w run puts; every key still has its loaded copy below
        lam = np.array([0.8, 0.2]) / 1000.0
        want = sum(1000 * (1 - math.exp(-l * w)) * 100.0 * 10.0 * p / 1000 for l, p in zip(lam, (0.8, 0.2)))
        self.assertAlmostEqual(tr.hidden(100.0), want, delta=1e-6 * want)
        # the L0 file holds the keys written at least once
        self.assertAlmostEqual(tr.sizes()[0], REC * sum(1000 * (1 - math.exp(-l * w)) for l in lam), delta=1e-6)

    def test_merging_into_l1_drops_the_copies_l1_holds(self):
        # every key of the cell loaded in L1 (share 1): a run copy merged into L1 replaces it there
        tr = RM.Tree(bundle(levels=(1.0,)))
        tr.flush(400.0)
        h0 = tr.hidden(100.0)
        self.assertGreater(h0, 0)
        tr.l0_merge(1)
        self.assertAlmostEqual(tr.hidden(100.0), 0.0, delta=1e-6 * h0)
        self.assertAlmostEqual(tr.level_bytes(1), REC * 2000, delta=1e-6 * REC * 2000)

    def test_a_push_moves_whole_cells_and_ties_go_to_the_smaller_key(self):
        # range 0 (heat rank 0) sits at key position 1, range 1 at 0: key order = [range 1's cell, range 0's 2 cells]
        tr = RM.Tree(bundle(levels=(0.5, 0.0, 0.5), cpr=(2, 1)))
        self.assertEqual(list(tr.rng), [1, 0, 0])
        k1 = tr.keys[1].copy()
        tr.push(1, 1.0)              # L2 empty everywhere: every ratio 0, the first cell in key order goes
        self.assertEqual(tr.keys[1][0], 0.0)
        self.assertAlmostEqual(tr.keys[2][0], k1[0])
        np.testing.assert_allclose(tr.keys[1][1:], k1[1:])
        self.assertLess(tr.carry[1], 0)          # the cell held more than asked: the overshoot is carried
        self.assertAlmostEqual(sum(tr.sizes()), REC * 2000, delta=1e-6 * REC * 2000)

    def test_copy_is_independent(self):
        tr = RM.Tree(bundle())
        t2 = tr.copy()
        t2.flush(100.0)
        t2.push(1, 1e9)
        self.assertEqual(tr.l0, [])
        self.assertAlmostEqual(tr.hidden(10.0), 0.0, delta=1e-9)

    def test_bad_bundles_are_refused(self):
        b = bundle()
        b["cpr"] = [1]
        with self.assertRaises(ValueError):
            RM.Tree(b)
        b = bundle()
        b["layout"] = [[0.0] * 3] * 5
        with self.assertRaises(ValueError):
            RM.Tree(b)


class ForecastTest(unittest.TestCase):
    def model(self, turns=40):
        rm = RM.ReadModel(bundle(levels=(0.05, 0.15, 0.8), hist=[100, 600, 200, 100]), run_turns=turns, every=1)
        # ten real turns: 100 puts each, a flush every 150 puts, L0 merges at 2 files, pushes of 20 keys' bytes
        op = 0
        for t in range(10):
            ev = []
            for _ in range(2):
                op += 100
                ev.append(("flush", op))
            ev.append(("l0", op, 2))
            ev.append(("push", op, 1, 20 * REC))
            rm.turn(t, ev, op, 5.0)
        return rm

    def test_the_curve_covers_the_rest_of_the_run_and_hold_minus_hold_is_zero(self):
        rm = self.model()
        tg = [0.0, 60 * REC, 300 * REC, 1500 * REC] + [0.0] * 9
        d = rm.move(tg, 2, tg[2], tg[2], 2)
        self.assertEqual(len(d), 40 - 1 - 9)
        np.testing.assert_allclose(d, 0.0, atol=1e-9)
        c = rm.curve(tg, 2)
        self.assertEqual(len(c), 30)
        self.assertTrue(np.all(np.isfinite(c)) and np.all(c >= -1e-9))

    def test_the_forecast_leaves_the_tree_alone_and_is_repeatable(self):
        rm = self.model()
        tg = [0.0, 60 * REC, 300 * REC, 1500 * REC] + [0.0] * 9
        E, keys, l0 = rm.tree.E.copy(), rm.tree.keys.copy(), list(rm.tree.l0)
        a = rm.move(tg, 2, tg[2], 2 * tg[2], 2)
        rm.hold_cache = None
        b = rm.move(tg, 2, tg[2], 2 * tg[2], 2)
        np.testing.assert_allclose(a, b)
        np.testing.assert_array_equal(rm.tree.E, E)
        np.testing.assert_array_equal(rm.tree.keys, keys)
        self.assertEqual(rm.tree.l0, l0)

    def test_no_scans_or_no_turns_left_books_nothing(self):
        rm = RM.ReadModel(bundle(), run_turns=20)
        rm.turn(0, [("flush", 300)], 300, 0.0)
        tg = [0.0, 100 * REC, 300 * REC, 900 * REC] + [0.0] * 9
        np.testing.assert_array_equal(rm.move(tg, 1, tg[1], 2 * tg[1], 4), np.zeros(19))
        rm = RM.ReadModel(bundle(), run_turns=1)
        rm.turn(0, [("flush", 300)], 300, 5.0)
        self.assertEqual(len(rm.move(tg, 1, tg[1], 2 * tg[1], 4)), 0)

    def test_a_raised_level_keeps_more_copies_once_the_tree_is_full_of_run_writes(self):
        # long run over a small key space: every level holds run writes; a raised L1 holds more stale copies
        rm = RM.ReadModel(bundle(levels=(0.1, 0.9), hist=[0, 1000], N=1000), run_turns=400, every=1)
        op = 0
        tg = [0.0, 150 * REC, 2000 * REC] + [0.0] * 10
        for t in range(200):
            ev = []
            op += 200
            ev.append(("flush", op))
            rm.turn(t, ev, op, 5.0)
            RM.sim_turn(rm.tree, tg, 1, 0.0, 1e18, 20 * REC)      # keep the real tree at its targets
        d = rm.move(tg, 1, tg[1], 2 * tg[1], 1)
        self.assertGreater(float(d[-50:].mean()), 0.0)


if __name__ == "__main__":
    unittest.main()
