"""lib/run_summary.py: one run's standard summary. The pricing on a real (thinned) 2M host log: its 16 parts add up
to the priced J and the drain's bytes are found; the price set is the one plugin_config.compose gives a turn_vdn
arm; the cross-run sums (clean-up at the run's own or the pooled price, true cost, time view) on hand-made numbers;
the status of a run that was not scored; the decision summary; the cell from the path."""
import gzip
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import research_objective
from tests.test_plugin_config import ADMISSION, BOUNDS, PRICES6, SETTINGS, pc

PIPELINE = Path(__file__).resolve().parents[1]
FIXTURE = PIPELINE / "tests" / "fixtures" / "run_summary" / "host_log.jsonl.gz"
spec = importlib.util.spec_from_file_location("run_summary", PIPELINE / "lib" / "run_summary.py")
RS = importlib.util.module_from_spec(spec)
spec.loader.exec_module(RS)
CONTRACT, _ = research_objective.load_contract()


def has_learner() -> bool:
    try:
        import torch  # noqa: F401  (the learner package needs it)
        return True
    except ImportError:
        return False


@unittest.skipUnless(has_learner(), "the learner's pricer needs torch")
class PriceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.rundir = Path(cls.tmp.name)
        with gzip.open(FIXTURE, "rb") as src, open(cls.rundir / "host_log.jsonl", "wb") as dst:
            shutil.copyfileobj(src, dst)
        cls.cfg = RS.price_config(PRICES6, CONTRACT, "write", 10, 50000.0)
        cls.res = RS.price(cls.rundir, cls.cfg, 2)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_the_parts_add_up_to_the_priced_cost(self):
        r = self.res
        self.assertEqual(r["windows"], 31)                      # 2M operations in 64,000-operation windows
        self.assertGreater(r["ops"], 1_900_000)
        self.assertGreater(r["J"], 0)
        self.assertAlmostEqual(sum(r["parts"]), r["J"], delta=1e-12 * r["J"])
        self.assertEqual(len(r["parts"]), len(RS.PARTS))
        self.assertEqual(r["beta"], [10.0, 1.0, 1.0])           # write priority at beta* 10

    def test_the_drain_and_the_merges_are_found(self):
        self.assertEqual(set(self.res["drain_bytes"]), {"0", "5", "6"})
        self.assertTrue(all(v > 0 for v in self.res["drain_bytes"].values()))
        self.assertIn("0", self.res["merge"])
        self.assertTrue(all(p > 0 and b > 0 for p, b in self.res["merge"].values()))

    def test_another_priority_prices_the_same_work_with_other_weights(self):
        read = RS.price(self.rundir, RS.price_config(PRICES6, CONTRACT, "read", 10, 50000.0), 2)
        self.assertEqual(read["beta"], [1.0, 10.0, 1.0])
        self.assertEqual((read["windows"], read["ops"], read["drain_bytes"]),
                         (self.res["windows"], self.res["ops"], self.res["drain_bytes"]))
        self.assertNotEqual(read["J"], self.res["J"])


class PriceConfigTest(unittest.TestCase):
    def test_the_price_keys_are_compose_s_for_a_turn_vdn_arm(self):
        shipped = json.loads((PIPELINE.parents[1] / "config" / "turn_settings.json").read_text())
        for mode in ("read", "write"):
            config, _ = pc.compose("turn_vdn", mode, "assoc", bounds=BOUNDS, settings=SETTINGS, contract=CONTRACT,
                                   prices=PRICES6, admission=ADMISSION, decision_log="d", transition_log="t",
                                   diagnostic=True, learner=pc.learner_values(shipped), weights_path="/w",
                                   seed=1, decay=1, q_bar_standin=50000.0)
            mine = RS.price_config(PRICES6, CONTRACT, mode, 10, 50000.0)
            self.assertEqual(RS.sig(mine), RS.sig(config), mode)
        # The action bounds kappa_a and kappa_d are not prices.
        self.assertEqual(RS.sig({**mine, "kappa_a": 1.0, "kappa_d": 0.25}), RS.sig(mine))
        self.assertNotEqual(RS.sig({**mine, "q_bar": 1.0}), RS.sig(mine))


def run_dict(J, windows, parts=None, merge=None, drain=None, ops=1000, secs=0.5, beta=(1.0, 10.0, 1.0)):
    return {"J": J, "windows": windows, "parts": parts or [0.0] * 16, "merge": merge or {},
            "drain_bytes": drain or {}, "ops": ops, "secs": secs, "beta": list(beta)}


class CrossRunTest(unittest.TestCase):
    def test_clean_up_at_the_own_then_the_pooled_then_the_upper_level_price(self):
        run = run_dict(1.0, 10, merge={"0": [2.0, 4.0], "1": [0.0, 0.0]}, drain={"0": 10, "1": 6, "2": 3})
        other = run_dict(1.0, 10, merge={"1": [3.0, 2.0]})
        # L0: own 0.5 per byte; L1: own has no bytes, pooled (0 + 3) / (0 + 2) = 1.5; L2: none -> L1's pooled.
        self.assertAlmostEqual(RS.clean_up(run, other), 10 * 0.5 + 6 * 1.5 + 3 * 1.5)
        self.assertEqual(RS.clean_up(run_dict(1.0, 10, drain={"3": 5}), other), 3 * 0 + 5 * 1.5)
        self.assertEqual(RS.clean_up(run_dict(1.0, 10, drain={"0": 5}), run_dict(1.0, 10)), 0.0)

    def test_true_cost_and_its_split(self):
        parts = [1.0] * 16
        run = run_dict(16.0, 8, parts=parts, merge={"0": [1.0, 1.0]}, drain={"0": 2})
        other = run_dict(1.0, 10)
        self.assertAlmostEqual(RS.true_cost(run, other, 10), (16.0 + 2.0) / 10 * 1e6)
        split = RS.cost_split(run, other, 10)
        self.assertEqual(split, {"read": 7e5, "write": 8e5, "space": 1e5, "clean-up": 2e5})
        self.assertAlmostEqual(sum(split.values()), RS.true_cost(run, other, 10))

    def test_the_time_view_removes_the_weights(self):
        parts = [0.0] * 16
        parts[7] = 10.0   # hidden steps, read priority: weight 10
        parts[2] = 1.0    # puts, weight 1
        parts[10] = 2.0   # L1 merges, weight 1
        run = run_dict(13.0, 1, parts=parts, merge={"1": [2.0, 4.0]}, drain={"1": 2}, ops=1000, secs=0.5)
        t = RS.time_view(run, price_per_core_second=1.0)
        self.assertAlmostEqual(t["foreground"], (10.0 / 10 + 1.0) / 1000 * 1e6)
        self.assertAlmostEqual(t["background"], (2.0 + 2 * 2.0 / 4.0) / 1000 * 1e6)
        self.assertAlmostEqual(t["wall"], 500.0)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rundir = Path(self.tmp.name) / "v3f-read-W1" / "T5-l1256-k8" / "40M" / "T5" / "turn_vdn"
        self.rundir.mkdir(parents=True)

    def test_the_status_of_a_run_that_was_not_scored(self):
        self.assertEqual(RS.status(self.rundir), "missing")
        (self.rundir / "UNSETTLED").touch()
        self.assertEqual(RS.status(self.rundir), "unsettled")
        (self.rundir / "FAILED_PLUGIN_CHECK").touch()
        (self.rundir / "plugin_check.json").write_text(json.dumps({"failed_checks": ["fallback"], "checks": {
            "fallback": {"passed": False, "problems": ["config: the configured L0 trigger 16 is outside"]}}}))
        self.assertEqual(RS.status(self.rundir), "fallback: config: the configured L0 trigger 16 is outside")
        (self.rundir / "plugin_check.json").write_text(json.dumps({"failed_checks": ["turn", "act3"], "checks": {}}))
        self.assertEqual(RS.status(self.rundir), "plugin check failed: turn, act3")
        (self.rundir / "COMPLETED").touch()
        self.assertEqual(RS.status(self.rundir), "ok")

    def test_a_run_not_scored_is_summarized_without_numbers(self):
        out = RS.summarize(self.rundir, PRICES6, {"W1": 50000.0}, 10, ["read"])
        self.assertEqual(out["cell"], {"tag": "v3f", "mode": "read", "workload": "W1", "T": 5, "L1": 256,
                                       "K": 8, "arm": "turn_vdn", "ops_m": 40})
        self.assertEqual(out["status"], "missing")
        self.assertNotIn("priced", out)
        with self.assertRaisesRegex(ValueError, "not <tag>"):
            RS.summarize(Path(self.tmp.name), PRICES6, {}, 10, ["read"])

    def test_the_decisions(self):
        (self.rundir / "plugin_config.json").write_text(json.dumps({"turn_acting": 3}))
        lines = [{"type": "turn_start"}]
        for t in range(400):
            k = 2 if t < 300 else 8
            lines.append({"type": "turn", "t": t, "final": 0, "rung_k": k,
                          "rung_m": [1, 0.5 if t >= 100 else 1, 2, 1]})
        lines.append({"type": "turn", "t": 400, "final": 1, "rung_k": 4, "rung_m": [1, 1, 1, 1]})
        (self.rundir / "decisions.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
        d = RS.decisions(self.rundir)
        self.assertEqual((d["turns"], d["k_path"], d["k_end"]), (400, [2, 2, 2, 8], 8))
        self.assertEqual(d["levels"], {"1": {"m_path": [1, 0.5, 0.5, 0.5], "m_end": 0.5},
                                       "2": {"m_path": [2, 2, 2, 2], "m_end": 2}})
        self.assertIsNone(d["trainer_lag_s"])


if __name__ == "__main__":
    unittest.main()
