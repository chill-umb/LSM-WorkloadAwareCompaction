"""Host log schema 5 (2026-12-15, online prices; lib/rocksdb/db/
rl_cost_sampler.h): the header's cost_stride and cost_clk_ns, the "cost"
records' shape, none while the stride is 0, and cost_sums over an operation
window; on the evaluator fixture converted to schema 3 and then to 5."""

import copy
import unittest

import host_log
from tests.test_suite_evaluator import schema3
from tests.test_cost_model_v2 import rewrite
from tests.test_evaluator import Run

N_METRICS = len(host_log.COST_METRICS)
WIDTH = host_log.COST_ROW_WIDTH


def cost_rows(scale=1):
    """13 rows: metric m has nanos 100 m + b and count b + 1 in bucket b, and
    multi_jobs 2 (count in the multi bucket is 5) for every metric."""
    rows = []
    for m in range(N_METRICS):
        row = []
        for b in range(len(host_log.COST_BUCKETS)):
            row += [scale * (100 * m + b), scale * (b + 1)]
        rows.append(row + [scale * 10])
    return rows


def to_schema5(stride=64, clk=21, cost=True):
    """Header fields; a cost record right before each stamp (op = the record
    before it), the first with scale 1, every later one scale 2."""
    def convert(records):
        out = []
        for r in records:
            r = copy.deepcopy(r)
            if r["type"] == "header":
                r.update(schema=5, cost_stride=stride, cost_clk_ns=clk)
            if r["type"] == "stamp" and cost:
                op = next((x["op"] for x in reversed(out) if "op" in x), 0)
                scale = 2 if any(x["type"] == "cost" for x in out) else 1
                out.append({"type": "cost", "t_us": r["t_us"], "op": op,
                            "clk_ns": clk, "m": cost_rows(scale)})
            out.append(r)
        return out
    return convert


class Schema5Test(unittest.TestCase):
    def log(self, convert):
        run = Run()
        self.addCleanup(run.close)
        schema3(run)
        rewrite(run, convert)
        return host_log.load(run.dir / "host_log.jsonl")

    def test_a_clean_log_checks(self):
        records = self.log(to_schema5())
        self.assertEqual(host_log.check(records), [])
        self.assertTrue(any(r["type"] == "cost" for r in records))

    def test_stride_zero_needs_no_cost_records(self):
        self.assertEqual(host_log.check(self.log(to_schema5(0, 0, cost=False))), [])
        problems = host_log.check(self.log(to_schema5(0, 0)))
        self.assertIn("cost records with cost_stride 0", " ".join(problems))

    def test_faults_are_found(self):
        def broken(mutate):
            def convert(records):
                records = to_schema5()(records)
                mutate(records)
                return records
            return " ".join(host_log.check(self.log(convert)))

        def no_clk(records):
            del records[0]["cost_clk_ns"]

        def negative_stride(records):
            records[0]["cost_stride"] = -1

        def short_row(records):
            next(r for r in records if r["type"] == "cost")["m"][3].pop()

        def twelve_rows(records):
            next(r for r in records if r["type"] == "cost")["m"].pop()

        def negative_value(records):
            next(r for r in records if r["type"] == "cost")["m"][0][0] = -5

        def other_clock(records):
            next(r for r in records if r["type"] == "cost")["clk_ns"] = 99

        self.assertIn("without non-negative cost_stride", broken(no_clk))
        self.assertIn("without non-negative cost_stride", broken(negative_stride))
        for mutate in (short_row, twelve_rows, negative_value, other_clock):
            with self.subTest(mutate.__name__):
                self.assertIn(f"is not {N_METRICS} rows of {WIDTH}", broken(mutate))

    def test_cost_sums_over_a_window(self):
        records = self.log(to_schema5())
        costs = [r for r in records if r["type"] == "cost"]
        self.assertGreaterEqual(len(costs), 2)
        first = costs[0]["op"]
        upto = len([r for r in costs if r["op"] <= first])  # the first + ties
        later = len(costs) - upto
        everything = host_log.cost_sums(records)
        after_first = host_log.cost_sums(records, op0=first)
        only_first = host_log.cost_sums(records, op1=first)
        # Metric 4 (probe_neg), bucket 2 (deep): nanos 402 and count 3 in a
        # scale-1 record, twice that in a scale-2 one.
        self.assertEqual(only_first["probe_neg"]["nanos"][2],
                         402 + 804 * (upto - 1))
        self.assertEqual(after_first["probe_neg"]["nanos"][2], 804 * later)
        self.assertEqual(after_first["probe_neg"]["count"][2], 6 * later)
        self.assertEqual(everything["probe_neg"]["count"][4],
                         5 + 10 * (len(costs) - 1))
        self.assertEqual(everything["put"]["multi_jobs"],
                         10 + 20 * (len(costs) - 1))
        self.assertEqual(set(everything), set(host_log.COST_METRICS))

if __name__ == "__main__":
    unittest.main()
