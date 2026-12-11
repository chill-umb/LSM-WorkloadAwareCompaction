"""check_turn_run.py on a synthetic turn arm: the pushes counted, the
plugin's logged scores recomputed from the archived weights of their version
(ARCH-6), a changed score or greedy choice failing it, a score that is not
finite failing ARCH-1, the L0 bill's records (turn_l0_bill) checked both
ways, the per-level read log (level_reads) checked against the host log,
and the SetOptions price measured from the calls' wall time."""
import importlib.util
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

PIPELINE = Path(__file__).resolve().parents[1]
ROOT = PIPELINE.parents[1]
sys.path.insert(0, str(ROOT / "rl_agent"))
from learner import turn_weights as TW  # noqa: E402

spec = importlib.util.spec_from_file_location("check_turn_run",
                                              PIPELINE / "lib" / "check_turn_run.py")
check37 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check37)

ACTING = 5
N_IN = len(TW.feature_names(ACTING))


def net(version, seed, spread=1.0, acting=ACTING):
    n_in = len(TW.feature_names(acting))

    def v(i, j):
        return round(math.sin(seed * (3 * i + 7 * j + 1)) * 0.3, 6)
    layers = [([[v(r, c) for c in range(n_in)] for r in range(6)], [v(r, 99) for r in range(6)]),
              ([[v(r + 50, c) for c in range(6)] for r in range(1 + 4 * acting)],
               [v(r, 77) for r in range(1 + 4 * acting)])]
    return TW.TurnWeights(version=version, arch=0, acting=acting, clip=5.0,
                          mean=[0.0] * n_in, scale=[1.0] * n_in,
                          nets=[TW.Net(list(range(n_in)), layers)], spread=spread)


# Cost model 2's plugin keys at round prices, for the L0 bill's check.
KINDS = ("flush", "l0", "deep", "move")
TYPES = ("probe", "block", "seek", "reopen", "step", "iblock", "memtable",
         "get0", "scan0", "put")
CM2 = {"cost_model": 2, "c_w": 2.0, "c_f": 100.0, "c_blk": 1000.0, "c_sk": 2000.0,
       "c_open": 5000.0, "c_s": 0.001, "q_bar": 1000.0, "beta_w": 1.0, "beta_r": 2.5,
       "beta_s": 1.0, "c_cr": 0.5, "c_st": 10.0, "c_ib": 0.0, "c_mt": 20.0,
       "c_get0": 30.0, "c_sc0": 40.0, "c_put": 50.0, "p_dev": 1e9, "lambda": 0.25,
       "n_win": 1000, **{f"c_job_{k}": 1000.0 for k in KINDS},
       **{f"kappa_b_{x}": 1e-9 for x in TYPES},
       **{f"kappa_j_{x}_{k}": 0.0 for x in TYPES for k in KINDS}}


def l0_read(t):
    return {"probes": 700 + t, "filter_passes": 30, "filter_hits": 9, "seeks": 50 + t,
            "get_reopens": 2, "iter_reopens": 1, "reopen_nanos": 12345, "hidden_steps": 40,
            "l1_hidden_steps": 60}


def bill_read(t):
    n = l0_read(t)
    return CM2["beta_r"] * (100.0 * n["probes"] + 1000.0 * n["filter_passes"] +
                            2000.0 * n["seeks"] + 5000.0 * (n["get_reopens"] + n["iter_reopens"]) +
                            10.0 * (n["hidden_steps"] + n["l1_hidden_steps"]))


LR_KEYS = check37.level_reads.KEYS
LEVELS = 3


def reads_block(t, bill=False):
    """Turn t's level_reads block over LEVELS levels; with the L0 bill, its
    L0 entries and L1's hidden steps are l0_read(t)'s, as the plugin's are."""
    block = {key: [(k + 1) * (i + 1) * (t + 2) for i in range(LEVELS)]
             for k, key in enumerate(LR_KEYS)}
    if bill:
        for key in LR_KEYS:
            block[key][0] = l0_read(t)[key]
        block["hidden_steps"][1] = l0_read(t)["l1_hidden_steps"]
    return block


def write_arm(root: Path, tamper=None, prior=None, bill=None, reads=None):
    """prior: the L0 prior's four values (J per turn) on every line, with
    the weights' spread 2, as the plugin logs them with turn_prior 1. bill:
    an L0-only arm (turn_acting 1) with turn_l0_bill `bill`; with 1, its
    turn lines carry l0_read and the trainer's lines the bill, as the plugin
    and the trainer log them. reads: the config's level_reads; with it set,
    the lines are turns [1000 t, 1000 (t + 1)) from the start (op 0) and a
    final line at the drain (6000-6500), and with 1 each carries its
    reads_block and host_log.jsonl's measure_start..drain_start counters
    are their totals."""
    acting = ACTING if bill is None else 1
    n_in = len(TW.feature_names(acting))
    (root / "weights").mkdir(parents=True)
    spread = 2.0 if prior else 1.0
    nets = {v: net(v, 0.3 + 0.2 * v, spread, acting) for v in (1, 2)}
    for v, w in nets.items():
        (root / "weights" / f"turn.v{v}.bin").write_bytes(TW.encode(w))
    config = {"mode": "turn", "turn_arch": "factored", "turn_acting": acting}
    if bill is not None:
        config.update(CM2, turn_l0_bill=bill)
    if reads is not None:
        config["level_reads"] = reads
    (root / "plugin_config.json").write_text(json.dumps(config))
    names = TW.feature_names(acting)
    lines = [{"type": "start", "mode": "turn"},
             {"type": "turn_weights", "version": 1, "arch": "factored"},
             {"type": "turn_weights", "version": 2, "arch": "factored"}]
    masks = [[1, 1, 1, 1], [1, 0, 1, 1], [1, 1, 0, 0], [1, 0, 0, 0], [1, 0, 0, 0]]
    trainer = [{"type": "train", "t": 4, "loss": 0.5}]
    for t in range(6):
        x = [0.1 * ((i * 5 + t) % 9) - 0.3 for i in range(n_in)]
        v = 0 if t == 0 else 1 if t < 3 else 2
        scores = TW.forward(nets[v], x) if v else [[0.0] * 4 for _ in range(acting)]
        acted = [list(level) for level in scores]
        if prior:
            acted[0] = [a - b / spread for a, b in zip(acted[0], prior)]
        line = {"type": "turn", "t": t, "final": 0, "weights": v,
                "x": dict(zip(names, x)), "masks": masks, "scores": scores,
                "greedy": check37.greedy(acted, masks)}
        if prior:
            line.update(prior=list(prior), prior_spread=spread if v else 1.0)
        if bill:
            line["l0_read"] = l0_read(t)
        if reads is not None:
            line.update(op0=1000 * t, op1=1000 * (t + 1))
        if reads:
            line["level_reads"] = reads_block(t, bool(bill))
        if t and bill is not None:
            record = {"type": "turn", "t": t, "J": 1e6, "J_reward": 1e6}
            if bill:
                record.update(bill_read=bill_read(t), bill_merge=3e5 * (t % 2),
                              J_reward=bill_read(t) + 3e5 * (t % 2))
            trainer.append(record)
        if tamper:
            tamper(line)
        lines.append(line)
        lines.append({"type": "apply", "ok": 1, "apply_us": 1000 + 100 * t})
    if reads is not None:
        lines[0].update(op=0, num_levels=LEVELS)
        final = {"type": "turn", "t": 6, "final": 1, "op0": 6000, "op1": 6500,
                 "x": dict(zip(names, [0.0] * n_in)), "masks": masks}
        if bill:
            final["l0_read"] = l0_read(6)
        if reads:
            final["level_reads"] = reads_block(6, bool(bill))
        lines += [{"type": "drain", "op": 6500}, final]
        blocks = [r["level_reads"] for r in lines if "level_reads" in r]
        start = [[11] * len(LR_KEYS) for _ in range(LEVELS)]
        end = [[11 + sum(b[key][i] for b in blocks) for key in LR_KEYS]
               for i in range(LEVELS)]
        (root / "host_log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
            {"type": "header", "schema": 3},
            {"type": "stamp", "name": "measure_start", "op": 0, "levels": start},
            {"type": "stamp", "name": "drain_start", "op": 6500, "levels": end})))
    lines.append({"type": "stop"})
    (root / "decisions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines))
    (root / "turn_trainer.jsonl").write_text("".join(json.dumps(r) + "\n" for r in trainer))
    (root / "turn_trainer_summary.json").write_text(json.dumps(
        {"weights_version": 2, "transitions": 5}))


PRICES = {"price_per_core_second": 2e-5, "c_w": 3e-14}


class CheckTurnRunTest(unittest.TestCase):
    def run_check(self, tamper=None, options_bytes=None, prior=None, bill=None, trainer=None,
                  reads=None, host=None):
        with tempfile.TemporaryDirectory() as tmp:
            write_arm(Path(tmp), tamper, prior, bill, reads)
            if host:
                host(Path(tmp) / "host_log.jsonl")
            if trainer:
                path = Path(tmp) / "turn_trainer.jsonl"
                records = [json.loads(x) for x in path.read_text().splitlines()]
                for r in records:
                    trainer(r)
                path.write_text("".join(json.dumps(r) + "\n" for r in records))
            return check37.check(Path(tmp), PRICES, options_bytes, min_pushes=2)

    def test_a_clean_run_passes_and_c_set_is_measured(self):
        report = self.run_check(options_bytes=7000)
        self.assertEqual(report["verdict"], "passed", report)
        self.assertEqual(report["checks"]["arch6"]["judged"], 5)
        c = report["checks"]["c_set"]
        self.assertEqual(c["calls"], 6)
        self.assertEqual(c["median_us"], 1250)
        self.assertAlmostEqual(c["c_set"], 1250e-6 * 2e-5 + 7000 * 3e-14)

    def test_each_defect_fails_its_check(self):
        def score(line):
            if line["t"] == 4:
                line["scores"][1][2] += 1e-6
        self.assertEqual(self.run_check(score)["failed_checks"], ["arch6"])

        def choice(line):
            if line["t"] == 2:
                line["greedy"][2] = "compact" if line["greedy"][2] == "hold" else "hold"
        self.assertEqual(self.run_check(choice)["failed_checks"], ["arch6"])

        def nan(line):
            if line["t"] == 1:
                line["scores"][0][0] = None
        self.assertIn("arch1", self.run_check(nan)["failed_checks"])

        def version(line):
            if line["t"] == 5:
                line["weights"] = 9      # no archived file
        self.assertEqual(self.run_check(version)["failed_checks"], ["arch6"])
        with tempfile.TemporaryDirectory() as tmp:
            write_arm(Path(tmp))
            report = check37.check(Path(tmp), PRICES, None, min_pushes=3)
            self.assertEqual(report["failed_checks"], ["pushes"])


    def test_the_scores_are_recomputed_with_the_runs_hold_ref(self):
        """turn_hold_ref 1 (VDN): the plugin's logged scores are move a =
        out_0 + out_a; ARCH-6 recomputes them so, and the plain reading of
        the same weights fails it."""
        acting = 2
        n_in = len(TW.feature_names(acting))

        def v(i, j):
            return round(math.sin(0.7 * (3 * i + 7 * j + 1)) * 0.3, 6)
        agents = [TW.Net(list(range(n_in)),
                         [([[v(r + k, c) for c in range(n_in)] for r in range(3)],
                           [v(r, 99 + k) for r in range(3)]),
                          ([[v(r + 50 + k, c) for c in range(3)] for r in range(4)],
                           [v(r, 77 + k) for r in range(4)])]) for k in range(acting)]
        w = TW.TurnWeights(version=1, arch=1, acting=acting, clip=5.0, mean=[0.0] * n_in,
                           scale=[1.0] * n_in, nets=agents, spread=1.0)
        names = TW.feature_names(acting)
        masks = [[1, 1, 1, 1], [1, 1, 0, 1]]
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            (archive / "turn.v1.bin").write_bytes(TW.encode(w))
            lines = []
            for t in range(4):
                x = [0.1 * ((i * 5 + t) % 9) - 0.3 for i in range(n_in)]
                scores = TW.forward(w, x, hold_ref=True)
                lines.append({"type": "turn", "t": t, "final": 0, "weights": 1,
                              "x": dict(zip(names, x)), "masks": masks, "scores": scores,
                              "greedy": check37.greedy(scores, masks)})
            on = check37.arch6(lines, archive, acting, True)
            self.assertTrue(on["passed"], on)
            self.assertEqual(on["judged"], 4)
            off = check37.arch6(lines, archive, acting)
            self.assertFalse(off["passed"])
            self.assertIn("scores differ", " ".join(off["problems"]))

    def test_heads_are_recomputed_and_their_schedule_checked(self):
        """turn_heads above 1: ARCH-6 recomputes every head's logged scores and
        the active heads' "scores" from the archived file; the heads check
        wants a valid active head per level, changes only at multiples of
        turn_head_turns, no random try below L0, and every blocked move held
        (none with the rule off). One head: no heads check."""
        acting, heads, every = 3, 2, 4
        n_in = len(TW.feature_names(acting))

        def v(i, j):
            return round(math.sin(0.9 * (3 * i + 7 * j + 1)) * 0.3, 6)

        def agent(level, k):
            view = TW.vdn_view(level, acting)
            s = 10 * level + k
            return TW.Net(view, [([[v(r + s, c) for c in range(len(view))] for r in range(3)],
                                  [v(r, 99 + s) for r in range(3)]),
                                 ([[v(r + 50 + s, c) for c in range(3)] for r in range(4)],
                                  [v(r, 77 + s) for r in range(4)])])
        nets = [agent(0, 0)] + [agent(level, k) for level in (1, 2) for k in range(heads)]
        w = TW.TurnWeights(version=1, arch=1, acting=acting, clip=5.0, mean=[0.0] * n_in,
                           scale=[1.0] * n_in, nets=nets, spread=1.0, heads=heads)
        names = TW.feature_names(acting)
        masks = [[1, 1, 1, 1], [1, 1, 0, 1], [1, 1, 0, 1]]
        config = {"turn_acting": acting, "turn_heads": heads, "turn_head_turns": every}

        def lines():
            out = []
            for t in range(1, 13):
                x = [0.1 * ((i * 5 + t) % 9) - 0.3 for i in range(n_in)]
                head = [0, (t // every) % 2, (t // every + 1) % 2]
                all_scores = TW.head_forward(w, x, hold_ref=True)
                scores = [all_scores[i][head[i]] for i in range(acting)]
                greedy = check37.greedy(scores, masks)
                out.append({"type": "turn", "t": t, "final": 0, "weights": 1,
                            "x": dict(zip(names, x)), "masks": masks, "scores": scores,
                            "greedy": greedy, "action": list(greedy), "head": head,
                            "head_scores": all_scores, "agree": [-1, -1, -1],
                            "agree_blocked": [0, 0, 0], "explored": -1,
                            "explored_slow": [0, 0, 0]})
            out.append({"type": "turn", "t": 13, "final": 1})
            return out
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            (archive / "turn.v1.bin").write_bytes(TW.encode(w))
            good = lines()
            report = check37.arch6(good, archive, acting, True)
            self.assertTrue(report["passed"], report)
            self.assertEqual(report["judged"], 12)
            report = check37.heads(good, config)
            self.assertTrue(report["passed"], report)
            self.assertEqual((report["lines"], report["redraws"]), (12, 6))
            self.assertIsNone(check37.heads(good, {"turn_acting": acting}))

            bad = lines()
            bad[2]["head_scores"][2][1][3] += 0.01
            self.assertFalse(check37.arch6(bad, archive, acting, True)["passed"])
            bad = lines()
            bad[4]["head"] = [0, 1 - bad[4]["head"][1], bad[4]["head"][2]]     # t = 5: no redraw turn
            self.assertFalse(check37.arch6(bad, archive, acting, True)["passed"])
            self.assertIn("off a redraw turn", " ".join(check37.heads(bad, config)["problems"]))
            for key, value, why in (("head", [0, 2, 0], "valid active head"),
                                    ("head", [1, 0, 0], "valid active head"),
                                    ("explored_slow", [0, 1, 0], "random try"),
                                    ("explored", 2, "random try")):
                bad = lines()
                bad[5][key] = value
                self.assertIn(why, " ".join(check37.heads(bad, config)["problems"]), key)
            bad = lines()
            bad[6]["agree_blocked"] = [0, 1, 0]
            bad[6]["action"][1] = "hold"
            self.assertIn("blocked", " ".join(check37.heads(bad, config)["problems"]))   # rule off
            self.assertTrue(check37.heads(bad, {**config, "turn_head_agree": 0.5})["passed"])
            bad[6]["action"][1] = "expand"
            self.assertFalse(check37.heads(bad, {**config, "turn_head_agree": 0.5})["passed"])

    def test_the_l0_prior_enters_the_greedy_check(self):
        """turn_prior 1: L0's greedy choice is its scores less the logged
        prior over the weights' spread; ignoring the prior, or a logged
        prior_spread that is not the weights', fails ARCH-6."""
        prior = [0.0, 50.0, 0.0, -50.0]       # expand far cheaper: L0 expands
        report = self.run_check(prior=prior)
        self.assertEqual(report["verdict"], "passed", report)
        self.assertEqual(report["checks"]["arch6"]["judged"], 5)

        def raw(line):                         # the net's choice alone
            line["greedy"] = check37.greedy(line["scores"], line["masks"])
        self.assertEqual(self.run_check(raw, prior=prior)["failed_checks"], ["arch6"])

        def spread(line):
            if line["t"] == 3:
                line["prior_spread"] = 3.0
        report = self.run_check(spread, prior=prior)
        self.assertEqual(report["failed_checks"], ["arch6"])
        self.assertIn("prior_spread", " ".join(report["checks"]["arch6"]["problems"]))


    def test_the_l0_bill_records_are_checked_both_ways(self):
        """turn_l0_bill 1 (an L0-only arm): every turn line's l0_read and
        every trainer line's bill, bill_read being beta_r times the turn's
        counts at the config's prices; a line without the block, a read part
        that is not the priced counts, or a J_reward that is not the sum
        fails l0_bill. Off: no block and no bill anywhere, as before, except
        the level-bill trainer's bill N lines, labelled "l0_bill": "N"."""
        report = self.run_check(bill=1)
        self.assertEqual(report["verdict"], "passed", report)
        c = report["checks"]["l0_bill"]
        self.assertEqual((c["on"], c["turn_lines"], c["billed"]), (True, 6, 5))
        self.assertEqual(report["checks"]["arch6"]["judged"], 5)   # one acting level

        def no_block(line):
            if line["t"] == 3:
                del line["l0_read"]
        self.assertEqual(self.run_check(no_block, bill=1)["failed_checks"], ["l0_bill"])

        def half_count(line):
            if line["t"] == 2:
                line["l0_read"]["seeks"] += 0.5
        self.assertEqual(self.run_check(half_count, bill=1)["failed_checks"], ["l0_bill"])

        def read_off(r):
            if r.get("t") == 4 and r["type"] == "turn":
                r["bill_read"] *= 1.001
                r["J_reward"] = r["bill_read"] + r["bill_merge"]
        report = self.run_check(bill=1, trainer=read_off)
        self.assertEqual(report["failed_checks"], ["l0_bill"])
        self.assertIn("priced reads", " ".join(report["checks"]["l0_bill"]["problems"]))

        def sum_off(r):
            if r.get("t") == 5 and r["type"] == "turn":
                r["J_reward"] += 1.0
        self.assertEqual(self.run_check(bill=1, trainer=sum_off)["failed_checks"], ["l0_bill"])

        # The trainer's l0_bill_written: the written part belongs to the sum; a negative one fails.
        def written(r):
            if r["type"] == "turn":
                r["bill_written"] = 2e5
                r["J_reward"] = r["bill_read"] + r["bill_merge"] + 2e5
        self.assertEqual(self.run_check(bill=1, trainer=written)["verdict"], "passed")

        def written_left_out(r):
            if r["type"] == "turn":
                r["bill_written"] = 2e5
        self.assertEqual(self.run_check(bill=1, trainer=written_left_out)["failed_checks"], ["l0_bill"])

        def written_negative(r):
            if r["type"] == "turn":
                r["bill_written"] = -1.0
                r["J_reward"] = r["bill_read"] + r["bill_merge"] - 1.0
        self.assertEqual(self.run_check(bill=1, trainer=written_negative)["failed_checks"], ["l0_bill"])

        # The trainer's l0_bill_deep: the merges out of L1-L3 belong to the sum, with their parts.
        def deep(parts):
            def change(r):
                if r["type"] == "turn":
                    r["bill_deep"] = sum(parts)
                    r["bill_deep_levels"] = list(parts)
                    r["J_reward"] = r["bill_read"] + r["bill_merge"] + sum(parts)
            return change
        self.assertEqual(self.run_check(bill=1, trainer=deep([1e5, 3e5, 0.0]))["verdict"], "passed")
        self.assertEqual(self.run_check(bill=1, trainer=deep([0.0, 0.0, 0.0]))["verdict"], "passed")
        self.assertEqual(self.run_check(bill=1, trainer=deep([2e5, -1.0, 0.0]))["failed_checks"], ["l0_bill"])

        def deep_left_out(r):
            if r["type"] == "turn":
                r["bill_deep"], r["bill_deep_levels"] = 4e5, [4e5, 0.0, 0.0]
        self.assertEqual(self.run_check(bill=1, trainer=deep_left_out)["failed_checks"], ["l0_bill"])

        def parts_off(r):
            if r["type"] == "turn":
                r["bill_deep"], r["bill_deep_levels"] = 4e5, [1e5, 0.0, 0.0]
                r["J_reward"] = r["bill_read"] + r["bill_merge"] + 4e5
        self.assertEqual(self.run_check(bill=1, trainer=parts_off)["failed_checks"], ["l0_bill"])

        def parts_missing(r):
            if r["type"] == "turn":
                r["bill_deep"] = 4e5
                r["J_reward"] = r["bill_read"] + r["bill_merge"] + 4e5
        self.assertEqual(self.run_check(bill=1, trainer=parts_missing)["failed_checks"], ["l0_bill"])

        # The trainer's l0_bill_z (bill Z): bill_deep's merges plus the debt ledgers' change, of
        # either sign, with the three changes and the balances after the turn.
        def debt_change(t):
            return [-4e6, 2e5, 0.0] if t == 3 else [3e5, -1e5, 5e4 * t]

        def balances(t):
            return [b + sum(debt_change(u)[k] for u in range(1, t + 1))
                    for k, b in enumerate((5e6, 1e6, 0.0))]

        def debt(edit=None):
            def change(r):
                if r["type"] == "turn":
                    t, paid = r["t"], [1e5, 3e5, 0.0]
                    r.update(bill_deep=sum(paid), bill_deep_levels=paid, bill_debt=sum(debt_change(t)),
                             bill_debt_levels=debt_change(t), debt=balances(t))
                    r["J_reward"] = r["bill_read"] + r["bill_merge"] + sum(paid) + r["bill_debt"]
                    if edit:
                        edit(r)
            return change
        report = self.run_check(bill=1, trainer=debt())
        self.assertEqual(report["verdict"], "passed", report)
        records = []
        self.run_check(bill=1, trainer=debt(records.append))
        self.assertTrue(any(r["J_reward"] < 0 for r in records))          # a negative bill passes

        def cancelling(error):      # the last turn's parts nearly cancel (J_reward about 1, parts about 1e6):
            def edit(r):            # an error is judged against the parts' size, not J_reward's
                if r["t"] == 5:
                    r["bill_debt_levels"] = [-(r["bill_read"] + r["bill_merge"] + r["bill_deep"]) + 1.0, 0.0, 0.0]
                    r["bill_debt"] = sum(r["bill_debt_levels"])
                    r["debt"] = [a + b for a, b in zip(balances(4), r["bill_debt_levels"])]
                    r["J_reward"] = r["bill_read"] + r["bill_merge"] + r["bill_deep"] + r["bill_debt"] + error
            return edit
        self.assertEqual(self.run_check(bill=1, trainer=debt(cancelling(1e-6)))["verdict"], "passed")
        self.assertEqual(self.run_check(bill=1, trainer=debt(cancelling(1e-2)))["failed_checks"], ["l0_bill"])

        def left_out(r):
            r["J_reward"] -= r["bill_debt"]
        self.assertEqual(self.run_check(bill=1, trainer=debt(left_out))["failed_checks"], ["l0_bill"])

        def changes_off(r):
            if r["t"] == 2:
                r["bill_debt_levels"][0] += 1.0
        self.assertEqual(self.run_check(bill=1, trainer=debt(changes_off))["failed_checks"], ["l0_bill"])

        for key in ("bill_debt_levels", "debt", "bill_deep"):
            def without(r, key=key):
                del r[key]
                if key == "bill_deep":
                    del r["bill_deep_levels"]
                    r["J_reward"] -= 4e5
            with self.subTest(without=key):
                self.assertEqual(self.run_check(bill=1, trainer=debt(without))["failed_checks"], ["l0_bill"])

        def two_ledgers(r):
            r["debt"] = r["debt"][:2]
        self.assertEqual(self.run_check(bill=1, trainer=debt(two_ledgers))["failed_checks"], ["l0_bill"])

        def balance_off(r):
            if r["t"] == 4:
                r["debt"][1] += 1e3
        report = self.run_check(bill=1, trainer=debt(balance_off))
        self.assertEqual(report["failed_checks"], ["l0_bill"])
        self.assertIn("debt balances", " ".join(report["checks"]["l0_bill"]["problems"]))

        def gap(r):                 # no line for turn 3 (its earlier line chose nothing)
            if r["t"] == 3:
                r["type"] = "not a turn"
        self.assertEqual(self.run_check(bill=1, trainer=debt(gap))["verdict"], "passed")

        def deep_negative(r):       # bill_deep stays >= 0 under bill Z
            r["bill_deep_levels"][2] = -1.0
            r["bill_deep"] -= 1.0
            r["J_reward"] -= 1.0
        self.assertEqual(self.run_check(bill=1, trainer=debt(deep_negative))["failed_checks"], ["l0_bill"])

        # Bill Z's "tree" (the rebuilt sizes of L0..L4): five finite numbers wherever present.
        def tree(sizes):
            def edit(r):
                r["tree"] = sizes
            return edit
        self.assertEqual(self.run_check(bill=1, trainer=debt(tree([2e7, 1.1e8, 3e8, -5.0, 0])))["verdict"],
                         "passed")
        for bad in ([2e7, 1.1e8, 3e8, 9e8], [2e7, 1.1e8, None, 9e8, 0.0], [0.0] * 4 + [math.inf], "1,2,3,4,5"):
            with self.subTest(tree=bad):
                self.assertEqual(self.run_check(bill=1, trainer=debt(tree(bad)))["failed_checks"], ["l0_bill"])

        # The trainer's l0_bill_z_carry 0 (L0's bytes left out of the ledgers): "debt_carry" 0 beside
        # the debt parts; any other value, or the field on a line without them, fails.
        def carry(value):
            def edit(r):
                r["debt_carry"] = value
            return edit
        self.assertEqual(self.run_check(bill=1, trainer=debt(carry(0)))["verdict"], "passed")
        for bad in (1, 0.0, False, "0", None):
            with self.subTest(debt_carry=bad):
                self.assertEqual(self.run_check(bill=1, trainer=debt(carry(bad)))["failed_checks"], ["l0_bill"])

        def l3(value):              # the trainer's l0_bill_z_l3 0: "debt_l3" 0, the same rule
            def edit(r):
                r["debt_l3"] = value
            return edit
        self.assertEqual(self.run_check(bill=1, trainer=debt(l3(0)))["verdict"], "passed")
        for bad in (1, 0.0, False, "0", None):
            with self.subTest(debt_l3=bad):
                self.assertEqual(self.run_check(bill=1, trainer=debt(l3(bad)))["failed_checks"], ["l0_bill"])

        def carry_alone(r):         # no bill Z on the line, but the field
            if r["type"] == "turn":
                r["debt_carry"] = 0
        self.assertEqual(self.run_check(bill=1, trainer=carry_alone)["failed_checks"], ["l0_bill"])

        report = self.run_check(bill=0)
        self.assertEqual(report["verdict"], "passed", report)
        self.assertFalse(report["checks"]["l0_bill"]["on"])

        def stray(line):
            line["l0_read"] = l0_read(line["t"])
        self.assertEqual(self.run_check(stray, bill=0)["failed_checks"], ["l0_bill"])
        self.assertEqual(self.run_check(stray)["failed_checks"], ["l0_bill"])

        # Off, the level-bill trainer's own bill N for L0 (labelled "l0_bill": "N") passes; unlabelled, it fails.
        def bill_n(label):
            def change(r):
                if r["type"] == "turn":
                    r.update(bill_read=bill_read(r["t"]), bill_merge=3e5,
                             J_reward=bill_read(r["t"]) + 3e5, **({"l0_bill": label} if label else {}))
            return change
        report = self.run_check(bill=0, trainer=bill_n("N"))
        self.assertEqual(report["verdict"], "passed", report)
        self.assertEqual(report["checks"]["l0_bill"]["trainer_bill_n"], 5)
        for label in (None, "Z", "n"):
            with self.subTest(l0_bill=label):
                self.assertEqual(self.run_check(bill=0, trainer=bill_n(label))["failed_checks"], ["l0_bill"])

    def test_the_level_reads_are_checked_against_the_host_log(self):
        """level_reads 1: every turn line, the drain's too, carries a whole
        block of LEVELS levels; the turns tile the run from the start to the
        drain; their totals are the host log's; with the L0 bill too, the
        L0 entries are l0_read's. A missing block, a wrong total, no host
        log, or L0 entries that are not l0_read's fail level_reads. Off: the
        report is as before; a block anyway fails."""
        report = self.run_check(reads=1)
        self.assertEqual(report["verdict"], "passed", report)
        c = report["checks"]["level_reads"]
        self.assertEqual((c["windows"], c["gaps"], c["compared"]),
                         (7, {"start": 0, "end": 0}, list(LR_KEYS)))
        self.assertEqual(report["checks"]["arch6"]["judged"], 5)   # the final line is not judged
        report = self.run_check(reads=1, bill=1)
        self.assertEqual(report["verdict"], "passed", report)
        self.assertTrue(report["checks"]["l0_bill"]["on"])

        def no_block(line):
            if line["t"] == 3:
                del line["level_reads"]
        self.assertEqual(self.run_check(no_block, reads=1)["failed_checks"], ["level_reads"])

        def other_l0(line):
            if line["t"] == 2:
                line["l0_read"]["probes"] += 1
        # The bill's own check takes the changed count; level_reads sees the
        # disagreement (and the totals still match the blocks).
        report = self.run_check(other_l0, reads=1, bill=1)
        self.assertIn("level_reads", report["failed_checks"])
        self.assertIn("not l0_read's", " ".join(report["checks"]["level_reads"]["problems"]))

        def more_probes(path):
            records = [json.loads(x) for x in path.read_text().splitlines()]
            records[2]["levels"][1][0] += 500
            path.write_text("".join(json.dumps(r) + "\n" for r in records))
        report = self.run_check(reads=1, host=more_probes)
        self.assertEqual(report["failed_checks"], ["level_reads"])
        self.assertEqual(report["checks"]["level_reads"]["max_deviation"]["probes"], -500)
        self.assertEqual(self.run_check(reads=1, host=lambda p: p.unlink())["failed_checks"],
                         ["level_reads"])

        off = self.run_check(reads=0)
        self.assertEqual(off["verdict"], "passed", off)
        self.assertNotIn("level_reads", off["checks"])

        def stray(line):
            line["level_reads"] = reads_block(line["t"])
        self.assertEqual(self.run_check(stray, reads=0)["failed_checks"], ["level_reads"])
        self.assertEqual(self.run_check(stray)["failed_checks"], ["level_reads"])

    def test_deep_clean_masks_and_target_rungs_rltw0003_checks(self):
        # 1. deep_clean_masks check
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_arm(root)
            cfg = json.loads((root / "plugin_config.json").read_text())
            cfg.update(turn_deep_clean_masks=1, turn_decay=0)
            (root / "plugin_config.json").write_text(json.dumps(cfg))
            decs = [json.loads(line) for line in (root / "decisions.jsonl").read_text().splitlines()]
            for r in decs:
                if r["type"] == "turn":
                    r["masks"] = [[1, 1, 1, 1]] + [[1, 1, 0, 1]] * (ACTING - 1)
                    r["action"] = ["hold", "compact", "expand", "hold", "hold"]
                    r["overridden"] = [0] * ACTING
                    r["moved"] = [0, 1, 1, 0, 0]
                    r["guard_blocked"] = [0] * ACTING
                    r["greedy"] = check37.greedy(r["scores"], r["masks"])
            (root / "decisions.jsonl").write_text("\n".join(json.dumps(r) for r in decs) + "\n")
            rep = check37.check(root, {"price_per_core_second": 1e-6, "c_w": 1e-12}, None, 2)
            self.assertEqual(rep["verdict"], "passed", rep)
            self.assertIn("deep_clean_masks", rep["checks"])
            # Tamper: deep compact override triggers failure
            decs_bad = json.loads(json.dumps(decs))
            next(r for r in decs_bad if r["type"] == "turn")["overridden"][1] = 1
            (root / "decisions.jsonl").write_text("\n".join(json.dumps(r) for r in decs_bad) + "\n")
            rep_bad = check37.check(root, {"price_per_core_second": 1e-6, "c_w": 1e-12}, None, 2)
            self.assertIn("deep_clean_masks", rep_bad["failed_checks"])

        # 2. target_rungs + RLTW0003 ARCH-6 parity check
        def run_v3(tamper=None):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                acting, n_rungs, margin = 3, 5, 0.1
                n_in = len(TW.feature_names(acting))
                (root / "weights").mkdir(parents=True)
                l0_view = TW.vdn_view(0, acting)
                l0_net = TW.Net(l0_view, [([[0.0] * len(l0_view) for _ in range(4)], [0.0, 0.2, 0.0, 0.1])])
                deep = [
                    TW.DeepRungModel([0.5]*5, [1.0]*5, [0.0, 0.1, 0.0, 0.05, 0.5],
                                     [[0.1 * (r + f) for f in range(5)] for r in range(n_rungs)]),
                    TW.DeepRungModel([0.2]*5, [0.5]*5, [0.0, 0.0, 0.0, 0.2, 0.8],
                                     [[0.05 * (r - f) for f in range(5)] for r in range(n_rungs)]),
                ]
                w1 = TW.TurnWeights(1, 1, acting, 5.0, [0.0]*n_in, [1.0]*n_in, [l0_net], 1.5, 1, deep)
                w2 = TW.TurnWeights(2, 1, acting, 5.0, [0.0]*n_in, [1.0]*n_in, [l0_net], 1.5, 1, deep)
                (root / "weights" / "turn.v1.bin").write_bytes(TW.encode(w1))
                (root / "weights" / "turn.v2.bin").write_bytes(TW.encode(w2))
                cfg = {"mode": "turn", "turn_arch": "vdn", "turn_acting": acting,
                       "turn_target_rungs": 1, "turn_deep_switch_margin": margin,
                       "turn_m_rungs": "0.5:0.71:1:1.41:2"}
                (root / "plugin_config.json").write_text(json.dumps(cfg))
                names = TW.feature_names(acting)
                lines = [{"type": "start", "mode": "turn"},
                         {"type": "turn_weights", "version": 1, "arch": "vdn"},
                         {"type": "turn_weights", "version": 2, "arch": "vdn"}]
                masks = [[1, 1, 0, 1], [1, 1, 0, 1], [1, 1, 0, 1]]
                for t in range(4):
                    v = 1 if t < 2 else 2
                    w = w1 if v == 1 else w2
                    x = [0.1 * ((i + t) % 5) for i in range(n_in)]
                    sx = [[0.0]*5, [0.4, 0.1, 0.9, 0.8, 0.7], [0.3, 0.2, 1.0, 0.6, 0.5]]
                    sc = TW.forward(w, x)
                    rs = TW.rung_forward(w, sx)
                    rm = [[], [1, 1, 1, 1, 1], [1, 1, 1, 1, 1]]
                    rn = [-1, 2, 2]
                    gr = [-1] + [TW.pick_target_rung(rs[i], [bool(m) for m in rm[i]], rn[i], margin)
                                 for i in range(1, acting)]
                    line = {"type": "turn", "t": t, "final": 0, "weights": v,
                            "x": dict(zip(names, x)), "masks": masks, "scores": sc,
                            "greedy": [check37.greedy([sc[0]], [masks[0]])[0], "hold", "hold"],
                            "slow_x": sx, "rung_masks": rm, "rung_scores": rs,
                            "rung_now": rn, "greedy_rung": gr, "target_rung": list(gr),
                            "explored": -1, "explored_slow": [0, 0, 0], "overridden": [0, 0, 0]}
                    if tamper:
                        tamper(line)
                    lines.append(line)
                (root / "decisions.jsonl").write_text("\n".join(json.dumps(r) for r in lines) + "\n")
                (root / "turn_trainer.jsonl").write_text(json.dumps({"type": "train", "t": 2, "loss": 0.1}) + "\n")
                (root / "turn_trainer_summary.json").write_text(json.dumps({"weights_version": 2, "transitions": 4}))
                return check37.check(root, {"price_per_core_second": 1e-6, "c_w": 1e-12}, None, 2)

        ok = run_v3()
        self.assertEqual(ok["verdict"], "passed", ok)
        self.assertEqual(ok["checks"]["arch6"]["judged"], 4)
        self.assertTrue(ok["checks"]["target_rungs"]["passed"])
        # Tamper rung_scores -> ARCH-6 fails
        def bad_rs(line):
            if line["t"] == 2:
                line["rung_scores"][1][4] += 0.5
        self.assertIn("arch6", run_v3(bad_rs)["failed_checks"])
        # Tamper greedy_rung -> ARCH-6 fails
        def bad_gr(line):
            if line["t"] == 2:
                line["greedy_rung"][1] = 0
                line["target_rung"][1] = 0
        self.assertIn("arch6", run_v3(bad_gr)["failed_checks"])
        # Deep random try -> target_rungs fails
        def bad_try(line):
            if line["t"] == 1:
                line["explored_slow"][1] = 1
        self.assertIn("target_rungs", run_v3(bad_try)["failed_checks"])
        # Short scores[0] -> arch6 fails cleanly
        def short_l0(line):
            if line["t"] == 1:
                line["scores"][0] = line["scores"][0][:2]
        self.assertIn("arch6", run_v3(short_l0)["failed_checks"])
        # Bool or out-of-range rung_now / target_rung -> target_rungs fails
        def bool_pick(line):
            if line["t"] == 1:
                line["target_rung"][1] = True
                line["greedy_rung"][1] = True
        self.assertIn("target_rungs", run_v3(bool_pick)["failed_checks"])
        def bad_rnow(line):
            if line["t"] == 1:
                line["rung_now"][1] = 99
        self.assertIn("target_rungs", run_v3(bad_rnow)["failed_checks"])
        # Archived RLTW0002 weights when turn_target_rungs=1 -> arch6 format mismatch fails
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_arm(root)
            cfg = json.loads((root / "plugin_config.json").read_text())
            cfg["turn_target_rungs"] = 1
            cfg["turn_m_rungs"] = "0.5:0.71:1:1.41:2"
            (root / "plugin_config.json").write_text(json.dumps(cfg))
            rep_fmt = check37.check(root, {"price_per_core_second": 1e-6, "c_w": 1e-12}, None, 2)
            self.assertIn("arch6", rep_fmt["failed_checks"])
            self.assertIn("mismatches turn_target_rungs",
                          " ".join(rep_fmt["checks"]["arch6"]["problems"]))

    def test_l0_target_rungs_rltw0004_checks(self):
        """turn_l0_target_rungs 1: RLTW0004 files (no nets) for L0 alone and
        for L0 with the deep levels; L0's rung scores are the file's biases,
        its pick and direction are recomputed, and a random L0 try, a
        one-turn override or a masked pick fails."""
        k_margin, d_margin, n_k = 0.2, 0.1, 5

        def run_v4(acting, tamper=None, cfg_extra=None):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                n_in = len(TW.feature_names(acting))
                (root / "weights").mkdir(parents=True)
                deep = None
                if acting > 1:
                    deep = [TW.DeepRungModel([0.5] * 5, [1.0] * 5, [0.0, 0.1, 0.0, 0.05, 0.5],
                                             [[0.1 * (r + f) for f in range(5)] for r in range(5)])
                            for _ in range(acting - 1)]
                biases = {1: [-1.0, -0.5, 0.3, 0.1, 0.0], 2: [0.9, -0.2, -0.3, 0.0, 0.0]}
                ws = {v: TW.TurnWeights(v, 1, acting, 5.0, [0.0] * n_in, [1.0] * n_in, [], 1.5, 1,
                                        deep, biases[v]) for v in (1, 2)}
                for v, w in ws.items():
                    (root / "weights" / f"turn.v{v}.bin").write_bytes(TW.encode(w))
                cfg = {"mode": "turn", "turn_arch": "vdn", "turn_acting": acting,
                       "turn_l0_target_rungs": 1, "turn_l0_switch_margin": k_margin,
                       "turn_k_rungs": "2:3:4:6:8"}
                if acting > 1:
                    cfg.update(turn_target_rungs=1, turn_deep_switch_margin=d_margin,
                               turn_m_rungs="0.5:0.71:1:1.41:2")
                cfg.update(cfg_extra or {})
                (root / "plugin_config.json").write_text(json.dumps(cfg))
                names = TW.feature_names(acting)
                lines = [{"type": "start", "mode": "turn"},
                         {"type": "turn_weights", "version": 1, "arch": "vdn"},
                         {"type": "turn_weights", "version": 2, "arch": "vdn"}]
                for t in range(4):
                    v = 1 if t < 2 else 2
                    w = ws[v]
                    sx = [[0.0] * 5] + [[0.4, 0.1, 0.9, 0.8, 0.7]] * (acting - 1)
                    rs = TW.rung_forward(w, sx if acting > 1 else [])
                    rm = [[1, 1, 1, 1, 1]] + [[1, 1, 1, 1, 1]] * (acting - 1)
                    rn = [4] + [2] * (acting - 1)
                    margins = [k_margin] + [d_margin] * (acting - 1)
                    gr = [TW.pick_target_rung(rs[i], [bool(m) for m in rm[i]], rn[i], margins[i])
                          for i in range(acting)]
                    dirs = ["expand" if g > n else "compact" if g < n else "hold" for g, n in zip(gr, rn)]
                    line = {"type": "turn", "t": t, "final": 0, "weights": v,
                            "x": dict(zip(names, [0.1] * n_in)),
                            "masks": [[1, 1, 0, 1]] * acting, "scores": [[0.0] * 4] * acting,
                            "greedy": dirs, "rung_masks": rm, "rung_scores": rs, "rung_now": rn,
                            "greedy_rung": gr, "target_rung": list(gr), "explored": -1,
                            "explored_slow": [0] * acting, "overridden": [0] * acting}
                    if acting > 1:
                        line["slow_x"] = sx
                    if tamper:
                        tamper(line)
                    lines.append(line)
                (root / "decisions.jsonl").write_text("\n".join(json.dumps(r) for r in lines) + "\n")
                (root / "turn_trainer.jsonl").write_text("")
                (root / "turn_trainer_summary.json").write_text(json.dumps({"weights_version": 2,
                                                                            "transitions": 4}))
                return check37.check(root, {"price_per_core_second": 1e-6, "c_w": 1e-12}, None, 2)

        for acting in (1, 3):
            with self.subTest(acting=acting):
                ok = run_v4(acting)
                self.assertEqual(ok["verdict"], "passed", ok)
                self.assertEqual(ok["checks"]["arch6"]["judged"], 4)
                self.assertTrue(ok["checks"]["l0_target_rungs"]["passed"])

                def bad_score(line):
                    if line["t"] == 2:
                        line["rung_scores"][0][1] += 0.5
                self.assertIn("arch6", run_v4(acting, bad_score)["failed_checks"])

                def bad_pick(line):
                    if line["t"] == 0:
                        line["greedy_rung"][0] = 0
                        line["target_rung"][0] = 0
                        line["greedy"][0] = "compact"
                self.assertIn("arch6", run_v4(acting, bad_pick)["failed_checks"])

                def bad_direction(line):
                    if line["t"] == 1:
                        line["greedy"][0] = "expand"
                self.assertIn("arch6", run_v4(acting, bad_direction)["failed_checks"])

                def l0_try(line):
                    if line["t"] == 1:
                        line["explored"] = 0
                self.assertIn("l0_target_rungs", run_v4(acting, l0_try)["failed_checks"])

                def l0_own_try(line):
                    if line["t"] == 1:
                        line["explored_l0"] = 1
                self.assertIn("l0_target_rungs", run_v4(acting, l0_own_try)["failed_checks"])

                def l0_override(line):
                    if line["t"] == 3:
                        line["overridden"][0] = 1
                self.assertIn("l0_target_rungs", run_v4(acting, l0_override)["failed_checks"])

                def masked_pick(line):
                    if line["t"] == 2:
                        line["rung_masks"][0][line["target_rung"][0]] = 0
                self.assertIn("l0_target_rungs", run_v4(acting, masked_pick)["failed_checks"])

                def short_mask(line):
                    if line["t"] == 2:
                        line["rung_masks"][0] = line["rung_masks"][0][:3]
                self.assertIn("l0_target_rungs", run_v4(acting, short_mask)["failed_checks"])

                def nan_score(line):
                    if line["t"] == 1:
                        line["rung_scores"][0][2] = float("nan")
                failed = run_v4(acting, nan_score)["failed_checks"]
                self.assertIn("arch1", failed)
                self.assertIn("l0_target_rungs", failed)
        # A format mismatch: RLTW0004 files under a config without the switch.
        fmt = run_v4(1, cfg_extra={"turn_l0_target_rungs": 0})
        self.assertIn("arch6", fmt["failed_checks"])
        self.assertIn("turn_l0_target_rungs", " ".join(fmt["checks"]["arch6"]["problems"]))
        self.assertNotIn("l0_target_rungs", fmt["checks"])


if __name__ == "__main__":
    unittest.main()
