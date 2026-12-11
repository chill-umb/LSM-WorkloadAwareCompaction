"""The level bills (learner/level_bills.py; docs/INDEPENDENT_LEARNERS_PLAN.md
sections 4 and 5): the owed cell with bytes counted when written, by hand in
both of its branches; the bill's parts; and, on a synthetic clocked run, one
transition per turn for L0 from L0's own bill, one macro transition per hold
for each slow level with the bill recomputed from the host log, gradient
steps that move only the level's own network, and the refusals. With
bootstrapped heads: one coin per head on every hold, a head that learns only
from the holds its coin chose, each head's own double-DQN target, the file's
heads, and their refusals."""

import copy
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import torch
except ImportError:
    torch = None

if torch is not None:
    from learner import level_bills as LB  # noqa: E402
    from learner import turn_trainer as TT  # noqa: E402
from learner import learned2 as L2  # noqa: E402
from learner import turn_ledger as TL  # noqa: E402
from learner import turn_weights as TW  # noqa: E402
from learner.prices import from_plugin_config, l0_read_cost  # noqa: E402
from tests import test_turn_trainer as base  # noqa: E402

ACTING = 3
LEVELS = base.LEVELS
TURNS = base.TURNS
READ_KEYS = ("probes", "filter_passes", "filter_hits", "seeks", "get_reopens",
             "iter_reopens", "reopen_nanos", "hidden_steps")


def row(F=0.0, P=100.0, s_out=(0, 0, 0), g_in=(0, 0, 0), M=(0, 0, 0), R=(0, 0, 0), H=(0, 0, 0)):
    return LB.Row(F=F, P=P, s_out=list(s_out), g_in=list(g_in), M=list(M), R=list(R), H=list(H))


@unittest.skipIf(torch is None, "needs torch")
class OwedCellTest(unittest.TestCase):
    def rows(self):
        """Eight turns: flushes of 2000 bytes land on even turns only, puts
        are steady (10 bytes written per put); 1000 bytes leave L0 and 500
        leave L1 every turn; merges into L1 drop 250 bytes a turn."""
        return {t: row(F=2000.0 if t % 2 == 0 else 0.0, s_out=(1000, 500, 0),
                       g_in=(0, 250, 0), M=(50, 30, 0), R=(1, 7, 2), H=(0, 3, 1))
                for t in range(8)}

    def test_bytes_are_counted_when_written_not_when_a_flush_lands(self):
        rows = self.rows()
        # Hold [4, 8): 400 puts x (8000 flushed / 800 puts) = 4000 bytes
        # written, whether the hold holds two flushes or not.
        self.assertAlmostEqual(LB.sf_cell(rows, 0, 4, 8), 200.0)       # moved 4000 >= owed 4000
        self.assertAlmostEqual(LB.sf_cell(rows, 0, 4, 6), 100.0)       # one flush in it: 2000 written
        rows[5].F, rows[4].F = 2000.0, 0.0                             # the flush lands a turn later
        self.assertAlmostEqual(LB.sf_cell(rows, 0, 4, 8), 200.0)

    def test_a_level_that_moved_less_pays_the_rest_at_the_last_price(self):
        rows = self.rows()
        # Step 1 over [4, 8): owed 4000 - 1000 dropped above = 3000; moved
        # 2000; paid 120; the span before paid 120 for 2000 bytes (0.06 each).
        self.assertAlmostEqual(LB.sf_cell(rows, 1, 4, 8), 120 + 0.06 * 1000)
        # The look-back skips a span in which the level moved nothing.
        for t in range(2, 4):
            rows[t].s_out[1], rows[t].M[1] = 0.0, 0.0
        self.assertAlmostEqual(LB.sf_cell(rows, 1, 4, 6), 60 + 0.06 * 500)
        # No earlier span moved anything: the unpaid term is 0.
        for t in range(0, 2):
            rows[t].s_out[1], rows[t].M[1] = 0.0, 0.0
        self.assertAlmostEqual(LB.sf_cell(rows, 1, 4, 6), 60.0)

    def test_the_edges(self):
        rows = self.rows()
        self.assertEqual(LB.sf_cell(rows, -1, 4, 8), 0.0)              # no step above L0
        self.assertEqual(LB.sf_cell(rows, 3, 4, 8), 0.0)               # past the levels
        for t in rows:                                                 # more dropped than written
            rows[t].g_in[0] = 5000.0
        self.assertEqual(LB.sf_cell(rows, 0, 4, 8), 0.0)
        for t in rows:
            rows[t].s_out[2] = 0.0
        self.assertEqual(LB.sf_cell(rows, 2, 4, 8), 0.0)               # nothing owed, nothing moved

    def test_the_bill_is_its_five_parts(self):
        rows = self.rows()
        parts = LB.sf_bill(rows, 1, 4, 8)
        self.assertAlmostEqual(parts["A_in"], 200.0)
        self.assertAlmostEqual(parts["A_out"], 180.0)
        self.assertEqual((parts["R"], parts["H"], parts["H_below"]), (28, 12, 4))
        self.assertAlmostEqual(parts["bill"], 424.0)
        deepest = LB.sf_bill(rows, 2, 4, 8)
        self.assertEqual(deepest["H_below"], 0.0)
        del rows[6]
        self.assertIsNone(LB.sf_bill(rows, 1, 4, 8))                   # a turn was not priced
        self.assertIsNone(LB.sf_bill(rows, 1, 4, 4))


def host_log():
    """test_turn_trainer's host log with each job's output level."""
    recs = base.host_log()
    for r in recs:
        if r["type"] == "job_end":
            r["output_level"] = r["start_level"] + 1
    return recs


def decided(t):
    return [1, int(t % 2 == 1), int(t % 4 == 3)] + [1] * (LEVELS - 3)


def turn_line(t, final=False):
    names = TW.feature_names(ACTING)
    line = {"type": "turn", "t": t, "op0": t * base.TURN, "op1": (t + 1) * base.TURN,
            "final": int(final), "x": {n: 0.01 * ((i * 7 + t) % 13) for i, n in enumerate(names)},
            "masks": [[1, 1, 0, 1]] * LEVELS, "owed": [0.0] * LEVELS, "mid_applies": 0,
            "inflow": [0] * LEVELS, "decided": decided(t),
            "level_reads": {k: [(i + 1) * (t + 2) * (n + 1) for n in range(LEVELS)]
                            for i, k in enumerate(READ_KEYS)}}
    if not final:
        line.update({"action": ["compact" if t % 3 == 0 else "hold",
                                "expand" if t % 4 == 1 else "compact", "expand"] +
                               ["hold"] * (LEVELS - 3),
                     "set": 0, "explored": -1, "eps": 0.1})
    return line


def plugin_config(**changes):
    cfg = base.plugin_config("vdn")
    cfg.update({"turn_acting": ACTING, "turn_decay": 0, "level_reads": 1,
                "turn_periods": "1:2:4", "turn_slow_explore_decisions": 4,
                "beta_w": 10.0})
    cfg.update(changes)
    return cfg


def make(tmp, cfg=None, **changes):
    args = type("A", (), {})()
    for name in ("decisions", "host_log", "log", "summary", "weights"):
        setattr(args, name, str(Path(tmp) / f"{name}.out"))
    s = base.settings(slow_min_replay=2, slow_batch=4, **changes)
    return LB.LevelBillsTrainer(args, s, cfg or plugin_config())


def run(tmp, **changes):
    tr = make(tmp, **changes)
    base.write(tr.args.host_log, host_log())
    lines = [{"type": "turn_start", "arch": "vdn", "acting": ACTING,
              "features": TW.feature_names(ACTING)}]
    lines += [turn_line(t) for t in range(TURNS)] + [{"type": "stop"}]
    base.write(tr.args.decisions, lines)
    tr.step()
    assert tr.done()
    tr.finish("test")
    log = [json.loads(line) for line in Path(tr.args.log).read_text().splitlines()]
    return tr, log


@unittest.skipIf(torch is None, "needs torch")
class ClockedRunTest(unittest.TestCase):
    def pricer(self):
        pricer = L2.HostLogPricer(from_plugin_config(plugin_config()))
        for r in host_log():
            pricer.add(r)
        return pricer

    def test_l0_learns_every_turn_from_its_own_bill(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = run(tmp)
            turns = [r for r in log if r["type"] == "turn"]
            # Line 0 closes the native turn; the last turn ends at the drain.
            self.assertEqual([r["t"] for r in turns], list(range(1, TURNS - 1)))
            pricer = self.pricer()
            for r in turns:
                lo, hi = pricer.bounds(r["op0"], r["op1"])
                block = turn_line(r["t"])["level_reads"]
                read = pricer.p.beta_r * l0_read_cost(pricer.p.v2.base, TL.l0_counts(block))
                merge = TL.merge_cells(pricer, lo, hi, LEVELS)[0]
                self.assertAlmostEqual(r["l0_bill_read"], read, delta=1e-12 * read)
                self.assertAlmostEqual(r["l0_bill_merge"], merge, delta=1e-12 * merge)
                self.assertAlmostEqual(r["J_reward"], read + merge, delta=1e-12 * (read + merge))
                self.assertGreater(merge, 0)
                want = pricer.price(lo, hi)
                self.assertAlmostEqual(r["J"], want["J"], delta=1e-12 * abs(want["J"]))
            self.assertEqual(len(tr.replay), TURNS - 2)
            self.assertGreater(tr.version, 0)
            w = TW.decode(Path(tr.args.weights).read_bytes())
            self.assertEqual((w.acting, len(w.nets)), (ACTING, ACTING))
            self.assertTrue(any(r["type"] == "train" for r in log))

    def test_a_slow_level_learns_once_per_hold_from_its_owed_work_bill(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = run(tmp)
            holds = {j: [r for r in log if r["type"] == "hold" and r["level"] == j] for j in (1, 2)}
            # L1 decides at lines 1, 3, .., 17 (line 19 is past the drain), L2 at 3, 7, 11, 15.
            self.assertEqual([(r["t0"], r["t1"]) for r in holds[1]],
                             [(t, t + 2) for t in range(1, 16, 2)])
            self.assertEqual([(r["t0"], r["t1"]) for r in holds[2]], [(3, 7), (7, 11), (11, 15)])
            pricer = self.pricer()
            rows = {}
            for t in range(1, TURNS - 1):
                lo, hi = pricer.bounds(t * base.TURN, (t + 1) * base.TURN)
                rows[t] = LB.window_row(pricer, lo, hi, turn_line(t)["level_reads"])
            first = rows[1]
            # One flush of 1 MiB, 5000 puts, 4 MiB out of L0 and 2 MiB out of L2 per turn.
            self.assertEqual((first.F, first.P), (float(1 << 20), 5000.0))
            self.assertEqual(first.s_out[:3], [float(4 << 20), 0.0, float(2 << 20)])
            self.assertEqual(sum(first.g_in), 0.0)
            for j in (1, 2):
                for r in holds[j]:
                    want = LB.sf_bill(rows, j, r["t0"] + 1, r["t1"] + 1)
                    for key, value in want.items():
                        self.assertAlmostEqual(r[key], value, delta=1e-9 * max(1.0, abs(value)), msg=key)
                    span = range(r["t0"] + 1, r["t1"] + 1)
                    # By hand: the hold's written bytes are 1 MiB a turn. L0
                    # moved 4 MiB a turn, so L1 is billed a quarter of what
                    # the L0 merges cost; L1 itself moved nothing and has no
                    # earlier price; L2 moved 2 MiB a turn: half its merges.
                    if j == 1:
                        self.assertAlmostEqual(r["A_in"], sum(rows[t].M[0] for t in span) / 4,
                                               delta=1e-9 * r["A_in"])
                        self.assertEqual(r["A_out"], 0.0)
                    else:
                        self.assertEqual(r["A_in"], 0.0)
                        self.assertAlmostEqual(r["A_out"], sum(rows[t].M[2] for t in span) / 2,
                                               delta=1e-9 * r["A_out"])
                    self.assertEqual(r["a"], TW.ACTIONS.index(turn_line(r["t0"])["action"][j]))
            self.assertEqual([len(h) for h in tr.holds], [0, 8, 3])
            self.assertTrue(any(r["type"] == "train_level" and r["level"] == 1 for r in log))
            levels = [r for r in log if r["type"] == "levels"]
            self.assertEqual(levels[0]["holds"], [0, 8, 3])

    def test_a_levels_step_moves_only_its_own_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, _ = run(tmp)

            def snapshot():
                return [[p.detach().clone() for p in net.parameters()] for net in tr.model.nets]

            def changed(before):
                return [any(not torch.equal(a, b) for a, b in zip(old, net.parameters()))
                        for old, net in zip(before, tr.model.nets)]

            before = snapshot()
            tr.slow_step(1, tr.slow_eligible(1))
            self.assertEqual(changed(before), [False, True, False])
            before = snapshot()
            tr.slow_step(2, tr.slow_eligible(2))
            self.assertEqual(changed(before), [False, False, True])
            before = snapshot()
            tr.train_step(tr.eligible(final=False))
            self.assertEqual(changed(before), [True, False, False])

    def test_two_hold_returns_need_two_holds_in_a_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = run(tmp, slow_n_step=2)
            self.assertEqual(tr.slow_eligible(1), list(range(7)))
            self.assertEqual(tr.slow_eligible(2), [0, 1])
            kept = copy.copy(tr.holds[1])
            del tr.holds[1][3]                       # a hold that was not priced
            self.assertEqual(tr.slow_eligible(1), [0, 1, 3, 4, 5])
            tr.holds[1] = kept
            g = tr.gamma ** 2                        # L1's period is 2 turns
            h0, h1 = tr.holds[1][0], tr.holds[1][1]
            want = tr.hold_reward(1, h0) + g * tr.hold_reward(1, h1)
            tr.rng.randrange = lambda n: 0           # every draw is the first hold
            x1 = tr.tensors([h1.x1])
            boot = float(tr.level_target(1, x1, tr.masks([h1.m1]))[0])
            r = tr.slow_step(1, tr.slow_eligible(1))
            self.assertAlmostEqual(r["y"], want + g ** 2 * boot, places=9)
            self.assertTrue(any(r["type"] == "train_level" for r in log))

    def test_slow_gamma_discounts_the_slow_levels_only(self):
        """slow_gamma: a slow level's hold is discounted by slow_gamma^period (absent: gamma^period, as before);
        L0 keeps gamma; the levels record names it; a value outside (0, 1) is refused."""
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = run(tmp, slow_n_step=2, slow_gamma=0.995)
            self.assertEqual(tr.slow_gamma, 0.995)
            self.assertEqual(tr.gamma, 0.99)
            g = 0.995 ** 2                           # L1's period is 2 turns
            h0, h1 = tr.holds[1][0], tr.holds[1][1]
            want = tr.hold_reward(1, h0) + g * tr.hold_reward(1, h1)
            tr.rng.randrange = lambda n: 0           # every draw is the first hold / transition
            boot = float(tr.level_target(1, tr.tensors([h1.x1]), tr.masks([h1.m1]))[0])
            r = tr.slow_step(1, tr.slow_eligible(1))
            self.assertAlmostEqual(r["y"], want + g ** 2 * boot, places=9)
            # L0: n-step returns at gamma, not slow_gamma.
            elig = tr.eligible(final=False)
            i, n = elig[0]
            ret = sum(0.99 ** k * tr.reward(tr.replay[i + k]) for k in range(n))
            last = tr.replay[i + n - 1]
            boot0 = float(tr.level_target(0, tr.tensors([last.x1]), tr.masks([last.m1[0]]))[0])
            r0 = tr.train_step(elig)
            self.assertAlmostEqual(r0["y"], ret + 0.99 ** n * boot0, places=9)
            self.assertEqual([x for x in log if x["type"] == "levels"][0]["slow_gamma"], 0.995)
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = run(tmp)
            self.assertEqual(tr.slow_gamma, tr.gamma)
            self.assertEqual([x for x in log if x["type"] == "levels"][0]["slow_gamma"], tr.gamma)
        with tempfile.TemporaryDirectory() as tmp:
            for bad in (0, 1, 1.5, -0.1, True, "0.995"):
                with self.assertRaisesRegex(ValueError, "slow_gamma", msg=bad):
                    make(tmp, slow_gamma=bad)

    def test_the_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            for changes in ({"turn_arch": "factored"}, {"level_reads": 0},
                            {"turn_periods": "1:2"}, {"turn_periods": "2:2:4"},
                            {"turn_l0_bill": 1}):
                with self.assertRaises(ValueError, msg=changes):
                    make(tmp, plugin_config(**changes))
            with self.assertRaises(ValueError):
                make(tmp, merge_charge="rate")
            # A turn line without the clock's flags or the read counts stops the trainer.
            tr = make(tmp)
            base.write(tr.args.host_log, host_log())
            line = turn_line(1)
            del line["decided"]
            base.write(tr.args.decisions, [turn_line(0), line])
            with self.assertRaises(SystemExit):
                tr.step()
            tr.log.close()



HEADS = 4


def run_heads(tmp, heads=HEADS, start_heads=None, **changes):
    """run() with turn_heads in the plugin config and the start line."""
    changes.setdefault("head_prior_scale", 1.0)
    tr = make(tmp, plugin_config(turn_heads=heads), **changes)
    base.write(tr.args.host_log, host_log())
    start = {"type": "turn_start", "arch": "vdn", "acting": ACTING,
             "features": TW.feature_names(ACTING), "heads": heads if start_heads is None else start_heads}
    base.write(tr.args.decisions, [start] + [turn_line(t) for t in range(TURNS)] + [{"type": "stop"}])
    tr.step()
    assert tr.done()
    tr.finish("test")
    return tr, [json.loads(line) for line in Path(tr.args.log).read_text().splitlines()]


@unittest.skipIf(torch is None, "needs torch")
class HeadsTest(unittest.TestCase):
    def test_every_hold_has_a_coin_per_head_and_the_file_has_the_heads(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            tr, log = run_heads(a)
            _, again = run_heads(b)
            holds = [r for r in log if r["type"] == "hold"]
            self.assertEqual(len(holds), 11)
            for r in holds:
                self.assertEqual(len(r["boot"]), HEADS)
                self.assertTrue(set(r["boot"]) <= {0, 1})
            coins = [c for r in holds for c in r["boot"]]
            self.assertTrue(0 < sum(coins) < len(coins))
            self.assertEqual([r["boot"] for r in holds],
                             [r["boot"] for r in again if r["type"] == "hold"])   # seeded
            for j in (1, 2):
                self.assertEqual([h.boot for h in tr.holds[j]],
                                 [r["boot"] for r in holds if r["level"] == j])
            w = TW.decode(Path(tr.args.weights).read_bytes())
            self.assertEqual((w.heads, len(w.nets)), (HEADS, 1 + (ACTING - 1) * HEADS))
            levels = [r for r in log if r["type"] == "levels"][0]
            self.assertEqual((levels["heads"], levels["head_prior_scale"]), (HEADS, 1.0))
            self.assertTrue(any(r["type"] == "train_level" for r in log))
        with tempfile.TemporaryDirectory() as tmp:
            _, log = run(tmp)
            self.assertFalse(any("boot" in r for r in log if r["type"] == "hold"))
            self.assertFalse(any("heads" in r for r in log if r["type"] == "levels"))

    def test_a_head_learns_only_from_the_holds_its_coin_chose(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, _ = run_heads(tmp)
            for h in tr.holds[1]:
                h.boot = [1, 0, 0, 0]
            out = tr.model.nets[1][-1]

            def rows():
                return out.weight.detach().clone(), out.bias.detach().clone()


            def fresh():
                # Adam's momentum moves a head for a few steps after its last
                # gradient: a fresh optimiser shows this step's gradient alone.
                tr.opts[1] = torch.optim.Adam(tr.model.nets[1].parameters(), lr=float(tr.s["lr"]))
            w0, b0 = rows()
            others = [[p.detach().clone() for p in tr.model.nets[j].parameters()] for j in (0, 2)]
            body0 = tr.model.nets[1][0].weight.detach().clone()
            fresh()
            tr.slow_step(1, tr.slow_eligible(1))
            w1, b1 = rows()
            self.assertFalse(torch.equal(w0[:4], w1[:4]))            # head 0 learned
            self.assertTrue(torch.equal(w0[4:], w1[4:]))             # heads 1-3 did not
            self.assertTrue(torch.equal(b0[4:], b1[4:]))
            self.assertFalse(torch.equal(body0, tr.model.nets[1][0].weight))   # the shared body did
            for old, j in zip(others, (0, 2)):
                self.assertTrue(all(torch.equal(a, b) for a, b in zip(old, tr.model.nets[j].parameters())))
            for h in tr.holds[1]:
                h.boot = [0, 0, 0, 0]                                # nobody learns: no change
            w0, b0 = rows()
            fresh()
            tr.slow_step(1, tr.slow_eligible(1))
            self.assertTrue(torch.equal(w0, rows()[0]))

    def test_each_head_has_its_own_double_dqn_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, _ = run_heads(tmp, slow_n_step=1)
            for h in tr.holds[1]:
                h.boot = [1] * HEADS
            tr.rng.randrange = lambda n: 0                           # every draw is the first hold
            h = tr.holds[1][0]
            g = tr.gamma ** 2                                        # L1's period is 2 turns
            x1, m1 = tr.tensors([h.x1]), tr.masks([h.m1])
            with torch.no_grad():
                online = tr.model.level_scores(x1, 1)[0].masked_fill(~m1[0], float("-inf"))
                target = tr.target.level_scores(x1, 1)[0]
            want = [tr.hold_reward(1, h) + g * float(target[k, int(online[k].argmax())])
                    for k in range(HEADS)]
            r = tr.slow_step(1, tr.slow_eligible(1))
            self.assertAlmostEqual(r["y"], sum(want) / HEADS, places=9)
            self.assertGreater(max(want) - min(want), 0)              # the heads' targets differ

    def test_the_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "head_prior_scale"):
                make(tmp, plugin_config(turn_heads=HEADS))
            for bad in (-1.0, True, "1", math.nan):
                with self.assertRaisesRegex(ValueError, "head_prior_scale", msg=bad):
                    make(tmp, plugin_config(turn_heads=HEADS), head_prior_scale=bad)
            with self.assertRaisesRegex(ValueError, "head_prior_scale is a setting"):
                make(tmp, head_prior_scale=1.0)
            for bad in (0, 1.5, "4", True):
                with self.assertRaisesRegex(ValueError, "turn_heads", msg=bad):
                    make(tmp, plugin_config(turn_heads=bad), head_prior_scale=1.0)
            cfg = plugin_config(turn_heads=HEADS)
            del cfg["turn_periods"]
            args = type("A", (), {})()
            for name in ("decisions", "host_log", "log", "summary", "weights"):
                setattr(args, name, str(Path(tmp) / f"{name}.out"))
            with self.assertRaisesRegex(ValueError, "turn_periods"):
                TT.TurnTrainer(args, base.settings(head_prior_scale=1.0), cfg)
        for start in (1, 8):
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(SystemExit, msg=start):
                    run_heads(tmp, start_heads=start)
        with tempfile.TemporaryDirectory() as tmp:
            tr = make(tmp)
            base.write(tr.args.decisions, [{"type": "turn_start", "arch": "vdn", "acting": ACTING,
                                            "features": TW.feature_names(ACTING), "heads": HEADS}])
            with self.assertRaises(SystemExit):
                tr.ingest()
            tr.log.close()


@unittest.skipIf(torch is None, "needs torch")
class SlowLossTest(unittest.TestCase):
    """Stage 1.2: slow_loss='mse' applies MSE to deep levels while keeping L0 on Huber."""

    def test_mse_applies_to_deep_levels_only_and_keeps_grad_clip(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            tr_h = make(a, slow_loss="huber", grad_clip=10.0)
            tr_m = make(b, slow_loss="mse", grad_clip=10.0)
            x0 = torch.zeros(4, tr_h.model.n_in, dtype=torch.float64)
            act = torch.zeros(4, dtype=torch.long)
            y = torch.full((4,), 5.0, dtype=torch.float64)      # |q - y| = 5 >> huber=1
            # L0 (level 0): both use huber_loss identically
            r0_h = tr_h.level_step(0, x0, act, y)
            r0_m = tr_m.level_step(0, x0, act, y)
            self.assertAlmostEqual(r0_h["loss"], r0_m["loss"], places=12)
            # Deep level 1: huber(5, delta=1) = 4.5 vs mse(5) = 25.0
            r1_h = tr_h.level_step(1, x0, act, y)
            r1_m = tr_m.level_step(1, x0, act, y)
            self.assertAlmostEqual(r1_h["loss"], 4.5, places=9)
            self.assertAlmostEqual(r1_m["loss"], 25.0, places=9)
            self.assertGreater(r1_m["grad_norm"], r1_h["grad_norm"])
            tr_h.log.close()
            tr_m.log.close()

    def test_slow_loss_logging_and_refusals(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            _, log_h = run(a)
            _, log_m = run(b, slow_loss="mse")
            lev_h = next(r for r in log_h if r["type"] == "levels")
            lev_m = next(r for r in log_m if r["type"] == "levels")
            self.assertNotIn("slow_loss", lev_h)
            self.assertEqual(lev_m["slow_loss"], "mse")
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("l1", "MAE", 1, None, True):
                with self.assertRaisesRegex(ValueError, "slow_loss", msg=bad):
                    make(tmp, slow_loss=bad)


@unittest.skipIf(torch is None, "needs torch")
class TargetRungsTrainerTest(unittest.TestCase):
    """Stage 2 end-to-end trainer test: RLTW0003 export, calibrated physics
    prior, Thompson sampling, Bill_clean per-turn mean holds, and refusals."""

    def _run_tr(self, tmp, *, cfg_extra=None, host=None, applied_override=None, **settings_extra):
        from tests import test_level_bill3 as lb3t
        acting = 4
        nl = lb3t.NL
        cfg = plugin_config(
            turn_acting=acting,
            turn_periods="1:2:4:4",
            turn_m_rungs="0.5:0.7071067811865476:1:1.4142135623730951:2",
            turn_target_rungs=1,
            **(cfg_extra or {}),
        )
        names = TW.feature_names(acting)
        rungs_seq = [1.0, 1.0, 1.4142135623730951, 2.0]
        C = [float(v) for v in lb3t.dbt.TARGETS]
        B = [float(v) for v in lb3t.dbt.START]
        lines = []
        for t in range(TURNS):
            final = t == TURNS - 1
            rm = [1.0] * nl
            rm[2] = rungs_seq[(t // 4) % len(rungs_seq)]
            am = list(rm)
            if applied_override is not None:
                applied_override(t, rm, am)
            sx = [[0.0] * TW.N_SLOW] + [[0.4, 0.1, 0.8 + 0.01 * t, 0.7, 0.6] for _ in range(1, acting)]
            line = {
                "type": "turn", "t": t, "op0": t * base.TURN, "op1": (t + 1) * base.TURN,
                "final": int(final),
                "x": {n: (0.1 if n == "scan_share" else 0.01 * ((i * 7 + t) % 13))
                      for i, n in enumerate(names)},
                "masks": [[1, 1, 0, 1]] * nl,
                "owed": [0.0] * nl, "mid_applies": 0, "inflow": [0] * nl,
                "B": B, "C": C, "applied_m": am, "rung_m": rm,
                "applied_k": 4,
                "decided": [1, int(t % 2 == 1), int(t % 4 == 3), int(t % 4 == 3)] + [1] * (nl - 4),
                "slow_x": sx,
                "level_reads": {k: [(i + 1) * (t + 2) * (n + 1) for n in range(nl)]
                                for i, k in enumerate(READ_KEYS)},
            }
            if not final:
                line.update({"action": ["hold"] * nl, "set": 0, "explored": -1, "eps": 0.1})
            lines.append(line)
        s_kw = dict(level_bill3=1, level_bill3_a4="none", level_bill3_a3=0,
                    level_bill3_owed="capped", level_bill3_m_scope="local",
                    level_bill3_l1_m0_baseline_turns=4, deep_ts_turns=4,
                    push_every_turns=2, min_replay=4)
        s_kw.update(settings_extra)
        tr = make(tmp, cfg=cfg, **s_kw)
        base.write(tr.args.host_log, host if host is not None else lb3t.live_host_log())
        base.write(tr.args.decisions, [{"type": "turn_start", "arch": "vdn", "acting": acting,
                                        "features": names, "target_rungs": 1}]
                   + lines + [{"type": "stop"}])
        tr.step()
        tr.finish("plugin stop")
        log = [json.loads(line) for line in Path(tr.args.log).read_text().splitlines()]
        return tr, log

    def test_end_to_end_exports_rltw0003_and_trains_deep_ts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = self._run_tr(tmp)
            raw = Path(tr.args.weights).read_bytes()
            self.assertEqual(raw[:8], TW.MAGIC_V3)
            w = TW.decode(raw)
            self.assertEqual((w.arch, w.acting, w.heads, len(w.nets)), (1, 4, 1, 1))
            self.assertIsNotNone(w.deep_rungs)
            self.assertEqual(len(w.deep_rungs), 3)
            for dm in w.deep_rungs:
                self.assertEqual(len(dm.bias), 5)
                self.assertTrue(all(math.isfinite(v) for v in dm.bias))
                self.assertTrue(all(math.isfinite(v) for row in dm.w for v in row))
            # L0 trained via DQN; deep levels did NOT run PyTorch MLP steps
            self.assertGreater(tr.steps, 0)
            self.assertEqual(tr.level_steps[1:], [0, 0, 0])
            # Holds recorded per-turn bill and actual held rung index
            holds = [r for r in log if r["type"] == "hold"]
            self.assertTrue(holds)
            for h in holds:
                self.assertIn("r_held", h)
                self.assertAlmostEqual(h["bill_per_turn"], h["bill_total"] / h["turns"], places=12)
                self.assertEqual(len(h["slow_x"]), TW.N_SLOW)
            # Thompson redraws fired and levels summary carries Stage 2 metadata
            ts_lines = [r for r in log if r["type"] == "deep_ts"]
            self.assertTrue(ts_lines)
            self.assertTrue(any(r["drew"] == 1 for r in ts_lines))
            levels = next(r for r in log if r["type"] == "levels")
            self.assertEqual(levels["target_rungs"], 1)
            self.assertEqual(levels["deep_ts_turns"], 4)

    def test_with_live_read_model_prior(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = self._run_tr(tmp, deep_prior_read_model=1, deep_prior_horizon=16)
            self.assertIsNotNone(tr.prior_rm)
            raw = Path(tr.args.weights).read_bytes()
            self.assertEqual(raw[:8], TW.MAGIC_V3)
            w = TW.decode(raw)
            self.assertEqual(len(w.deep_rungs), 3)
            levels = next(r for r in log if r["type"] == "levels")
            self.assertEqual(levels["deep_prior_read_model"], 1)
            self.assertEqual(levels["deep_prior_horizon"], 16)

    def test_push_between_ts_redraws_stays_synced_and_uses_end_of_turn_targets(self):
        """Regression for (1) push_due && !ts_due with push_every_turns=5,
        deep_ts_turns=8: non-redraw pushes keep delta_theta aligned with newly
        frozen slow_mean/slow_scale/lspread/prior without extra TS draws; and
        (2) last_prior_ctx['C'] reflects line.t's applied_m, not prev's."""
        from tests import test_level_bill3 as lb3t
        with tempfile.TemporaryDirectory() as tmp:
            push_snaps = []
            orig_push = LB.LevelBillsTrainer.push

            def spy_push(self_tr):
                orig_push(self_tr)
                w_now = TW.decode(Path(self_tr.args.weights).read_bytes())
                snap = {"t": self_tr.last_prior_ctx["t"], "version": self_tr.version, "levels": {}}
                for j in self_tr.b3_levels:
                    lr = self_tr.deep_learners[j]
                    dm = w_now.deep_rungs[j - 1]
                    b_exp, w_exp = lr.export_params(self_tr.prior_score[j])
                    # Refitting with redraw=False right at push time must be bit-identical
                    z_before = None if lr._z is None else [z.copy() for z in lr._z]
                    lr.sync(self_tr.prior_money_pt[j], self_tr.lspread[j],
                            self_tr.slow_mean[j], self_tr.slow_scale[j],
                            float(self_tr.s["clip"]), redraw=False)
                    b_refit, w_refit = lr.export_params(self_tr.prior_score[j])
                    snap["levels"][j] = {
                        "draws": lr.draws,
                        "mean_ok": dm.mean == self_tr.slow_mean[j],
                        "scale_ok": dm.scale == self_tr.slow_scale[j],
                        "bias_match": dm.bias == b_exp == b_refit,
                        "w_match": dm.w == w_exp == w_refit,
                        "z": z_before,
                    }
                push_snaps.append(snap)

            LB.LevelBillsTrainer.push = spy_push
            try:
                tr, log = self._run_tr(tmp, push_every_turns=5, deep_ts_turns=8,
                                       deep_ts_scale=0.5)
            finally:
                LB.LevelBillsTrainer.push = orig_push
            # Pushes fire on t=5, 8 (ts), 10 (non-ts), 15 (non-ts), 16 (ts);
            # deep_ts fires ONLY at t=8 and t=16 (draws == 2 per level).
            ts_turns = sorted({r["t"] for r in log if r["type"] == "deep_ts"})
            self.assertEqual(ts_turns, [8, 16])
            self.assertEqual([s["t"] for s in push_snaps], [5, 8, 10, 15, 16])
            for s in push_snaps:
                for j, info in s["levels"].items():
                    self.assertTrue(info["mean_ok"], (s["t"], j))
                    self.assertTrue(info["scale_ok"], (s["t"], j))
                    self.assertTrue(info["bias_match"], (s["t"], j))
                    self.assertTrue(info["w_match"], (s["t"], j))
            # Cold start at t=5 (before first redraw at t=8): draws==0, _z is None
            for j in tr.b3_levels:
                self.assertEqual(push_snaps[0]["levels"][j]["draws"], 0)
                self.assertIsNone(push_snaps[0]["levels"][j]["z"])
            # Between t=8 and t=15 (t=10 and t=15 are push_due && !ts_due):
            # draws stays 1 and pinned _z is bit-identical to t=8!
            for j in tr.b3_levels:
                z8 = push_snaps[1]["levels"][j]["z"]
                self.assertIsNotNone(z8)
                for idx in (2, 3):  # t=10, t=15
                    self.assertEqual(push_snaps[idx]["levels"][j]["draws"], 1)
                    for za, zb in zip(z8, push_snaps[idx]["levels"][j]["z"]):
                        self.assertEqual(za.tolist(), zb.tolist())
                self.assertEqual(push_snaps[4]["levels"][j]["draws"], 2)
        # Explicitly verify last_prior_ctx["C"] uses line.t's applied_m when
        # applied_m changes between prev.t and line.t (t=8, 12, 16).
        with tempfile.TemporaryDirectory() as tmp:
            seen_diff = []
            orig = LB.LevelBillsTrainer.bill3_turn

            def spy(self_tr, prev, line, price, reads):
                orig(self_tr, prev, line, price, reads)
                if self_tr.applied[line.t] != self_tr.applied[prev.t]:
                    seen_diff.append((line.t, list(self_tr.last_prior_ctx["C"]),
                                      LB.targets(lb3t.dbt.TARGETS, self_tr.applied[line.t]),
                                      LB.targets(lb3t.dbt.TARGETS, self_tr.applied[prev.t])))

            orig_fn = LB.LevelBillsTrainer.bill3_turn
            LB.LevelBillsTrainer.bill3_turn = spy
            try:
                self._run_tr(tmp, push_every_turns=5, deep_ts_turns=8)
            finally:
                LB.LevelBillsTrainer.bill3_turn = orig_fn
            self.assertTrue(seen_diff)
            for t, got_c, want_c, stale_c in seen_diff:
                self.assertEqual(got_c, want_c, f"turn {t}")
                self.assertNotEqual(got_c, stale_c, f"turn {t}")

    def test_target_rungs_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Stray Stage 2 keys rejected when turn_target_rungs is 0
            with self.assertRaisesRegex(ValueError, "turn_target_rungs 1"):
                make(tmp, deep_ts_turns=16)
            # Missing level_bill3 1 rejected
            cfg = plugin_config(turn_target_rungs=1)
            with self.assertRaisesRegex(ValueError, "level_bill3 1"):
                make(tmp, cfg=cfg)
            # Bad parameter values rejected
            for bad in (dict(deep_prior_horizon=0), dict(deep_prior_merge=2),
                        dict(deep_prior_read_model=2), dict(deep_ts_turns=0),
                        dict(deep_ts_scale=-0.1), dict(deep_ts_obs_std=0.0),
                        dict(deep_ts_prior_prec=-1.0), dict(deep_ts_slope_prec=0.0),
                        dict(deep_spread_mode="median"), dict(deep_res_bill="plain"),
                        dict(deep_res_stay_only=2), dict(deep_ts_use_slow_features=2),
                        dict(deep_slow_min_scale=-0.01), dict(deep_ts_eff_turns=-1),
                        dict(deep_ts_decay_turns=-1), dict(deep_refresh_turns=-1)):
                with self.assertRaises(ValueError, msg=bad):
                    make(tmp, cfg=cfg, level_bill3=1, **bad)
            for stray_kw in (dict(deep_spread_mode="local"), dict(deep_res_bill="flow"),
                             dict(deep_res_stay_only=1), dict(deep_ts_use_slow_features=0),
                             dict(deep_refresh_turns=16)):
                with self.assertRaisesRegex(ValueError, "turn_target_rungs 1"):
                    make(tmp, **stray_kw)
            # Combining deep_prior_read_model=1 with level_bill3_a4="model" rejected
            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                make(tmp, cfg=cfg, level_bill3=1, level_bill3_a4="model",
                     read_model_live=1, read_model_turns=20, deep_prior_read_model=1)

    def test_stage2_residual_fixes_end_to_end(self):
        """Verify local diff spread, flow-only stay filtering (skipping rung
        changes and glides), intercept-only zero slopes, slow scale floor, and
        decoupled deep_refresh_turns (L0 keeps pushing every 2 turns while deep
        weights stay bit-identical between refreshes)."""
        with tempfile.TemporaryDirectory() as tmp:
            push_snaps = []
            orig_push = LB.LevelBillsTrainer.push

            def spy_push(self_tr):
                orig_push(self_tr)
                w_now = TW.decode(Path(self_tr.args.weights).read_bytes())
                push_snaps.append((
                    self_tr.last_prior_ctx["t"],
                    self_tr.version,
                    [(list(dm.mean), list(dm.scale), list(dm.bias), [list(r) for r in dm.w])
                     for dm in w_now.deep_rungs],
                ))

            LB.LevelBillsTrainer.push = spy_push
            try:
                tr, log = self._run_tr(
                    tmp,
                    push_every_turns=2,
                    deep_ts_turns=8,
                    deep_refresh_turns=8,
                    deep_ts_scale=0.25,
                    deep_ts_prior_prec=2.0,
                    deep_spread_mode="local",
                    deep_res_bill="flow",
                    deep_res_stay_only=1,
                    deep_ts_use_slow_features=0,
                    deep_slow_min_scale=0.05,
                    deep_ts_eff_turns=16,
                    deep_ts_decay_turns=96,
                )
            finally:
                LB.LevelBillsTrainer.push = orig_push

            # Intercept-only: every deep level exports zero slope weights on every push
            for t_push, _, deep_models in push_snaps:
                for mean, scale, bias, wmat in deep_models:
                    self.assertEqual(wmat, [[0.0] * TW.N_SLOW for _ in range(5)], f"t={t_push}")
                    self.assertTrue(all(s >= 0.05 for s in scale), f"scale floor violated at t={t_push}: {scale}")

            # Warmup refreshes at first push (t=2); t=4, 6 stay bit-identical to t=2;
            # t=8 refreshes; t=10, 12, 14 stay bit-identical to t=8; t=16 refreshes.
            by_t = {t_p: dm for t_p, _, dm in push_snaps}
            self.assertIn(2, by_t)
            self.assertIn(8, by_t)
            for mid_t in (4, 6):
                if mid_t in by_t:
                    self.assertEqual(by_t[mid_t], by_t[2], f"deep weights drifted at non-refresh t={mid_t}")
            for mid_t in (10, 12, 14):
                if mid_t in by_t:
                    self.assertEqual(by_t[mid_t], by_t[8], f"deep weights drifted at non-refresh t={mid_t}")

            # Flow-only & stay-only filtering on L2 (which changes rungs at t=8, 12, 16)
            holds_l2 = [r for r in log if r["type"] == "hold" and r["level"] == 2]
            self.assertTrue(holds_l2)
            for h in holds_l2:
                self.assertAlmostEqual(h["res_bill_per_turn"], (h["R"] + h["M"]) / h["turns"], places=12)
            # Some L2 holds changed rungs -> must be excluded (res_used == 0)
            self.assertTrue(any(h["res_used"] == 0 for h in holds_l2))
            self.assertEqual(len(tr.deep_learners[2].holds), sum(h["res_used"] for h in holds_l2))
            # L1 never changes rungs -> all settled stays used
            holds_l1 = [r for r in log if r["type"] == "hold" and r["level"] == 1]
            self.assertTrue(all(h["res_used"] == 1 for h in holds_l1))
            self.assertEqual(len(tr.deep_learners[1].holds), len(holds_l1))

            # Levels finish record logs every non-default Stage 2 setting
            levels = next(r for r in log if r["type"] == "levels")
            self.assertEqual(levels["deep_spread_mode"], "local")
            self.assertEqual(levels["deep_res_bill"], "flow")
            self.assertEqual(levels["deep_res_stay_only"], 1)
            self.assertEqual(levels["deep_ts_use_slow_features"], 0)
            self.assertEqual(levels["deep_slow_min_scale"], 0.05)
            self.assertEqual(levels["deep_ts_eff_turns"], 16.0)
            self.assertEqual(levels["deep_ts_decay_turns"], 96.0)
            self.assertEqual(levels["deep_refresh_turns"], 8)

    def test_stay_only_skips_gliding_holds_even_on_same_rung(self):
        """Even when rung_m stays unchanged across a hold [t0, t1], any turn
        t in [t0, t1) where applied_m != rung_m (mid-glide or order clamp) must
        be marked res_used == 0 and excluded from RungThompsonLearner."""
        def glide_l1_at_t5(t, rm, am):
            if t == 5:
                am[1] = 0.85  # L1 hold [5, 7] has rung_m == 1.0 but applied_m[5] == 0.85

        with tempfile.TemporaryDirectory() as tmp:
            tr, log = self._run_tr(
                tmp,
                applied_override=glide_l1_at_t5,
                deep_res_bill="flow",
                deep_res_stay_only=1,
                deep_spread_mode="local",
                deep_ts_use_slow_features=0,
            )
            holds_l1 = [r for r in log if r["type"] == "hold" and r["level"] == 1]
            glide_hold = next(h for h in holds_l1 if h["t0"] == 5 and h["t1"] == 7)
            self.assertEqual(glide_hold["res_used"], 0)
            other_holds = [h for h in holds_l1 if not (h["t0"] == 5 and h["t1"] == 7)]
            self.assertTrue(all(h["res_used"] == 1 for h in other_holds))
            self.assertEqual(len(tr.deep_learners[1].holds), len(other_holds))

    S2V2 = dict(deep_prior_merge_mode="v2", deep_prior_cap=3.0, deep_warmup_turns=6,
                deep_ts_require_signal=1, deep_ts_joint=1, deep_res_bill="flow_own_owed",
                deep_ts_use_slow_features=0, deep_res_stay_only=1, deep_spread_mode="local",
                deep_ts_scale=0.25, deep_ts_eff_turns=16, deep_ts_decay_turns=96)

    def test_s2v2_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = plugin_config(turn_acting=4, turn_periods="1:2:4:4",
                                turn_m_rungs="0.5:0.7071067811865476:1:1.4142135623730951:2",
                                turn_target_rungs=1)
            for stray in (dict(deep_prior_merge_mode="v2"), dict(deep_prior_cap=3.0),
                          dict(deep_warmup_turns=32), dict(deep_ts_require_signal=1),
                          dict(deep_ts_joint=1)):
                with self.assertRaisesRegex(ValueError, "turn_target_rungs 1", msg=stray):
                    make(tmp, **stray)
            ok = dict(level_bill3=1, level_bill3_owed="capped", deep_ts_use_slow_features=0)
            for bad in (dict(deep_prior_merge_mode="v3"), dict(deep_prior_cap=-1.0),
                        dict(deep_prior_cap=float("inf")), dict(deep_warmup_turns=-1),
                        dict(deep_warmup_turns=1.5), dict(deep_ts_require_signal=2),
                        dict(deep_ts_joint=2), dict(deep_ts_joint=1, deep_ts_use_slow_features=1)):
                with self.assertRaises(ValueError, msg=bad):
                    make(tmp, cfg=cfg, **{**ok, **bad})
            # flow_own_owed needs the capped ledgers
            with self.assertRaisesRegex(ValueError, "capped"):
                make(tmp, cfg=cfg, level_bill3=1, deep_res_bill="flow_own_owed")

    def test_s2v2_end_to_end(self):
        """All s2v2 settings together: the run trains and exports; the deep
        biases stay native through the warmup; holds carry their own owed
        charge (own ledger entry only) and their stored prior; the v2 push
        telemetry and the levels summary are written."""
        from tests import test_level_bill3 as lb3t
        with tempfile.TemporaryDirectory() as tmp:
            pushes = []
            orig_push = LB.LevelBillsTrainer.push

            def spy_push(self_tr):
                orig_push(self_tr)
                pushes.append((self_tr.last_prior_ctx["t"] if self_tr.last_prior_ctx else None,
                               {j: self_tr.deep_learners[j].export_params(self_tr.prior_score[j])[0]
                                for j in self_tr.b3_levels}))

            LB.LevelBillsTrainer.push = spy_push
            try:
                tr, log = self._run_tr(tmp, deep_refresh_turns=4, **self.S2V2)
            finally:
                LB.LevelBillsTrainer.push = orig_push
            self.assertTrue(pushes)
            for t, biases in pushes:
                if t is not None and t < 6:
                    for j, b in biases.items():
                        self.assertEqual(b, [0.0] * 5, f"turn {t} level {j}")
            # no deep refresh before the warmup ends
            self.assertTrue(all(r["t"] >= 6 for r in log if r.get("type") == "deep_ts"))
            # holds: res = (R + M + own dA1) / turns, own entry only
            holds = [r for r in log if r.get("type") == "hold" and "dA1_own" in r]
            self.assertTrue(holds)
            for h in holds:
                j = h["level"]
                own = sum(LB.own_dA1(tr.b3_turns[j][tt], j) for tt in range(h["t0"] + 1, h["t1"] + 1))
                self.assertAlmostEqual(h["dA1_own"], own, places=9)
                self.assertAlmostEqual(h["res_bill_per_turn"], (h["R"] + h["M"] + own) / h["turns"], places=9)
                self.assertIn("prior_pt_stored", h)
            idx = {j: lb3t.LB3.ledger_levels(j).index(j) for j in (1, 2, 3)}
            self.assertEqual(idx, {1: 0, 2: 1, 3: 1})
            # stored prior on each learner hold equals the prior in force when it closed
            for j, lr in tr.deep_learners.items():
                self.assertEqual(len(lr.holds),
                                 sum(1 for r in log if r.get("type") == "hold" and r["level"] == j
                                     and r["res_used"] == 1))
            push_recs = [r for r in log if r.get("type") == "push" and "merged_out" in r]
            self.assertTrue(push_recs)
            self.assertIn("sat", push_recs[-1])
            ts = [r for r in log if r.get("type") == "deep_ts"]
            self.assertTrue(ts)
            for r in ts:
                self.assertIn("prior_raw", r)
                self.assertIn("guarded", r)
                self.assertTrue(all(abs(v) <= 3.0 for v in r["prior_score"]))
                if r["drew"]:
                    self.assertEqual(r["post_mean"][2], 0.0)       # native offset fixed at 0
            lev = [r for r in log if r.get("type") == "levels"][-1]
            for k, v in (("deep_prior_merge_mode", "v2"), ("deep_prior_cap", 3.0),
                         ("deep_warmup_turns", 6), ("deep_ts_require_signal", 1), ("deep_ts_joint", 1)):
                self.assertEqual(lev[k], v)
            self.assertTrue(Path(tr.args.weights).exists())

    def test_settings_validation_v2(self):
        from learner import level_bills as LB_
        # L0 keys: stray without turn_l0_target_rungs 1, then value checks
        for stray in (dict(l0_prior_cap_anchor="best"), dict(l0_ts_huber_delta=3.0)):
            with self.assertRaisesRegex(ValueError, "turn_l0_target_rungs 1"):
                LB_.l0_ts_settings(stray, False)
        for bad in (dict(l0_prior_cap_anchor="top"), dict(l0_prior_cap_anchor=1),
                    dict(l0_ts_huber_delta=-1.0), dict(l0_ts_huber_delta=float("nan")),
                    dict(l0_ts_huber_delta=True)):
            with self.assertRaises(ValueError, msg=bad):
                LB_.l0_ts_settings(bad, True)
        # defaults stay out of the dict (and so out of the levels record)
        self.assertNotIn("l0_prior_cap_anchor", LB_.l0_ts_settings({}, True))
        self.assertNotIn("l0_ts_huber_delta", LB_.l0_ts_settings(
            {"l0_prior_cap_anchor": "zero", "l0_ts_huber_delta": 0.0}, True))
        got = LB_.l0_ts_settings({"l0_prior_cap_anchor": "best", "l0_ts_huber_delta": 3}, True)
        self.assertEqual((got["l0_prior_cap_anchor"], got["l0_ts_huber_delta"]), ("best", 3.0))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = plugin_config(turn_acting=4, turn_periods="1:2:4:4",
                                turn_m_rungs="0.5:0.7071067811865476:1:1.4142135623730951:2",
                                turn_target_rungs=1)
            for stray in (dict(deep_prior_cap_anchor="best"), dict(deep_prior_read_closed="actual")):
                with self.assertRaisesRegex(ValueError, "turn_target_rungs 1", msg=stray):
                    make(tmp, **stray)
            ok = dict(level_bill3=1, level_bill3_owed="capped", deep_ts_use_slow_features=0)
            for bad in (dict(deep_prior_cap_anchor="top"), dict(deep_prior_cap_anchor=1),
                        dict(deep_prior_read_closed="v3"),
                        dict(deep_prior_read_closed="actual", deep_prior_read_model=0),
                        dict(deep_prior_read_closed="actual")):          # read model off by default
                with self.assertRaises(ValueError, msg=bad):
                    make(tmp, cfg=cfg, **{**ok, **bad})

    def test_deep_best_anchor_and_actual_closed_form_end_to_end(self):
        """Legacy kit: no new keys in the levels record. New keys: recorded, scores
        in [-cap, 0] on legal rungs, prior_money_pt zero at the native rung."""
        with tempfile.TemporaryDirectory() as tmp:
            tr0, log0 = self._run_tr(tmp, deep_refresh_turns=4, **self.S2V2)
        lev0 = [r for r in log0 if r.get("type") == "levels"][-1]
        for k in ("deep_prior_cap_anchor", "deep_prior_read_closed"):
            self.assertNotIn(k, lev0)
        self.assertEqual((tr0.deep_prior_cap_anchor, tr0.deep_prior_read_closed), ("zero", "fixed"))
        with tempfile.TemporaryDirectory() as tmp:
            tr, log = self._run_tr(tmp, deep_refresh_turns=4, deep_prior_cap_anchor="best",
                                   deep_prior_read_model=1, deep_prior_read_closed="actual", **self.S2V2)
        lev = [r for r in log if r.get("type") == "levels"][-1]
        self.assertEqual((lev["deep_prior_cap_anchor"], lev["deep_prior_read_closed"]), ("best", "actual"))
        self.assertEqual(tr.prior_rm.closed, "actual")
        ts = [r for r in log if r.get("type") == "deep_ts"]
        self.assertTrue(ts)
        for r in ts:
            self.assertTrue(all(-3.0 <= v <= 0.0 for v in r["prior_score"]))
        for j in tr.b3_levels:
            self.assertEqual(tr.prior_money_pt[j][tr.native_rung], 0.0)

    def test_zero_signal_guard_holds_native(self):
        """With no prior signal, nothing merged out and no scans, a redraw
        exports native (delta 0) instead of a Thompson draw."""
        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            orig = LB.LevelBillsTrainer.update_deep_target_rungs

            def spy(self_tr, t, redraw):
                for j in self_tr.b3_levels:
                    self_tr.merge_tracker.sout_tot[j] = 0.0          # nothing merged out yet
                if self_tr.last_prior_ctx is not None:
                    self_tr.last_prior_ctx["scan_share"] = 0.0
                orig(self_tr, t, redraw)
                calls.append(t)

            LB.LevelBillsTrainer.update_deep_target_rungs = spy
            try:
                tr, log = self._run_tr(tmp, deep_refresh_turns=4, deep_prior_read_model=0,
                                       deep_prior_merge=1, **self.S2V2)
            finally:
                LB.LevelBillsTrainer.update_deep_target_rungs = orig
            self.assertTrue(calls)
            # gated levels (j < n) have no merge prior; the bottom level is not gated
            ts = [r for r in log if r.get("type") == "deep_ts" and r["prior_score"] == [0.0] * 5]
            self.assertTrue(ts)
            for r in ts:
                self.assertEqual(r["guarded"], 1)
                self.assertEqual(r["drew"], 0)
                self.assertEqual(r["bias"], [0.0] * 5)


if __name__ == "__main__":
    unittest.main()
