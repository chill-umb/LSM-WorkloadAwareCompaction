"""lib/check_online_smoke.py, the preflight's online-prices smoke check (step 5; zero calibration): a good
arm passes, and each fault is named: no COMPLETED, a failed plugin check, metadata without
online_prices 1 or a cost stride, a host log below schema 5 or without cost records, a price not finite and > 0,
no online_prices lines, a levels record without online_prices 1."""
import json
import shutil
import unittest

import check_online_smoke as C
import host_log
from tests.test_cost_model_v2 import rewrite
from tests.test_evaluator import Run
from tests.test_host_log_schema5 import to_schema5, to_schema6
from tests.test_suite_evaluator import schema3

PRICES = {"memtable": 0.35, "probe_neg": 0.17, "block": 2.1, "iblock": 0.0, "seek": 1.5, "step": 0.37}


class OnlineSmokeTest(unittest.TestCase):
    def arm(self, convert=None, meta="online_prices=1\nrl_cost_sample_stride=64\n", lines=None, completed=True,
            failed=()):
        run = Run()
        self.addCleanup(run.close)
        schema3(run)
        rewrite(run, convert or to_schema5())
        d = run.dir
        (d / "metadata.env").write_text(meta)
        if completed:
            (d / "COMPLETED").touch()
        else:
            (d / "COMPLETED").unlink(missing_ok=True)
        (d / "plugin_check.json").write_text(json.dumps({"failed_checks": list(failed)}))
        if lines is None:
            lines = [{"type": "online_prices", "t": 8, "prices_us": PRICES},
                     {"type": "online_prices", "t": 16, "prices_us": PRICES},
                     {"type": "levels", "online_prices": 1}]
        (d / "turn_trainer.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
        return d

    def test_a_good_arm_passes(self):
        d = self.arm()
        self.assertEqual(host_log.check(host_log.load(d / "host_log.jsonl")), [])
        problems, facts = C.check(d)
        self.assertEqual(problems, [])
        self.assertEqual(facts["host_log"]["schema"], 5)
        self.assertGreater(facts["host_log"]["cost"], 0)
        self.assertEqual(facts["trainer"]["online_prices_lines"], 2)

    def test_each_fault_is_named(self):
        def first(**kw):
            problems, _ = C.check(self.arm(**kw))
            self.assertTrue(problems, kw)
            return problems[0]
        self.assertIn("COMPLETED", first(completed=False))
        self.assertIn("plugin check failed: fallback", first(failed=["fallback"]))
        self.assertIn("online_prices is '0'", first(meta="online_prices=0\nrl_cost_sample_stride=64\n"))
        self.assertIn("rl_cost_sample_stride", first(meta="online_prices=1\n"))
        self.assertIn("cost records", first(convert=to_schema5(cost=False)))
        self.assertIn("cost_stride", first(convert=to_schema5(stride=0, cost=False)))
        self.assertIn("finite", first(lines=[{"type": "online_prices", "t": 8, "prices_us": dict(PRICES, step=0.0)},
                                             {"type": "levels", "online_prices": 1}]))
        self.assertIn("no online_prices lines", first(lines=[{"type": "levels", "online_prices": 1}]))
        self.assertIn("levels record", first(lines=[{"type": "online_prices", "t": 8, "prices_us": PRICES}]))

    def test_a_schema_4_log_is_refused(self):
        problems, _ = C.check(self.arm(convert=lambda recs: recs))
        self.assertTrue(any("schema" in p for p in problems))

    def test_schema_6_arm_checks_l0_prices(self):
        good_lines = [
            {"type": "online_prices", "t": 8, "prices_us": PRICES,
             "c_blk_l0_us": 2.4, "c_sk_l0_us": 1.7},
            {"type": "online_prices", "t": 16, "prices_us": PRICES,
             "c_blk_l0_us": 2.5, "c_sk_l0_us": 1.6},
            {"type": "levels", "online_prices": 1},
        ]
        problems, facts = C.check(self.arm(convert=to_schema6(), lines=good_lines))
        self.assertEqual(problems, [])
        self.assertEqual(facts["host_log"]["schema"], 6)
        self.assertEqual(facts["trainer"]["last_l0_prices_us"], {"block": 2.5, "seek": 1.6})

        # Missing or non-positive L0 prices on schema 6 fail with clear message.
        for bad_line in (
            {"type": "online_prices", "t": 8, "prices_us": PRICES},
            {"type": "online_prices", "t": 8, "prices_us": PRICES, "c_blk_l0_us": 0.0, "c_sk_l0_us": 1.7},
            {"type": "online_prices", "t": 8, "prices_us": PRICES, "c_blk_l0_us": 2.4, "c_sk_l0_us": -1.0},
            {"type": "online_prices", "t": 8, "prices_us": PRICES, "c_blk_l0_us": float("nan"), "c_sk_l0_us": 1.7},
        ):
            with self.subTest(bad_line=bad_line):
                probs, _ = C.check(self.arm(convert=to_schema6(),
                                            lines=[bad_line, {"type": "levels", "online_prices": 1}]))
                self.assertTrue(any("L0 prices not finite and > 0" in p for p in probs), probs)


if __name__ == "__main__":
    unittest.main()
