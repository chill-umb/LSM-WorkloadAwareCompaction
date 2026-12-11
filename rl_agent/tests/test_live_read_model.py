"""The live read model's inputs from the host log alone (schema 4, 2026-11-29): rl_agent/learner/live_read_model.py."""
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from rl_agent.learner import live_read_model as lrm


def f(level, number, nbytes, records, s0, s1, k0, k1):
    return [level, number, nbytes, records, s0, s1, k0, k1]


SEED = [f(1, 10, 1000, 10, 1, 50, 0, 499), f(1, 11, 1000, 10, 51, 90, 500, 999),
        f(2, 20, 4000, 0, 1, 40, 0, 999)]          # records 0: stats not loaded


def log():
    return [
        {"type": "header", "schema": 4, "scan_stride": 16, "num_levels": 7},
        {"type": "job_end", "job": 1, "op": 0, "ok": 1, "trivial": 0, "start_level": 1, "output_level": 2,
         "in": [[1, 5]], "out": [f(2, 6, 1, 1, 1, 1, 0, 0)], "rin": 1, "rout": 1},      # before the seed
        {"type": "stamp", "name": "settle", "op": 0, "h": 6000, "tree": SEED},
        # a job installed before the stamp whose record came after it: inputs gone, outputs there
        {"type": "job_end", "job": 2, "op": 1, "ok": 1, "trivial": 0, "start_level": 1, "output_level": 2,
         "in": [[1, 7]], "out": [f(2, 20, 4000, 0, 1, 40, 0, 999)], "rin": 5, "rout": 5},
        {"type": "flush_end", "job": 3, "op": 100, "files": 1, "out": [f(0, 30, 520, 5, 101, 110, 100, 600)]},
        {"type": "scans", "op": 100, "stride": 16, "dropped": 2, "s": [[0, 249, 30, 4], [500, 499, 0, 0]]},
        {"type": "job_end", "job": 4, "op": 200, "ok": 1, "trivial": 0, "start_level": 0, "output_level": 1,
         "in": [[0, 30], [1, 10], [1, 11]],
         "out": [f(1, 31, 1050, 10, 1, 110, 0, 499), f(1, 32, 1040, 10, 51, 110, 500, 999)],
         "rin": 25, "rout": 20},
        {"type": "job_end", "job": 5, "op": 210, "ok": 1, "trivial": 1, "start_level": 1, "output_level": 2,
         "in": [[1, 32]], "out": [f(2, 32, 1040, 10, 51, 110, 500, 999)], "rin": 0, "rout": 0},
        {"type": "job_end", "job": 6, "op": 220, "ok": 0, "trivial": 0, "start_level": 1, "output_level": 2,
         "in": [[1, 31]], "out": [], "rin": 0, "rout": 0},                               # failed: no change
    ]


def inputs(records):
    x = lrm.LiveInputs()
    for r in records:
        x.add(r)
    return x


class LiveInputsTest(unittest.TestCase):
    def setUp(self):
        self.x = inputs(log())

    def test_the_tree_is_the_seed_with_every_edit_applied(self):
        self.assertTrue(self.x.usable)
        self.assertEqual(self.x.seed_op, 0)
        self.assertEqual({n: (v.level, v.bytes) for n, v in self.x.tree.items()},
                         {20: (2, 4000), 31: (1, 1050), 32: (2, 1040)})
        self.assertEqual([e.kind for e in self.x.edits], ["flush", "merge", "move"])
        merge = self.x.edits[1]
        self.assertEqual((merge.op, merge.src, merge.dst, merge.rin, merge.rout), (200, 0, 1, 25, 20))
        self.assertEqual(merge.remove, [(0, 30), (1, 10), (1, 11)])
        self.assertEqual(self.x.faults, {})

    def test_a_job_that_raced_the_seed_stamp_is_skipped(self):
        self.assertEqual(self.x.raced, 1)
        self.assertNotIn(2, [e.job for e in self.x.edits])

    def test_a_merge_whose_inputs_are_partly_gone_is_a_fault(self):
        records = log()
        records[6]["in"].append([1, 99])
        self.assertEqual(inputs(records).faults["merge input not in the tree"], 1)

    def test_derived_inputs(self):
        self.assertEqual(self.x.load_seq(), 100)                 # first flush s0 101, less one
        self.assertEqual([v.number for v in self.x.written()], [30, 31, 32])
        self.assertAlmostEqual(self.x.record_bytes(), (520 + 1050 + 1040) / 25)
        self.assertEqual(inputs(log()[:3]).load_seq(), 90)        # before any flush: the seed's largest
        self.assertAlmostEqual(inputs(log()[:3]).record_bytes(), 100.0)

    def test_layout_spreads_each_seed_file_over_its_cells(self):
        lay = self.x.layout(4)
        np.testing.assert_allclose(lay["edges"], [0, 250, 500, 750, 1000])
        np.testing.assert_allclose(lay["Bc"][1], [500, 500, 500, 500])
        np.testing.assert_allclose(lay["Bc"][2], [1000] * 4)
        rec = self.x.record_bytes()
        np.testing.assert_allclose(lay["nkeys"], 5 + 4000 / rec / 4)   # 10 records per 2 cells + L2 by bytes
        self.assertEqual(lay["Bc"].shape, (7, 4))
        self.assertAlmostEqual(lay["Bc"].sum(), 6000)

    def test_scans(self):
        self.assertEqual((self.x.scan_stride, len(self.x.samples), self.x.dropped), (16, 2, 2))
        cover = self.x.scan_cover(np.array([0.0, 250, 500, 750, 1000]))
        # [0, 249] covers cell 0; a scan that returned nothing covers its start key only
        np.testing.assert_allclose(cover, [16, 0, 16 / 250, 0])

    def test_manifest_view(self):
        edits, lf = self.x.manifest_view()
        self.assertEqual(len(edits), 4)                           # the seed, then the three edits
        self.assertEqual(edits[0][1][0], (1, 10, 1000, 0, 499, 1, 50))
        self.assertEqual(edits[2][2], [(0, 30), (1, 10), (1, 11)])
        self.assertEqual(sorted(lf), [30, 31, 32])               # a trivial move writes no file
        self.assertEqual(lf[31], (200, 10, 1050, 1, 110, 4))

    def test_an_older_log_gives_no_live_inputs(self):
        records = log()
        records[0]["schema"] = 3
        self.assertFalse(inputs(records).usable)

    def test_read_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "host_log.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in log()))
            self.assertEqual(lrm.read(path).tree.keys(), self.x.tree.keys())


class ReplayFitTest(unittest.TestCase):
    """Layer 2: the bands followed through the edits and the write-heat fit (diag realtree, fix 1)."""

    def setUp(self):
        self.x = inputs(log())

    def test_created_files_include_pre_seed_jobs_but_not_moves(self):
        self.assertEqual(self.x.created, {6, 20, 30, 31, 32})   # 20: the job that raced the seed wrote it

    def test_rows_and_bands(self):
        rows, state = lrm.replay(self.x, n_fine=8, n_coarse=4)
        # the flush file, the L0 merge's two L1 files, and file 32 again where the move carried it (run-created)
        self.assertEqual(len(rows), 4)
        self.assertEqual(state["y1"], 10.0)                    # newest merged L0 write: seq 110 = 10 run puts
        self.assertEqual(state["load_seq"], 100)
        # the move of file 32 (keys 500-999) out of L1 brought L1's band edge there up to L1's young edge
        np.testing.assert_allclose(state["E"][1][4:], 10.0)
        self.assertTrue(np.all(state["E"][1][:4] < 0))
        ids, agg, y, weight = rows[0]
        self.assertTrue(set(ids) <= {0, 1, 2, 3})
        self.assertAlmostEqual(y, 1 - 5 / (self.x.layout(8)["nkeys"] * lrm.cell_overlap(100, 600, np.linspace(0, 1000, 9))).sum())
        self.assertEqual(lrm.replay(self.x, stop_op=150, n_fine=8, n_coarse=4)[0].__len__(), 1)

    def test_summing_into_coarse_stretches_keeps_the_model(self):
        coarse = np.array([0, 0, 1, 1])
        share = np.array([0.1, 0.2, 0.3, 0.4])
        C = np.arange(4 * len(lrm.GRID), dtype=float).reshape(4, -1)
        ids, agg, _y, _w = lrm._row(np.arange(4), share, C, 0.5, 1.0, coarse)
        a = np.random.default_rng(1).random((2, len(lrm.GRID)))
        self.assertAlmostEqual((agg * a[ids]).sum(), (share[:, None] * C * a[coarse]).sum())

    def test_the_fit_explains_rows_made_from_known_rates(self):
        true = np.zeros(len(lrm.GRID))
        true[0], true[5] = 0.6, 0.4                          # 60% never rewritten, 40% at rate GRID[5]
        rows = []
        for w in (1e3, 1e4, 3e4, 1e5, 3e5, 1e6):
            C = np.exp(-lrm.GRID * w)[None, :]
            rows.append((np.array([0]), C, float(C[0] @ true), 1.0))
        a, rms, n = lrm.fit(rows, n_coarse=1, iters=4000)
        self.assertEqual(n, 6)
        self.assertLess(rms, 1e-3)
        self.assertAlmostEqual(a.sum(), 1.0)
        for w in (5e3, 5e5):
            self.assertAlmostEqual(float(np.exp(-lrm.GRID * w) @ a[0]), float(np.exp(-lrm.GRID * w) @ true), places=2)

    def test_no_rows_means_nothing_rewritten(self):
        a, rms, n = lrm.fit([], n_coarse=3)
        self.assertEqual((n, rms), (0, None))
        np.testing.assert_allclose(a[:, 0], 1.0)


class SpanAndReplayStepsTest(unittest.TestCase):
    def test_span_cover_is_the_per_sample_overlap_sum(self):
        rng = np.random.default_rng(3)
        edges = np.linspace(100.0, 1100.0, 11)
        starts = rng.integers(0, 1200, 300)
        samples = [(int(a), int(a + rng.integers(-5, 400)), 0, 0) for a in starts]
        samples += [(100, 100, 1, 0), (1099, 2000, 1, 0), (0, 50, 1, 0), (1100, 1200, 0, 0), (150, 249, 100, 0)]
        loop = sum(lrm.cell_overlap(a, max(a, b), edges) for a, b, _r, _h in samples)
        np.testing.assert_allclose(lrm.span_cover(samples, edges), loop, rtol=0, atol=1e-12)
        np.testing.assert_allclose(lrm.span_cover([], edges), 0.0)

    def test_scan_heat_is_each_cells_mean_share_per_scan(self):
        x = inputs(log())
        edges = np.array([0.0, 250, 500, 750, 1000])
        np.testing.assert_allclose(x.scan_heat(edges), [0.5, 0, 0.5 / 250, 0])
        np.testing.assert_allclose(inputs(log()[:3]).scan_heat(edges), 0.0)

    def test_the_replay_in_steps_is_the_whole_replay(self):
        x = inputs(log())
        rows, state = lrm.replay(x, n_fine=8, n_coarse=4)
        rp = lrm.Replay(x, n_fine=8, n_coarse=4)
        for stop in (0, 150, 205, None, None):
            rp.advance(stop)
        self.assertEqual(rp.done, len(x.edits))
        self.assertEqual(len(rp.rows), len(rows))
        for a, b in zip(rp.rows, rows):
            np.testing.assert_array_equal(a[0], b[0])
            np.testing.assert_array_equal(a[1], b[1])
            self.assertEqual(a[2:], b[2:])
        np.testing.assert_array_equal(rp.state()["E"], state["E"])
        self.assertEqual((rp.state()["y1"], rp.state()["l0"]), (state["y1"], state["l0"]))


def small_tree(seed=5, ncell=8, levels=5):
    """A LiveTree on ncell stretches (2 coarse), random heat and keys, bands from a made-up layout, two L0 files."""
    rng = np.random.default_rng(seed)
    a = rng.random((2, len(lrm.GRID)))
    a /= a.sum(axis=1, keepdims=True)
    nkeys = rng.uniform(800, 1200, ncell)
    E = np.zeros((levels, ncell))
    E[1] = rng.uniform(100, 400, ncell)
    E[2] = np.minimum(E[1], rng.uniform(-0.2, 50, ncell))
    E[3] = np.minimum(E[2], rng.uniform(-0.6, -0.2, ncell))
    E[4] = -1.0
    state = {"E": E, "y1": 500.0, "l0": [(700.0, 900.0), (500.0, 700.0)],
             "coarse": np.repeat([0, 1], ncell // 2)}
    Sc = rng.uniform(0, 0.02, ncell)
    return lrm.LiveTree(a, nkeys, state, Sc, 1000.0, 950.0)


class LiveTreeTest(unittest.TestCase):
    """Layer 3: the band tree (diag liveheat.TreeLive with the file pick, on rangesim2.Tree2)."""

    def test_the_start(self):
        tr = small_tree()
        self.assertEqual((tr.tm, tr.now, tr.y1, len(tr.l0)), (900.0, 950.0, 500.0, 2))
        np.testing.assert_allclose(tr.n.sum(axis=1), tr.nsum)
        for i in range(1, tr.levels):
            np.testing.assert_array_equal(tr.keys[i], tr.U(tr.E[i], tr.top(i)))
        self.assertAlmostEqual(tr.level_bytes(2), 1000.0 * tr.keys[2].sum())

    def test_the_kept_key_counts_follow_every_move(self):
        tr = small_tree()
        tr.flush(1000.0)
        tr.l0_merge(2)
        for i in (1, 2, 1, 3, 2):
            tr.push_file(i, 1.5e6)
        for i in range(1, tr.levels):
            np.testing.assert_allclose(tr.keys[i], tr.U(tr.E[i], tr.top(i)), rtol=1e-13, atol=0)

    def test_hidden_steps_are_the_diag_sum_over_classes(self):
        tr = small_tree()
        tr.push_file(2, 1.0e6)
        bands = [(np.full(tr.ncell, tr.tm), np.full(tr.ncell, tr.now))]
        bands += [(np.full(tr.ncell, lo), np.full(tr.ncell, hi)) for lo, hi in tr.l0]
        bands += [(tr.E[i], tr.top(i)) for i in range(1, tr.levels)]
        copies = np.zeros_like(tr.n)
        for lo, hi in bands:
            w, phi = lrm.split(lo, hi)
            copies += 1.0 - (1.0 - phi[:, None]) * np.exp(-lrm.GRID[None, :] * w[:, None])
        want = float(np.sum(tr.n * (37.0 * tr.Sc)[:, None] * (copies - 1.0)))
        self.assertAlmostEqual(tr.hidden(37.0), want, delta=1e-9 * abs(want))

    def test_a_flush_and_an_l0_merge(self):
        tr = small_tree()
        tr.flush(1000.0)
        self.assertEqual((tr.l0[0], tr.tm), ((900.0, 1000.0), 1000.0))
        tr.l0_merge(2)                       # the two oldest: windows up to 900
        self.assertEqual((tr.y1, tr.l0), (900.0, [(900.0, 1000.0)]))
        np.testing.assert_array_equal(tr.keys[1], tr.U(tr.E[1], np.full(tr.ncell, 900.0)))

    def test_a_job_moves_the_contiguous_file_of_least_overlap(self):
        tr = small_tree(ncell=8)
        tr.E[1] = 0.0                        # L1 = [0, y1] everywhere: equal bytes per stretch
        tr.E[2] = np.where(np.arange(8) < 4, -0.5, -0.1)    # more below in the left half
        tr.keys[1] = tr.U(tr.E[1], tr.top(1))
        tr.keys[2] = tr.U(tr.E[2], tr.top(2))
        tr.keys[3] = tr.U(tr.E[3], tr.top(3))
        per = tr.keys[1] * tr.rec
        before = tr.level_bytes(1)
        sel = tr.push_file(1, 2.0 * per.mean())  # files of about two stretches
        moved = np.nonzero(sel)[0]
        self.assertEqual(len(moved), 2)
        self.assertEqual(moved[1] - moved[0], 1)            # contiguous
        self.assertGreaterEqual(moved[0], 4)                # from the right half (less below)
        joined = tr.U(tr.E[2, moved], tr.E[1, moved], moved)    # L2's band now reaches up to y1
        np.testing.assert_array_equal(tr.E[1, moved], 500.0)
        np.testing.assert_array_equal(tr.keys[1, moved], 0.0)
        np.testing.assert_allclose(tr.keys[2, moved], joined, rtol=1e-13)
        self.assertLess(tr.level_bytes(1), before)

    def test_a_job_on_an_empty_level_does_nothing(self):
        tr = small_tree()
        tr.E[2] = tr.E[1]
        tr.keys[2] = 0.0
        E = tr.E.copy()
        self.assertIsNone(tr.push_file(2, 1.0e6))
        np.testing.assert_array_equal(tr.E, E)

    def test_one_turn_runs_rocksdbs_loop(self):
        tr = small_tree()
        targets = [0.0, 0.5 * tr.level_bytes(1), 0.0, 0.0, 0.0]
        lrm.sim_turn(tr, targets, 2, puts=300.0, flush_puts=100.0, quantum=0.3e6)
        self.assertEqual(tr.now, 1250.0)
        self.assertEqual(tr.tm, 1200.0)          # flushes at 1000, 1100, 1200 (the memtable began at 900)
        self.assertLess(len(tr.l0), 2)           # L0 merged whenever it reached K = 2 files
        self.assertLessEqual(tr.level_bytes(1), targets[1])      # L1 pushed down to its target

    def test_the_forecast_leaves_the_tree_alone(self):
        tr = small_tree()
        E, keys, l0 = tr.E.copy(), tr.keys.copy(), list(tr.l0)
        h = lrm.forecast(tr, [0.0, 1e6, 3e6, 9e6, 0.0], 4, 5, 300.0, 100.0, 0.3e6, 10.0)
        self.assertEqual(h.shape, (5,))
        self.assertTrue(np.all(np.isfinite(h)) and np.all(h >= 0))
        np.testing.assert_array_equal(tr.E, E)
        np.testing.assert_array_equal(tr.keys, keys)
        self.assertEqual(tr.l0, l0)


class LiveReadModelTest(unittest.TestCase):
    def setUp(self):
        self.m = lrm.LiveReadModel(10, n_fine=8, n_coarse=4, iters=400, warm_iters=50)

    def test_nothing_is_forecast_before_the_run_has_flushed(self):
        self.m.turn(0, log()[:3], 0, 50, 5.0)
        self.assertIsNone(self.m.state())
        np.testing.assert_array_equal(self.m.curve([0.0] * 7, 4), np.zeros(9))
        np.testing.assert_array_equal(self.m.move([0.0, 5000.0] + [0.0] * 5, 1, 5000.0, 10000.0, 4), np.zeros(9))

    def test_the_model_builds_its_tree_and_paces_from_the_log(self):
        recs = log()
        self.m.turn(0, recs[:3], 0, 50, 5.0)
        more = recs[3:] + [{"type": "h", "op": 200, "kw": 20},
                           {"type": "job_end", "job": 7, "op": 230, "ok": 1, "trivial": 1, "start_level": 2,
                            "output_level": 3, "s": 1040, "in": [[2, 32]], "out": [f(3, 32, 1040, 10, 51, 110, 500, 999)]}]
        self.m.turn(1, more, 50, 250, 6.0)
        self.assertEqual((self.m.t, self.m.horizon(), self.m.op1), (1, 8, 250))
        self.assertAlmostEqual(self.m.put_ratio(), 0.1)
        self.assertEqual(self.m.flush_w, [10.0])                 # seq 101..110
        self.assertEqual(self.m.quantum(), 1040.0)               # the one job out of a level >= 1 with bytes
        tree = self.m.state()
        self.assertIsNotNone(tree)
        self.assertIs(self.m.state(), tree)                      # built once a turn
        self.assertEqual(tree.now, 20 + 50 * 0.1)                # keys written at op 200, then 50 ops at 0.1
        self.assertGreater(self.m.fitted, 0)
        targets = [0.0, 3000.0, 3000.0, 3000.0, 0.0, 0.0, 0.0]
        d = self.m.move(targets, 1, 3000.0, 6000.0, 4)
        self.assertEqual(d.shape, (8,))
        self.assertTrue(np.all(np.isfinite(d)))
        self.assertIsNotNone(self.m.hold_cache)
        np.testing.assert_array_equal(self.m.move(targets, 1, 3000.0, 3000.0, 4), np.zeros(8))
        self.m.turn(2, [], 250, 450, 6.0)
        self.assertIsNone(self.m.hold_cache)                     # a new turn forgets the last one's curves


if __name__ == "__main__":
    unittest.main()


class ClosedFormV3Test(unittest.TestCase):
    """cf3_level's push rule on hand-made stretches, and cf3_forecast / LiveReadModel(closed=...) on live trees."""

    def setUp(self):
        self.n = np.zeros((4, len(lrm.GRID)))
        self.n[:, 5] = 100.0                                   # 4 stretches of 100 keys, one write rate
        self.nC = self.n.sum(axis=1)
        self.tb = lrm._cf3_tables(self.n, 50.0)
        self.tq = np.array([1e6])

    def level(self, A, below, c, h=None, cap=None, rho=1.0):
        A, below = np.array([A], float), np.array([below], float)
        h = np.zeros_like(A) if h is None else np.array([h], float)
        cap = np.full(A.shape, 1e9) if cap is None else np.array([cap], float)
        return lrm.cf3_level(A, below, c, self.tb, "b", self.tq, rho, h, self.nC, cap)

    def test_a_level_under_its_target_pushes_nothing(self):
        x, nu, q, W = self.level([10, 20, 30, 40], [50] * 4, 101.0, h=[1.0] * 4)
        np.testing.assert_array_equal(x[0], [10, 20, 30, 40])
        np.testing.assert_array_equal(nu[0], np.zeros(4))
        self.assertTrue(np.all(np.isinf(W)))

    def test_over_an_empty_level_below_the_low_keys_go_first(self):
        x, nu, q, _ = self.level([10, 10, 10, 10], [0] * 4, 25.0)
        np.testing.assert_allclose(x[0], [0, 5, 10, 10])
        np.testing.assert_allclose(q[0], [1, 0.5, 0, 0])
        self.assertTrue(nu[0][0] > nu[0][1] > 0 and nu[0][2] == nu[0][3] == 0)

    def test_a_stretch_is_pushed_at_most_once_per_arrival(self):
        x, nu, _, _ = self.level([60] * 4, [80] * 4, 100.0, h=[1.0] * 4, cap=[1e-3] * 4, rho=0.01)
        self.assertTrue(np.all(nu[0] <= 1e-3 + 1e-15))
        self.assertLessEqual(x[0].sum(), 100.0 + 1e-6)

    def test_a_cut_off_out_of_reach_leaves_only_the_even_drain(self):
        x, nu, q, _ = self.level([20, 40, 60, 80], [100] * 4, 100.0, rho=0.5)     # below / rho = 200 > 100 keys
        np.testing.assert_allclose(x[0] / np.array([20, 40, 60, 80]), 0.5)
        self.assertAlmostEqual(x[0].sum(), 100.0)
        np.testing.assert_allclose(q[0], 0.5)

    def test_a_reachable_cut_off_pushes_the_full_stretches_first(self):
        x, nu, _, _ = self.level([90, 90, 10, 10], [50] * 4, 150.0, rho=1.0)      # cut-off 50: stretches 0, 1
        self.assertTrue(nu[0][0] > 0 and nu[0][1] > 0)
        self.assertLess(x[0][0], 90.0)
        self.assertAlmostEqual(x[0].sum(), 150.0, delta=1e-3)

    def test_the_forecast_reads_a_live_tree_without_changing_it(self):
        tr = small_tree()
        E = tr.E.copy()
        st = lrm.cf3_state(tr, 2)
        self.assertEqual(st["X"].shape, (tr.E.shape[0], 2))
        for variant in lrm.CF3_VARIANTS:
            h = lrm.cf3_forecast(st, tr.rec, [0.0, 1e6, 3e6, 9e6, 0.0], 4, 6, 300.0, 100.0, 10.0, variant=variant)
            self.assertEqual(h.shape, (6,))
            self.assertTrue(np.all(np.isfinite(h)) and np.all(h >= 0), variant)
        np.testing.assert_array_equal(tr.E, E)
        with self.assertRaises(KeyError):
            lrm.cf3_forecast(st, tr.rec, [0.0, 1e6], 4, 6, 300.0, 100.0, 10.0, variant="v3")

    def test_cf3_level_drain_all_monotone_across_cutoff(self):
        A, below = np.array([[90.0, 90.0, 10.0, 10.0]]), np.array([[100.0, 50.0, 60.0, 60.0]])
        h, cap, tq = np.zeros_like(A), np.full(A.shape, 1e9), np.array([1.0])
        old = lrm.cf3_level(A, below, 150.0, self.tb, "b", tq, 1.0, h, self.nC, cap)[0][0]
        new = lrm.cf3_level(A, below, 150.0, self.tb, "b", tq, 1.0, h, self.nC, cap, drain_all=True)[0][0]
        self.assertGreater(old[1], old[0])                       # crossing the cut-off raised stretch 1
        self.assertLessEqual(new[1], new[0] + 1e-9)
        self.assertAlmostEqual(new.sum(), 150.0, delta=1e-6)
        # off by default: positional call equals drain_all=False
        np.testing.assert_array_equal(
            old, lrm.cf3_level(A, below, 150.0, self.tb, "b", tq, 1.0, h, self.nC, cap, drain_all=False)[0][0])

    def test_cf3_actual_no_phantom_gain_on_unfilled_or_bottom_level(self):
        tr = small_tree()
        st = lrm.cf3_state(tr, 2)

        def moved(level, variant):
            out = []
            for scale in (1.0, 2.0):
                t = [0.0, 1e6, 3e6, 9e6, 0.0]
                t[level] *= scale
                out.append(lrm.cf3_forecast(st, tr.rec, t, 4, 6, 300.0, 100.0, 10.0, variant=variant))
            return float(np.abs(out[0] - out[1]).max())
        self.assertEqual(moved(2, "actual"), 0.0)                # L2 below its target the whole horizon
        self.assertEqual(moved(3, "actual"), 0.0)                # bottom level
        self.assertGreater(moved(2, "fixed"), 0.0)               # the phantom the old variant makes

    def test_cf3_actual_variant_in_live_read_model(self):
        self.assertIn("actual", lrm.CF3_VARIANTS)
        self.assertEqual(lrm.CF3_VARIANTS["fixed"], dict(cutoff="fixed", k=0.37, sweeps=4, damp=0.0))
        self.assertEqual(lrm.CF3_VARIANTS["median"], dict(cutoff="median", k=0.45, sweeps=16, damp=0.7))
        m = lrm.LiveReadModel(10, n_fine=8, n_coarse=4, iters=400, warm_iters=50, closed="actual")
        recs = log()
        m.turn(0, recs[:3], 0, 50, 5.0)
        m.turn(1, recs[3:], 50, 250, 6.0)
        h = m.curve([0.0, 5000.0, 20000.0, 80000.0] + [0.0] * 3, 4)
        self.assertEqual(h.shape, (m.horizon(),))
        self.assertTrue(np.all(np.isfinite(h)) and np.all(h >= 0))

    def test_the_model_forecasts_with_the_closed_form_when_asked(self):
        with self.assertRaises(ValueError):
            lrm.LiveReadModel(10, closed="v3")
        m = lrm.LiveReadModel(10, n_fine=8, n_coarse=4, iters=400, warm_iters=50, closed="fixed")
        recs = log()
        m.turn(0, recs[:3], 0, 50, 5.0)
        more = recs[3:] + [{"type": "h", "op": 200, "kw": 20},
                           {"type": "job_end", "job": 7, "op": 230, "ok": 1, "trivial": 1, "start_level": 2,
                            "output_level": 3, "s": 1040, "in": [[2, 32]], "out": [f(3, 32, 1040, 10, 51, 110, 500, 999)]}]
        m.turn(1, more, 50, 250, 6.0)
        h = m.curve([0.0, 5000.0, 20000.0, 80000.0] + [0.0] * 3, 4)
        self.assertEqual(h.shape, (m.horizon(),))
        self.assertTrue(np.all(np.isfinite(h)) and np.all(h >= 0))
        self.assertEqual(m.cf3[0], m.t)
        d = m.move([0.0, 5000.0, 20000.0, 80000.0] + [0.0] * 3, 2, 20000.0, 40000.0, 4)
        self.assertEqual(d.shape, h.shape)
        self.assertTrue(np.all(np.isfinite(d)))
