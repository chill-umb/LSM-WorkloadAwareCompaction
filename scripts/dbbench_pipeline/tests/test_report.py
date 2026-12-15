"""lib/batch_spec.py and 12_report.py: a malformed spec is refused with every problem named, a machine's
calibration is found; the report, on hand-made run summaries of a one-block batch, puts the right numbers in the
summary, the problems, the table and the appendix, and says when a run or a block is missing."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import batch_spec

PIPELINE = Path(__file__).resolve().parents[1]
SPEC = {"name": "t1", "ops_m": 40, "beta_star": 10, "workloads": ["W1"], "priorities": ["read"],
        "action_bounds": "b.json", "controller_rules": "r.json",
        "arms": [{"tag": "tn", "role": "native", "arm": "native", "about": "RocksDB as shipped"},
                 {"tag": "tc", "role": "control", "arm": "turn_vdn", "base": "c.json", "about": "L0 only"},
                 {"tag": "tf", "role": "treatment", "arm": "turn_vdn", "base": "f.json", "about": "deep levels"}],
        "machines": [{"name": "pr", "ip": "10.0.0.1", "seed_base": 1000,
                      "blocks": [{"T": 2, "L1": 128, "K": 4}, {"T": 2, "L1": 256, "K": 8}]}]}


def write_spec(d: Path, spec=SPEC) -> Path:
    p = d / "spec.json"
    p.write_text(json.dumps(spec))
    return p


class SpecTest(unittest.TestCase):
    def test_a_good_spec_loads_with_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = batch_spec.load(write_spec(Path(tmp)))
        self.assertEqual((spec["ttl"], spec["time_limit_min"], spec["disk_floor_gb"]), (0, 600, 100))
        self.assertEqual([a["tag"] for a in batch_spec.arms(spec, "treatment")], ["tf"])
        self.assertEqual(batch_spec.setting(spec["machines"][0]["blocks"][1]), "T2-l1256-k8")
        self.assertEqual(batch_spec.results_root(spec), batch_spec.REPO / "db" / "t1")

    def test_every_problem_is_named(self):
        bad = copy.deepcopy(SPEC)
        bad["arms"].append({"tag": "tf", "role": "native", "arm": "learned"})
        bad["arms"][1].pop("base")
        bad["machines"][0]["blocks"].append({"T": 2, "L1": 128, "K": 4})
        bad["priorities"] = ["fast"]
        problems = batch_spec.check(bad)
        for text in ("arm tags repeat", "one native arm", "arm 'learned' is native", "needs its base settings",
                     "twice", "priorities are among"):
            self.assertTrue(any(text in p for p in problems), (text, problems))
        self.assertIn("ops_m missing", "; ".join(batch_spec.check({**SPEC, "ops_m": "40"})))
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "arm tags repeat"):
                batch_spec.load(write_spec(Path(tmp), bad))

    def test_the_machine_calibration(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("HOME")
            os.environ["HOME"] = tmp
            try:
                base = Path(tmp) / "node_ops" / "machine-cal"
                (base / "this-machine-T9").mkdir(parents=True)
                m = {"name": "w1"}
                self.assertEqual(batch_spec.calibration(m, 9), base / "this-machine-T9")
                self.assertEqual(batch_spec.calibration(m, 5), base / "this-machine")
                self.assertEqual(batch_spec.calibration({"calibration": {"5": "/c5"}}, 5), Path("/c5"))
                self.assertEqual(batch_spec.calibration({"calibration": "/c"}, 5), Path("/c"))
            finally:
                os.environ["HOME"] = old


def priced(J, parts, merge=None, drain=None, ops=40_000_000, secs=800.0):
    return {"sig": "s", "beta": [1.0, 10.0, 1.0], "windows": 625, "ops": ops, "secs": secs, "J": J,
            "parts": parts, "merge": merge or {"0": [1.0, 100.0]}, "drain_bytes": drain or {}}


def summary(tag, arm, J, ra, wa, get, tput, k_end=None, status="ok", setting="T2-l1128-k4"):
    parts = [0.0] * 16
    parts[7] = J * 0.6      # read work
    parts[9] = J * 0.4      # L0 merges
    s = {"schema": 1, "run": f"/x/{tag}-read-W1/{setting}/40M/T2/{arm}", "status": status,
         "cell": {"tag": tag, "mode": "read", "workload": "W1", "T": 2, "L1": int(setting.split("l1")[1].split("-")[0]),
                  "K": int(setting.split("-k")[1]), "arm": arm, "ops_m": 40}}
    if status != "ok":
        return s
    s.update(metrics={"point_read_amplification": ra, "write_amplification": wa, "space_amplification": 1.1,
                      "scan_amplification": 2.0, "get_latency_avg_us": get, "write_latency_avg_us": 2.0,
                      "scan_latency_avg_us": float("nan"), "throughput_ops_per_second": tput,
                      "measured_operations": 4e7, "settle_ok": 1},
             identity={"dbbench_sha256": "abc123", "root_commit": "f00d"},
             priced={"read": priced(J, parts)}, problems=[])
    if k_end is not None:
        s["decisions"] = {"turns": 625, "k_path": [8, k_end], "k_end": k_end, "trainer_lag_s": 1,
                          "levels": {"1": {"m_path": [1, 0.70710678], "m_end": 0.70710678}}}
    return s


class ReportTest(unittest.TestCase):
    def run_report(self, runs):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for s in runs:
            rel = s["run"].split("/x/")[1]
            d = tmp / "runs" / "pr" / rel
            d.mkdir(parents=True)
            (d / "run_summary.json").write_text(json.dumps(s))
        done = subprocess.run([sys.executable, str(PIPELINE / "12_report.py"), str(write_spec(tmp)),
                               "--runs", str(tmp / "runs"), "--out", str(tmp / "out")],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return (tmp / "out" / "report.md").read_text(), json.loads((tmp / "out" / "report.json").read_text())

    def test_the_numbers_of_a_one_block_batch(self):
        md, js = self.run_report([summary("tn", "native", 10.0, 5.0, 8.0, 4.0, 1000.0),
                                  summary("tc", "turn_vdn", 9.0, 4.0, 10.0, 4.4, 900.0, k_end=2),
                                  summary("tf", "turn_vdn", 8.1, 4.4, 9.0, 4.4, 990.0, k_end=4)])
        # Cost: J per window x 1e6 with no clean-up; control -10% vs native, treatment -10% vs control.
        self.assertIn("| W1 | read | tf | vs control: cheaper in 1 of 1, median -10.0%, range -10.0 .. -10.0% | "
                      "cheaper than native in 1 of 1 (control: 1) |", md)
        self.assertIn("| 2 | 4 | 128 | 2 / 4 | -20.0/+25.0/+0.0 | -10.0 | +10.0/+0.0/–/-10.0 | "
                      "+10.0/-10.0/+0.0 | **-10.0** | +0.0/+0.0/–/+10.0 |", md)
        self.assertIn("- pr T2-l1256-k8: block not run", md)
        self.assertIn("Code: dbbench_sha256 abc123; root_commit f00d", md)
        self.assertIn("K path 84 | sizes L1 1 0.71 | trainer lag 1 s", md)
        self.assertIn("read/write/space/clean-up -6.0/-4.0/+0.0/+0.0 %", md)
        cell = js["cells"][0]
        self.assertAlmostEqual(cell["arms"]["tf"]["cost_vs_native"], -19.0)
        self.assertEqual(js["summary"][0]["cheaper"], 1)

    def test_the_j_phys_column(self):
        runs = [summary("tn", "native", 10.0, 5.0, 8.0, 4.0, 1000.0),
                summary("tc", "turn_vdn", 9.0, 4.0, 10.0, 4.4, 900.0, k_end=2),
                summary("tf", "turn_vdn", 8.1, 4.4, 9.0, 4.4, 990.0, k_end=4)]
        for s, j in zip(runs, (2.0, 1.5, 1.8)):
            s["physical"] = {"J_phys_per_op": {"read": j * 1e-9}}
        md, js = self.run_report(runs)
        self.assertIn("| J_phys % control / tf |", md)
        self.assertIn("| **-10.0** | +0.0/+0.0/–/+10.0 | -25.0 / +20.0 |", md)
        self.assertAlmostEqual(js["cells"][0]["arms"]["tf"]["jphys_vs_native"], -10.0)
        md, js = self.run_report([summary("tn", "native", 10.0, 5.0, 8.0, 4.0, 1000.0),
                                  summary("tc", "turn_vdn", 9.0, 4.0, 10.0, 4.4, 900.0, k_end=2),
                                  summary("tf", "turn_vdn", 8.1, 4.4, 9.0, 4.4, 990.0, k_end=4)])
        self.assertIn("| **-10.0** | +0.0/+0.0/–/+10.0 | – / – |", md)   # summaries without the block

    def test_a_run_not_scored_or_missing_is_a_problem(self):
        md, js = self.run_report([summary("tn", "native", 10.0, 5.0, 8.0, 4.0, 1000.0),
                                  summary("tc", "turn_vdn", 0, 0, 0, 0, 0, status="fallback: config: K 16")])
        self.assertIn("- pr T2-l1128-k4: fallback: config: K 16 (1 runs: control; W1 read)", md)
        self.assertIn("- pr T2-l1128-k4: no run summary (1 runs: tf; W1 read)", md)
        self.assertEqual(js["cells"][0]["arms"], {})


if __name__ == "__main__":
    unittest.main()
