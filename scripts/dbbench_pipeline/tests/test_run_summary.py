"""lib/run_summary.py: one run's standard summary. The pricing on a real (thinned) 2M host log: its 16 parts add up
to the priced J and the drain's bytes are found; the price set is the one plugin_config.compose gives a turn_vdn
arm; the cross-run sums (clean-up at the run's own or the pooled price, true cost, time view) on hand-made numbers;
the status of a run that was not scored; the decision summary; the cell from the path; the physical block (no
calibration) on a hand-made host log and on the real one, a run summarized without prices, an online-priced run."""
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


def host_log(extra=()):
    """A hand-made host log: measured phase 0..10 s, drain 10..12 s, H 100 then 300 bytes from 4 s, a flush
    from -1 s to 1 s (half of it measured), a merge 9..11 s (1 s of it in the drain), a failed merge and a job
    whose begin is not in the log (neither counted)."""
    s = 1_000_000
    recs = [{"type": "header", "schema": 4},
            {"type": "flush_begin", "job": 1, "t_us": -1 * s},
            {"type": "stamp", "name": "measure_start", "t_us": 0, "op": 0, "h": 100},
            {"type": "flush_end", "job": 1, "t_us": 1 * s},
            {"type": "h", "t_us": 1 * s, "h": 100},
            {"type": "h", "t_us": 4 * s, "h": 300},
            {"type": "job_begin", "job": 2, "t_us": 9 * s},
            {"type": "job_begin", "job": 3, "t_us": 9 * s},
            {"type": "job_end", "job": 3, "t_us": 9.5 * s, "ok": 0},
            {"type": "job_end", "job": 9, "t_us": 9.5 * s, "ok": 1},
            {"type": "stamp", "name": "drain_start", "t_us": 10 * s, "op": 1000, "h": 300},
            {"type": "job_end", "job": 2, "t_us": 11 * s, "ok": 1},
            {"type": "h", "t_us": 11 * s, "h": 50},
            {"type": "stamp", "name": "drain_end", "t_us": 12 * s, "op": 1000, "h": 50}, *extra]
    return recs


class PhysicalTest(unittest.TestCase):
    ROW = {"get_operations": 600.0, "get_latency_internal_avg_us": 1000.0, "put_operations": 400.0,
           "write_latency_internal_avg_us": 5000.0, "scan_operations": 0.0, "scan_latency_avg_us": float("nan"),
           "stall_seconds": 1.0}

    def test_times_bytes_and_the_cost_per_operation(self):
        ph = RS.physical(host_log(), self.ROW, CONTRACT, ["read", "write"], 10)
        self.assertEqual((ph["ops"], ph["jobs"]), (1000, 2))
        self.assertAlmostEqual(ph["wall_s"], 10.0)
        self.assertAlmostEqual(ph["bg_s"], 1.0 + 2.0)         # the flush's measured half + the merge to its end
        self.assertAlmostEqual(ph["bg_drain_s"], 1.0)
        self.assertAlmostEqual(ph["held_byte_s"], 100 * 4 + 300 * 6)
        self.assertAlmostEqual(ph["fg_in_store_s"], 0.6 + 2.0 - 1.0)   # Gets + Puts - the stall; no scans
        p, cs = CONTRACT["prices"]["price_per_core_second"], CONTRACT["prices"]["storage_price_per_byte_second"]
        for mode, (bw, br, bs) in (("read", (1, 10, 1)), ("write", (10, 1, 1))):
            want = (br * p * 10.0 + bw * p * 3.0 + bs * cs * 2200) / 1000
            self.assertAlmostEqual(ph["J_phys_per_op"][mode], want, delta=1e-12 * want)
            self.assertAlmostEqual(sum(ph["parts"][mode].values()), want, delta=1e-12 * want)
            self.assertAlmostEqual(ph["J_phys_instore_per_op"][mode], want - br * p * (10.0 - 1.6) / 1000,
                                   delta=1e-12 * want)

    def test_a_missing_timer_or_stamp(self):
        row = dict(self.ROW, scan_operations=5.0)             # scans ran but their latency is missing
        self.assertIsNone(RS.physical(host_log(), row, CONTRACT, ["read"], 10)["fg_in_store_s"])
        self.assertIsNone(RS.physical(host_log(), row, CONTRACT, ["read"], 10)["J_phys_instore_per_op"]["read"])
        self.assertIsNone(RS.physical([r for r in host_log() if r.get("name") != "drain_end"], self.ROW, CONTRACT,
                                      ["read"], 10))

    def test_on_the_real_host_log(self):
        with gzip.open(FIXTURE, "rt") as fh:
            recs = [json.loads(x) for x in fh if x.strip()]
        ph = RS.physical(recs, {}, CONTRACT, ["write"], 10)
        self.assertEqual(ph["ops"], 2_000_000)
        self.assertAlmostEqual(ph["wall_s"], (204423511298 - 204397288224) / 1e6)
        self.assertGreater(ph["bg_s"], 0)
        self.assertGreater(ph["bg_drain_s"], 0)
        self.assertLess(ph["bg_drain_s"], ph["bg_s"])
        self.assertGreater(ph["held_byte_s"], 20.8e9 * ph["wall_s"])   # H stays above 20.8 GB in this run
        self.assertLess(ph["held_byte_s"], 21.1e9 * ph["wall_s"])
        self.assertIsNone(ph["fg_in_store_s"])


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

    def completed_run(self, online: str, real_log=False):
        (self.rundir / "COMPLETED").touch()
        (self.rundir / "metadata.env").write_text(
            f"arm=turn_vdn\nsize_ratio=5\nmax_bytes_for_level_base={256 * 2 ** 20}\n"
            f"level0_file_num_compaction_trigger=8\nonline_prices={online}\n")
        if real_log:
            with gzip.open(FIXTURE, "rb") as src, open(self.rundir / "host_log.jsonl", "wb") as dst:
                shutil.copyfileobj(src, dst)
        else:
            (self.rundir / "host_log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in host_log()))
        (self.rundir / "plugin_config.json").write_text(json.dumps({"mode": "hold", "c_w": 1.0}))

    def test_without_prices_a_run_gets_no_priced_block(self):
        self.completed_run("0")
        out = RS.summarize(self.rundir, None, None, 10, ["read", "write"])
        self.assertEqual((out["status"], out["pricing"]), ("ok", "calibrated"))
        self.assertNotIn("priced", out)
        self.assertEqual(set(out["physical"]["J_phys_per_op"]), {"read"})   # a controller run: its own priority
        self.assertEqual(out["problems"], [])

    @unittest.skipUnless(has_learner(), "the learner's pricer needs torch")
    def test_an_online_priced_run_is_not_a_price_mismatch(self):
        self.completed_run("1", real_log=True)
        out = RS.summarize(self.rundir, PRICES6, {"W1": 50000.0}, 10, ["read"])
        self.assertEqual(out["pricing"], "online")
        self.assertIsNone(out["priced"]["read"]["own_prices_match"])
        self.assertEqual(out["problems"], [])
        self.completed_run("0", real_log=True)
        out = RS.summarize(self.rundir, PRICES6, {"W1": 50000.0}, 10, ["read"])
        self.assertIs(out["priced"]["read"]["own_prices_match"], False)
        self.assertEqual(len(out["problems"]), 1)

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
