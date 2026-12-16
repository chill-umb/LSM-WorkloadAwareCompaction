"""learned2's learner side (rl_agent/learner/learned2.py, trainer2.py):
the inputs match the plugin's, the exported ensemble computes in the
plugin's arithmetic what torch computes, the ensemble learns a cost that
moves with the setting, and the trainer scores a window before learning
from it and backfills a level that starts deciding late."""

from __future__ import annotations

import json
import math
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from learner import learned2 as L2  # noqa: E402
from learner import trainer2 as T2  # noqa: E402
from learner.weights import (AGENT_CODES, WeightsFile, decode, encode,  # noqa: E402
                             features_hash, forward)


def inputs(log2_k=2.0, op=1e6, shares=(0.2, 0.7, 0.1), h=2e10, m=(0, 0, 0, 0, 0, 0)):
    return [shares[0], shares[1], shares[2], math.log10(h), math.log10(op + 1), log2_k, *m]


def small(seed=1, members=4):
    return L2.Ensemble(members=members, hidden=16, layers=2, lr=1e-2, huber=1.0, seed=seed)


class InputsTest(unittest.TestCase):
    def test_names_and_hash_match_the_plugin(self):
        self.assertEqual(len(L2.F_NAMES), 12)
        self.assertEqual(features_hash(L2.F_NAMES), L2.F_HASH)
        self.assertEqual(L2.F_HASH, 0x4D7A0F34E38D4D67)  # learned2_test.cc
        self.assertEqual(AGENT_CODES["f"], 3)
        self.assertEqual(L2.own_feature(0), L2.F_NAMES.index("log2_k"))
        self.assertEqual(L2.own_feature(2), L2.F_NAMES.index("log2_m2"))


class InputSet2Test(unittest.TestCase):
    # The input study's set "six" (config key f2_inputs 2).
    def test_names_hash_and_scaling_match_the_plugin(self):
        names, offset, scale = L2.input_set(2)
        self.assertEqual(names[:12], L2.F_NAMES)
        self.assertEqual(names[12:], ["up0_x_pending", "dn0_x_pending", "top_is_l0",
                                      "prev_deep_bpo", "fpos_per_get", "stall"])
        self.assertEqual(features_hash(names), L2.F_HASH_2)
        self.assertEqual(L2.F_HASH_2, 0x3AE249D6DE64B390)  # learned2_test.cc
        self.assertEqual((len(offset), len(scale)), (18, 18))
        self.assertTrue(all(v > 0 for v in scale))
        self.assertEqual(L2.input_set(1), (L2.F_NAMES, L2.OFFSET, L2.SCALE))
        with self.assertRaises(ValueError):
            L2.input_set(3)

    def test_export_computes_what_torch_computes(self):
        ens = L2.Ensemble(members=3, hidden=8, layers=2, lr=1e-2, huber=1.0, seed=2, inputs=2)
        extra = [0.0, 1.2, 0.0, 7.0, 1.1, 0.25]
        for i in range(20):
            ens.add(inputs(log2_k=1 + (i % 3)) + extra, -10.0 + 0.1 * i, op1=i)
        ens.train(steps=20, batch=8)
        models = ens.export(level=0)
        self.assertEqual(models[0].names, L2.F_NAMES_2)
        w = decode(encode(WeightsFile(version=1, models=models)), {"f": L2.F_NAMES_2})
        x = inputs(log2_k=2.5, op=3e6) + [1.4, 0.0, 1.0, 8.0, 0.9, 0.5]
        for model, p in zip(w.models, ens.predict(x)):
            self.assertAlmostEqual(forward(model, x)[0] + ens.y0, p, places=9)
        # A set-2 model is refused where the 12 inputs are expected.
        with self.assertRaises(ValueError):
            decode(encode(WeightsFile(version=1, models=models)), {"f": L2.F_NAMES})


FG = ["rocksdb.point.sst.probe", "rocksdb.bloom.filter.full.positive", "rocksdb.sorted.run.seek",
      "rocksdb.read.table.reopen", "rocksdb.number.db.next.found", "rocksdb.number.iter.skip",
      "rocksdb.number.keys.read", "rocksdb.number.db.seek", "rocksdb.number.keys.written",
      "rocksdb.read.table.reopen.nanos", "rocksdb.rl.scan.setup.nanos"]


class BoundsTest(unittest.TestCase):
    def test_a_window_keeps_its_own_closing_merge(self):
        # The host log writes a job's end record after the snap of the same
        # operation count; a cycle window closes at that count (agent RS,
        # 2026-11-06). The window's bounds must hold the job's end record, and
        # the next window must start where it ends.
        pr = L2.HostLogPricer(None)
        snap = lambda op: {"type": "snap", "op": op, "fg": [op] * len(FG)}
        for r in [{"type": "header", "fg": FG},
                  {"type": "stamp", "name": "measure_start", "op": 0, "h": 1000},
                  snap(100), snap(500),
                  {"type": "job_begin", "job": 7, "op": 400, "t_us": 1, "fg": [400] * len(FG)},
                  snap(1000),
                  {"type": "job_end", "job": 7, "op": 1000, "t_us": 2, "start_level": 0,
                   "trivial": 0, "s": 1, "o": 1, "x": 1, "ok": 1, "fg": [1000] * len(FG)},
                  {"type": "h", "op": 1000, "h": 1000},
                  snap(1300), snap(2000), snap(2400)]:
            pr.add(r)
        end = next(i for i, r in enumerate(pr.recs) if r["type"] == "job_end")
        lo, hi = pr.bounds(0, 1000)
        self.assertEqual(lo, pr.ms)
        self.assertLess(end, hi)               # the merge is this window's
        self.assertEqual(pr.recs[hi]["op"], 1300)
        lo2, hi2 = pr.bounds(1000, 2000)
        self.assertEqual(lo2, hi)              # no gap, no overlap
        self.assertEqual(pr.recs[hi2]["op"], 2400)
        self.assertIsNone(pr.bounds(2000, 2400))   # no snap after op1 yet


class SnapViewTest(unittest.TestCase):
    """_SnapView (2026-12-16): a window of the snapshot
    lists without the copy gives every job the window a copied _SnapList
    gives it, and the linear scan's, in every corner case."""

    def test_view_windows_match_the_copied_list_and_the_scan(self):
        cm = L2.cm
        rng = random.Random(7)
        counts = lambda v: {x: float(v) for x in cm.STEP_TYPES}
        ops = sorted(rng.choice(range(0, 4000, 25)) for _ in range(300))  # repeats included
        snaps = [(op, counts(op * 3 + i)) for i, op in enumerate(ops)]
        cases = 0
        for _ in range(400):
            s0 = rng.randrange(0, len(ops) + 1)
            s1 = rng.choice([s0, min(len(ops), s0 + rng.randrange(0, 80)), len(ops)])
            floor_op = ops[s0] if s0 < len(ops) else 5000
            floor = (floor_op, counts(-1))
            view = L2._SnapView(snaps, ops, s0, s1)
            copied = L2._SnapList(snaps[s0:s1])
            copied.ops = ops[s0:s1]
            self.assertEqual(len(view), len(copied))
            self.assertEqual(bool(view), bool(copied))
            self.assertEqual(list(view), list(copied))
            for n_win in (1, 100, 1000):
                end = rng.randrange(0, 4200)
                begin = rng.choice([None, end - rng.randrange(0, 2000)])
                job = cm.Job(kind="deep", level=2, n_begin=begin, n_end=end,
                             fg_begin=counts(0) if begin is not None else None, fg_end=counts(end))
                want = L2._fast_window(job, copied, floor, n_win)
                self.assertEqual(L2._fast_window(job, view, floor, n_win), want)
                self.assertEqual(L2._orig_window(job, list(copied), floor, n_win), want)
                # cost_model_v2.evaluate passes `snaps or []`
                self.assertEqual(cm.window(job, view or [], floor, n_win), want)
                cases += 1
        self.assertEqual(cases, 1200)

    def test_view_copies_nothing(self):
        snaps, ops = [(1, {}), (2, {})], [1, 2]
        view = L2._SnapView(snaps, ops, 0, 2)
        self.assertIs(view.snaps, snaps)
        self.assertIs(view.ops, ops)
        self.assertEqual(len(L2._SnapView(snaps, ops, 2, 1)), 0)   # never negative


class EnsembleTest(unittest.TestCase):
    def test_export_computes_what_torch_computes(self):
        ens = small()
        for i in range(20):
            ens.add(inputs(log2_k=1 + (i % 3)), -10.0 + 0.1 * i, op1=i)
        ens.train(steps=20, batch=8)
        models = ens.export(level=0)
        self.assertEqual(len(models), 4)
        w = decode(encode(WeightsFile(version=3, models=models)), {"f": L2.F_NAMES})
        self.assertEqual(len(w.models), 4)
        x = inputs(log2_k=2.5, op=3e6, h=3.3e10, m=(0.3, -0.3, 0, 0, 0, 0))
        torch_preds = ens.predict(x)
        for model, p in zip(w.models, torch_preds):
            self.assertEqual(model.agent, "f")
            self.assertEqual(model.level, 0)
            # forward() applies NaN -> 0 and the (huge) clip, as mlp.cc does.
            self.assertAlmostEqual(forward(model, x)[0] + ens.y0, p, places=9)

    def test_it_learns_a_cost_that_rises_with_k(self):
        rng = random.Random(4)
        ens = small(members=5)
        for i in range(60):
            k = 1 + (i % 3)  # log2 K of 2, 4, 8
            ens.add(inputs(log2_k=k, op=1e5 * (i + 1)), -9.0 + 0.3 * k + rng.gauss(0, 0.02), op1=i)
        first = ens.train(steps=5, batch=32)
        for _ in range(30):
            last = ens.train(steps=20, batch=32)
        self.assertLess(last["train_loss"], first["train_loss"])
        self.assertLess(last["fit_rmse"], 0.06)
        lo = sum(ens.predict(inputs(log2_k=1, op=6e6))) / 5
        hi = sum(ens.predict(inputs(log2_k=3, op=6e6))) / 5
        self.assertAlmostEqual(hi - lo, 0.6, delta=0.15)

    def test_bootstrap_weights_are_poisson_one(self):
        rng = random.Random(9)
        draws = [L2.poisson1(rng) for _ in range(20000)]
        self.assertAlmostEqual(sum(draws) / len(draws), 1.0, delta=0.03)

    def test_noise_floor_counts_only_neighbours_with_the_same_settings(self):
        series = [("a", 0.0), ("a", 0.2), ("a", 0.0), ("a", 0.2), ("b", 5.0), ("b", 5.2)]
        self.assertAlmostEqual(L2.noise_floor(series), math.sqrt(0.04 / 2), places=9)
        self.assertTrue(math.isnan(L2.noise_floor(series[:2])))


class StubPricer:
    """Every window priceable: J per op = exp(-9 + 0.3 log2 K)."""
    ds = None
    recs = []

    def add(self, r):
        pass

    def bounds(self, op0, op1):
        return (op0, op1)

    def price(self, lo, hi):
        k = self.k
        ops = hi - lo
        return {"ops": ops, "C_W": 0, "C_R": 0, "C_S": 0,
                "J": ops * math.exp(-9 + 0.3 * math.log2(k)), "secs": 1.0, "jobs": 0}


class TrainerTest(unittest.TestCase):
    def make(self, tmp):
        args = type("A", (), {})()
        args.decisions = str(Path(tmp) / "d.jsonl")
        args.host_log = str(Path(tmp) / "h.jsonl")
        args.log = str(Path(tmp) / "t.jsonl")
        args.summary = str(Path(tmp) / "s.json")
        args.weights = str(Path(tmp) / "w.bin")
        s = {"ensemble": 3, "hidden": 8, "layers": 1, "lr": 1e-2, "huber": 1.0, "steps": 5,
             "batch": 8, "min_windows": 4, "push_interval_ms": 0, "seed": 1, "preq_span": 5,
             "torch_threads": 1}
        tr = T2.Trainer2.__new__(T2.Trainer2)
        tr.args, tr.s = args, s
        tr.pricer = StubPricer()
        tr.inputs, tr.names = 1, L2.F_NAMES
        tr.decisions = T2.LogTail(args.decisions)
        tr.host = T2.LogTail(args.host_log)
        tr.log = open(args.log, "a", encoding="ascii")
        tr.pending, tr.ens, tr.decided, tr.fresh = [], {}, set(), set()
        tr.history, tr.preq, tr.series = [], {}, {}
        tr.version, tr.stop_seen, tr.last_push = 0, False, 0.0
        tr.windows = tr.priced = tr.dropped = 0
        return tr

    def window(self, op0, k, settled=(1, 1, 1), changed=0):
        x = dict(zip(L2.F_NAMES, inputs(log2_k=math.log2(k), op=op0 + 250000)))
        return {"type": "window", "op0": op0, "op1": op0 + 250000, "x": x, "k": k,
                "m": [1, 1, 1], "settled": list(settled), "changed": changed}

    def test_scores_before_learning_backfills_and_pushes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr = self.make(tmp)
            lines = []
            for i in range(6):   # before any decision: history only
                lines.append(self.window(250000 * i, 4))
            lines.append({"type": "f2", "level": 0, "op": 1500000})
            for i in range(6, 12):
                lines.append(self.window(250000 * i, 4 if i % 2 else 6))
            lines.append(self.window(250000 * 12, 4, changed=1))   # never learned from
            lines.append(self.window(250000 * 13, 4, settled=(0, 1, 1)))  # not settled for L0
            Path(tr.args.decisions).write_text("".join(json.dumps(r) + "\n" for r in lines))
            tr.pricer.k = 4
            tr.step()
            tr.log.flush()
            log = [json.loads(line) for line in Path(tr.args.log).read_text().splitlines()]
            kinds = [r["type"] for r in log]
            self.assertEqual(kinds.count("window"), 14)
            backfill = [r for r in log if r["type"] == "backfill"]
            self.assertEqual(backfill, [{"type": "backfill", "level": 0, "windows": 6}])
            preds = [r for r in log if r["type"] == "pred"]
            self.assertEqual(len(preds), 6)    # windows 6..11, once 4 samples exist
            self.assertEqual(len(tr.ens[0].samples), 12)
            self.assertIn("train", kinds)
            self.assertIn("push", kinds)
            w = decode(Path(tr.args.weights).read_bytes(), {"f": L2.F_NAMES})
            self.assertEqual(len(w.models), 3)
            tr.log.close()

    def test_a_frozen_level_is_never_trained(self):
        # The noise fix (controller/config.h deep_frozen; owner, 2026-11-05):
        # the level agents only hold; their "f2" lines say "frozen", and the
        # trainer builds no ensemble for them. L0's trial lines start L0's.
        with tempfile.TemporaryDirectory() as tmp:
            tr = self.make(tmp)
            lines = [self.window(250000 * i, 4) for i in range(6)]
            lines.append({"type": "f2", "level": 1, "op": 1500000, "reason": "frozen"})
            lines.append({"type": "f2", "level": 0, "op": 1500000, "reason": "trial"})
            lines += [self.window(250000 * i, 5 if i % 2 else 4) for i in range(6, 10)]
            Path(tr.args.decisions).write_text("".join(json.dumps(r) + "\n" for r in lines))
            tr.pricer.k = 4
            tr.step()
            self.assertEqual(tr.decided, {0})
            self.assertEqual(sorted(tr.ens), [0])
            self.assertEqual(len(tr.ens[0].samples), 10)
            tr.log.close()


if __name__ == "__main__":
    unittest.main()
