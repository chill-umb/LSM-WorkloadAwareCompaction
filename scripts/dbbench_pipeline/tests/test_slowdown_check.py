"""slowdown_check.py (C6-1, 2026-12-14): the observed extra Get time per
running L0 merge from 1 s statistics dumps and host-log job spans, against
the model's prediction from the machine's prices."""

import json
import random
import tempfile
import time
import unittest
from pathlib import Path

import slowdown_check as sc

T0 = 1_800_000_000.0   # epoch seconds of the run's start


def log_time(sec: float) -> str:
    lt = time.localtime(int(sec))
    return time.strftime("%Y/%m/%d-%H:%M:%S", lt) + f".{int((sec % 1) * 1e6):06d}"


def fake_run(folder: Path, l0_us: float = 0.7, seconds: int = 200, seed: int = 1) -> None:
    """A run whose Gets take 3.5 us + l0_us per running L0 merge; L0 merges
    run for 0.3 s every other second, deep merges at random."""
    rng = random.Random(seed)
    steady0 = 5_000_000
    recs = [{"type": "header", "t_us": steady0, "wall_us": int(T0 * 1e6)}]
    st = lambda s: steady0 + int(s * 1e6)
    recs.append({"type": "stamp", "name": "measure_start", "t_us": st(1), "op": 0})
    job = 1
    busy = {}
    for sec in range(2, seconds):
        if sec % 2 == 0:
            a, b = sec + 0.2, sec + 0.5
            recs += [{"type": "job_begin", "job": job, "t_us": st(a)},
                     {"type": "job_end", "job": job, "t_us": st(b), "ok": 1, "trivial": 0,
                      "start_level": 0, "s": 1, "o": 1, "x": 1}]
            busy[sec] = 0.3
            job += 1
    recs.append({"type": "stamp", "name": "drain_start", "t_us": st(seconds), "op": 0})
    (folder / "host_log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))
    lines, gets, us, probes, blocks = [], 0, 0, 0, 0
    for sec in range(0, seconds + 1):
        n = 200_000
        per = 3.5 + l0_us * busy.get(sec - 1, 0.0) + rng.gauss(0, 0.01)
        if sec > 0:
            gets += n
            us += int(per * n)
            probes += int(4.68 * n)
            blocks += int(1.05 * n)
        lines.append(f"{log_time(T0 + sec)} 1234 [db/db_impl/db_impl.cc:869] STATISTICS:")
        lines.append(f" rocksdb.number.keys.read COUNT : {gets}")
        lines.append(f"rocksdb.point.sst.probe COUNT : {probes}")
        lines.append(f"rocksdb.bloom.filter.full.positive COUNT : {blocks}")
        lines.append(f"rocksdb.db.get.micros P50 : 3.0 P95 : 5.0 P99 : 9.0 P100 : 99.0 "
                     f"COUNT : {gets} SUM : {us}")
        lines.append(f"{log_time(T0 + sec + 0.001)} 1234 [db/db_impl/db_impl.cc:1289] other entry")
    (folder / "rocksdb_LOG.txt").write_text("\n".join(lines) + "\n")


PRICES = {"core_seconds_per_unit": {"c_f": 0.175e-6, "c_blk": 2.42e-6, "c_mt": 0.35e-6,
                                     "c_get0": 0.20e-6},
          "kappa": {"J": {x: {"l0": k} for x, k in
                          (("probe", 0.104), ("block", 0.185), ("memtable", 0.185),
                           ("get0", 0.185))}}}


class SlowdownCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)

    def test_the_dumps_parse(self):
        fake_run(self.run_dir, seconds=10)
        dumps = sc.stat_dumps((self.run_dir / "rocksdb_LOG.txt").read_text())
        self.assertEqual(11, len(dumps))
        self.assertEqual(200_000, dumps[1]["tick"]["rocksdb.number.keys.read"])
        self.assertAlmostEqual(T0 * 1e6 + 1e6, dumps[1]["wall_us"], delta=2)

    def test_observed_and_predicted(self):
        fake_run(self.run_dir, l0_us=0.7)
        out = sc.check(self.run_dir, PRICES)
        self.assertGreater(out["intervals"], 150)
        self.assertAlmostEqual(0.7, out["observed_us_per_l0_job"], delta=0.03)
        want = 4.68 * 0.175 * 0.104 + 1.05 * 2.42 * 0.185 + 0.35 * 0.185 + 0.20 * 0.185
        self.assertAlmostEqual(want, out["predicted_us_per_l0_job"], delta=0.01)
        self.assertAlmostEqual(want / 0.7, out["ratio"], delta=0.05)
        self.assertFalse(out["warning"])

    def test_a_wrong_kappa_is_flagged(self):
        fake_run(self.run_dir, l0_us=0.3)
        out = sc.check(self.run_dir, PRICES)
        self.assertTrue(out["warning"])   # ~0.66 predicted against 0.3 observed

    def test_too_few_intervals(self):
        fake_run(self.run_dir, seconds=12)
        self.assertIn("not measured", sc.check(self.run_dir, PRICES)["note"])


if __name__ == "__main__":
    unittest.main()
