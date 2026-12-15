"""Online prices on the pipeline side (zero calibration, phase 3; opt-in):
plugin_config's --online-prices seed record, the batch
spec's online_prices arm key and the arm's settings and environment."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import batch_spec
import cost_model_v2
import research_objective
from tests import test_plugin_config as T

PIPELINE = Path(__file__).resolve().parents[1]
pc = T.pc


class SeedPricesTest(unittest.TestCase):
    def test_the_seed_record_validates_and_prices_like_the_estimator(self):
        rec = pc.online_seed_prices(T.CONTRACT)
        checked = research_objective.checked_prices(rec, T.CONTRACT, provisional_ok=True)
        self.assertGreater(checked["c_f"], 0.0)
        self.assertFalse(research_objective.prices_final(rec, T.CONTRACT))
        v2 = cost_model_v2.load_prices(rec)
        p = T.CONTRACT["prices"]["price_per_core_second"]
        self.assertAlmostEqual(v2.base["probe"] / p, 2.0e-7)
        self.assertAlmostEqual(v2.job["l0"] / p, 0.008)
        for k in cost_model_v2.KINDS:
            self.assertEqual(v2.kappa_j["probe"][k], 0.0)
            self.assertEqual(v2.kappa_j["put"][k], 0.0)
        self.assertEqual(v2.kappa_j["block"]["move"], 0.0)
        self.assertAlmostEqual(v2.kappa_j["block"]["l0"], 0.15)

    def test_the_turn_arm_composes_from_the_seed_record(self):
        learner = pc.learner_values(T.SHIPPED_TURN)
        config, filled = T.compose("turn_vdn", contract=T.with_qbar(61234.5),
                                   prices=pc.online_seed_prices(T.CONTRACT), diagnostic=True,
                                   learner=learner, weights_path="/w.bin", seed=4, decay=1)
        self.assertEqual(filled, [])
        self.assertEqual(config["cost_model"], 2)
        self.assertNotIn("online_prices", config)          # controller/config.cc's keys only

    def run_cli(self, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for name, value in (("bounds", T.BOUNDS), ("settings", T.SETTINGS),
                                ("learner", T.SHIPPED_TURN)):
                (d / f"{name}.json").write_text(json.dumps(value))
            argv = [sys.executable, str(PIPELINE / "lib" / "plugin_config.py"),
                    "--objective-mode", "read", "--family", "assoc",
                    "--bounds", str(d / "bounds.json"), "--settings", str(d / "settings.json"),
                    "--admission", str(T.ROOT / "config" / "admission_test.json"),
                    "--decision-log", "d.jsonl", "--transition-log", "t.jsonl",
                    "--output", str(d / "out.json"), *extra]
            out = subprocess.run(argv, capture_output=True, text=True, cwd=T.ROOT, timeout=120)
            return out.returncode, out.stderr

    def test_the_cli_refusals(self):
        code, err = self.run_cli("--arm", "turn_vdn", "--online-prices", "--prices", "x.json",
                                 "--diagnostic")
        self.assertEqual(code, 1)
        self.assertIn("--online-prices takes no --prices", err)
        code, err = self.run_cli("--arm", "hold", "--online-prices", "--diagnostic")
        self.assertIn("for the turn arms", err)
        code, err = self.run_cli("--arm", "turn_vdn", "--online-prices")
        self.assertIn("a diagnostic run only", err)
        code, err = self.run_cli("--arm", "hold")
        self.assertIn("--prices is required", err)


class BatchSpecTest(unittest.TestCase):
    def spec(self, **arm):
        base = {"tag": "zc", "role": "treatment", "arm": "turn_vdn", "base": "b.json", **arm}
        return {"name": "x-20261215", "ops_m": 4, "beta_star": 10, "ttl": 0, "workloads": ["W1"],
                "priorities": ["read"], "time_limit_min": 60, "disk_floor_gb": 10,
                "action_bounds": "a.json", "controller_rules": "c.json",
                "arms": [{"tag": "nat", "role": "native", "arm": "native"}, base],
                "machines": [{"name": "m1", "ip": "1.2.3.4", "seed_base": 1,
                              "blocks": [{"T": 2, "L1": 128, "K": 4}]}]}

    def problems(self, **arm):
        return [p for p in batch_spec.check(self.spec(**arm)) if "online_prices" in p]

    def test_the_arm_key(self):
        self.assertEqual(self.problems(online_prices=1), [])
        self.assertTrue(self.problems(online_prices=2))
        self.assertTrue(self.problems(online_prices=True))
        self.assertTrue(self.problems(online_prices=1, arm="hold", base=None))
        self.assertTrue(self.problems(online_prices=1, set={"trainer.online_prices": 1}))
        self.assertTrue(self.problems(online_prices=1, cost_stride=0))


class RunBatchArmTest(unittest.TestCase):
    def test_settings_and_environment(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("run_batch", PIPELINE / "10_run_batch.py")
        rb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rb)
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "b.json").write_text(json.dumps({"trainer": {"c_set": 1.0, "seed": 1}}))
            (d / "turn_settings.machine.json").write_text(json.dumps({"trainer": {"c_set": 2.5}}))
            arm = {"tag": "zc", "arm": "turn_vdn", "base": "b.json", "online_prices": 1}
            out, problems = rb.settings_for({"_dir": str(d)}, arm, d)
            self.assertEqual(problems, [])
            self.assertEqual(out["trainer"]["online_prices"], 1)
            out, _ = rb.settings_for({"_dir": str(d)}, dict(arm, online_prices=0), d)
            self.assertNotIn("online_prices", out["trainer"])


if __name__ == "__main__":
    unittest.main()
