"""03's fingerprint and fingerprint.py's parser must stay in lockstep
(CLAUDE.md gotcha).

The fingerprint line is taken from 03's own source and expanded by bash, so a
new segment added to one side without the other fails here.
"""
import re
import subprocess
import unittest
from pathlib import Path

import fingerprint as select

PIPELINE = Path(__file__).resolve().parents[1]

SAMPLE = {
    "WORKLOAD_PROFILE": "assoc-v1", "size_label": "10M", "ratio": "2",
    "KEY_SIZE": "16", "VALUE_SIZE": "960", "WRITE_BUFFER_SIZE": "2097152",
    "TARGET_FILE_SIZE": "2097152", "BLOCK_SIZE": "4096",
    "MAX_BYTES_FOR_LEVEL_BASE": "16777216", "NUM_LEVELS": "7",
    "effective_l0_compaction": "4", "effective_l0_slowdown": "20",
    "effective_l0_stop": "36", "effective_priority": "3",
    "LOAD_PERCENT": "29", "MIX_GET_RATIO": "0.806", "MIX_PUT_RATIO": "0.159",
    "MIX_SEEK_RATIO": "0.035", "SCAN_LENGTH": "0",
    "MIX_MAX_SCAN_LENGTH": "10000", "SKEW_FINGERPRINT": ":skew30-925.5",
    "BLOCK_CACHE_SIZE": "8388608", "BLOOM_BITS": "10",
    "MAX_BACKGROUND_JOBS": "2", "THREADS": "1", "DISABLE_WAL": "0",
    "USE_DIRECT_IO": "0", "MULTIPLIER_FINGERPRINT": "", "TTL_FINGERPRINT": "",
    "POWER_FINGERPRINT": "", "SUITE_FINGERPRINT": "", "TREE_FINGERPRINT": "",
    "PREWARM_FINGERPRINT": "",
    "SETTLE_FINGERPRINT": "", "QBAR_FINGERPRINT": "",
    "PRICES_FINGERPRINT": "", "PLUGIN_FINGERPRINT": "",
    "SOFT_PENDING_BYTES": "68719476736", "HARD_PENDING_BYTES": "274877906944",
    "DBBENCH_SHA256": "a" * 64, "RESEARCH_OBJECTIVE_SHA256": "b" * 64,
}


def fingerprint_from_03(**overrides):
    source = (PIPELINE / "lib" / "run_experiment.sh").read_text()
    line = re.search(r'^\s*fingerprint="[^\n]*"$', source, re.M).group(0)
    values = {**SAMPLE, **overrides}
    script = "".join(f"{k}='{v}'\n" for k, v in values.items())
    script += line.strip() + '\nprintf %s "$fingerprint"\n'
    return subprocess.run(["bash", "-euc", script], check=True,
                          capture_output=True, text=True).stdout


class FingerprintTest(unittest.TestCase):
    def test_unscaled_run_parses_without_ltm(self):
        options = select.parse_fingerprint_options(fingerprint_from_03())
        self.assertEqual(options["level_target_multipliers"], "off")
        self.assertEqual(options["size_ratio"], 2)
        self.assertEqual(options["keyrange_num"], 30)

    def test_ttl_reaches_the_fingerprint_and_parses(self):
        """2026-11-22: options.ttl as ttl<N>; absent on runs with RocksDB's default ttl."""
        options = select.parse_fingerprint_options(fingerprint_from_03(TTL_FINGERPRINT=":ttl0"))
        self.assertEqual(options["ttl_seconds"], 0)
        options = select.parse_fingerprint_options(
            fingerprint_from_03(TTL_FINGERPRINT=":ttl0", MULTIPLIER_FINGERPRINT=":ltm1x2"))
        self.assertEqual((options["ttl_seconds"], options["level_target_multipliers"]), (0, "1x2"))
        self.assertIsNone(select.parse_fingerprint_options(fingerprint_from_03())["ttl_seconds"])

    def test_multipliers_reach_the_fingerprint_and_parse(self):
        fingerprint = fingerprint_from_03(
            MULTIPLIER_FINGERPRINT=":ltm1x1x1x1x1x2x1")
        options = select.parse_fingerprint_options(fingerprint)
        self.assertEqual(options["level_target_multipliers"], "1x1x1x1x1x2x1")

    def test_old_capacity_runs_still_parse(self):
        fingerprint = fingerprint_from_03().replace(":dio0:", ":dio0:cap1x1.5x1:")
        options = select.parse_fingerprint_options(fingerprint)
        self.assertEqual(options["static_capacity_scales"], "1x1.5x1")
        self.assertEqual(options["level_target_multipliers"], "off")

    def test_older_runs_parse_without_programme1_segments(self):
        options = select.parse_fingerprint_options(fingerprint_from_03())
        for name in ("key_dist_a", "key_dist_b", "settle_hold_seconds",
                     "reference_rate", "prices_sha256", "plugin_sha256",
                     "plugin_config_sha256", "mix_phases", "tree_keys",
                     "tree_seed", "tree_sha256", "prewarm"):
            self.assertIsNone(options[name], name)
        # D-29's generator options: absent is db_bench as released.
        self.assertEqual((options["decouple_query"], options["decouple_sizes"],
                          options["mix_insert_ratio"]), (0, 0, 0.0))

    def test_suite_segments_reach_the_fingerprint_and_parse(self):
        # PREREGISTRATION D-29 §1 and D-27 §4: decoupling, W4's inserts,
        # W5's phases (":" and ";" written "_" and "~") and the tree.
        phases = "13333333:0.1:0.9:0;13333333:0.5:0.5:0;13333334:0.9:0.1:0"
        encoded = phases.replace(":", "_").replace(";", "~")
        fingerprint = fingerprint_from_03(
            SKEW_FINGERPRINT="",
            SUITE_FINGERPRINT=":dec11:ins0.9:ph" + encoded,
            TREE_FINGERPRINT=":tree20000000-1000-" + "f" * 64,
            LOAD_PERCENT="0", size_label="40M")
        options = select.parse_fingerprint_options(fingerprint)
        self.assertEqual((options["decouple_query"], options["decouple_sizes"]),
                         (1, 1))
        self.assertEqual(options["mix_insert_ratio"], 0.9)
        self.assertEqual(options["mix_phases"], phases)
        self.assertEqual((options["tree_keys"], options["tree_seed"],
                          options["tree_sha256"]), (20000000, 1000, "f" * 64))
        self.assertEqual((options["size_millions"], options["load_percent"]),
                         (40, 0))
        # Query decoupling alone, as an exploratory run might use it.
        options = select.parse_fingerprint_options(
            fingerprint_from_03(SUITE_FINGERPRINT=":dec10"))
        self.assertEqual((options["decouple_query"], options["decouple_sizes"],
                          options["mix_phases"]), (1, 0, None))

    def test_c5_a_prewarmed_tree_copy_reaches_the_fingerprint_and_parses(self):
        """2026-12-14 (C5): :prewarm1 follows the tree only when the copy was
        read into RAM; without it a tree run's fingerprint is unchanged."""
        tree = ":tree20000000-1000-" + "f" * 64
        plain = fingerprint_from_03(TREE_FINGERPRINT=tree, LOAD_PERCENT="0")
        warm = fingerprint_from_03(TREE_FINGERPRINT=tree, LOAD_PERCENT="0",
                                   PREWARM_FINGERPRINT=":prewarm1")
        self.assertNotIn("prewarm", plain)
        self.assertIn(tree + ":prewarm1:cache", warm)
        self.assertIsNone(select.parse_fingerprint_options(plain)["prewarm"])
        options = select.parse_fingerprint_options(warm)
        self.assertEqual(options["prewarm"], 1)
        self.assertEqual(options["tree_keys"], 20000000)
        self.assertEqual({k: v for k, v in options.items() if k != "prewarm"},
                         {k: v for k, v in select.parse_fingerprint_options(plain).items()
                          if k != "prewarm"})

    def test_a_controller_arm_carries_its_plugin_and_config(self):
        fingerprint = fingerprint_from_03(
            SETTLE_FINGERPRINT=":settle10", PRICES_FINGERPRINT=":prices" +
            "c" * 64, PLUGIN_FINGERPRINT=":plugin" + "d" * 64 + ":pcfg" +
            "e" * 64)
        options = select.parse_fingerprint_options(fingerprint)
        self.assertEqual(options["prices_sha256"], "c" * 64)
        self.assertEqual(options["plugin_sha256"], "d" * 64)
        self.assertEqual(options["plugin_config_sha256"], "e" * 64)
        with self.assertRaises(SystemExit):  # the two travel together
            select.parse_fingerprint_options(
                fingerprint.replace(":pcfg" + "e" * 64, ""))
        self.assertIsNone(options["scan_sample_stride"])
        self.assertIsNone(options["cost_sample_stride"])

    def test_a_controller_arms_cost_stride_travels_with_its_plugin(self):
        """2026-12-15 (host log schema 5): coststride<N> sits inside the plugin
        segment, after an optional scanstride, so a native cannot carry it."""
        plugin = ":plugin" + "d" * 64 + ":pcfg" + "e" * 64
        for tail, scan in ((":coststride64", None), (":scanstride16:coststride64", 16)):
            options = select.parse_fingerprint_options(
                fingerprint_from_03(PLUGIN_FINGERPRINT=plugin + tail))
            self.assertEqual((options["scan_sample_stride"], options["cost_sample_stride"]),
                             (scan, 64), tail)
        for bad in (":coststride64", plugin + ":coststride64:scanstride16"):
            with self.subTest(bad), self.assertRaises(SystemExit):
                select.parse_fingerprint_options(fingerprint_from_03(PLUGIN_FINGERPRINT=bad))

    def test_a_controller_arms_scan_stride_travels_with_its_plugin(self):
        """2026-11-29: scanstride<N> sits inside the plugin segment, so a
        fingerprint that samples scans without a plugin (a native) is refused."""
        plugin = ":plugin" + "d" * 64 + ":pcfg" + "e" * 64
        options = select.parse_fingerprint_options(
            fingerprint_from_03(PLUGIN_FINGERPRINT=plugin + ":scanstride16"))
        self.assertEqual((options["plugin_sha256"], options["scan_sample_stride"]),
                         ("d" * 64, 16))
        with self.assertRaises(SystemExit):
            select.parse_fingerprint_options(
                fingerprint_from_03(PLUGIN_FINGERPRINT=":scanstride16"))

    def test_programme1_segments_reach_the_fingerprint_and_parse(self):
        fingerprint = fingerprint_from_03(
            SKEW_FINGERPRINT="", POWER_FINGERPRINT=":pow0.002312-0.3467",
            MULTIPLIER_FINGERPRINT=":ltm1x0.75x0.75",
            SETTLE_FINGERPRINT=":settle10", QBAR_FINGERPRINT=":qbar58332.0",
            PRICES_FINGERPRINT=":prices" + "c" * 64)
        options = select.parse_fingerprint_options(fingerprint)
        self.assertEqual((options["key_dist_a"], options["key_dist_b"]),
                         (0.002312, 0.3467))
        self.assertEqual(options["keyrange_num"], 1)
        self.assertEqual(options["level_target_multipliers"], "1x0.75x0.75")
        self.assertEqual(options["settle_hold_seconds"], 10)
        self.assertEqual(options["reference_rate"], 58332.0)
        self.assertEqual(options["prices_sha256"], "c" * 64)


if __name__ == "__main__":
    unittest.main()
