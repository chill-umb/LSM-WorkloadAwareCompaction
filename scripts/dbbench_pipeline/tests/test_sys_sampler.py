"""sys_sampler.py (2026-12-16): parses /proc and /sys records, finds the
run's process by its --db= argument (never itself), reads the host log's
measure_start stamp from whole lines only, and stops for each of its reasons
with an end line."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import sys_sampler as ss

LIB = Path(__file__).resolve().parents[1] / "lib"

MEMINFO = """MemTotal:       63361196 kB
MemFree:        23743380 kB
MemAvailable:   55014000 kB
Cached:         29931864 kB
Dirty:               256 kB
Writeback:             0 kB
SwapTotal:             0 kB
"""
VMSTAT = "nr_dirty 64\nnr_writeback 0\npgscan_kswapd 12\npgscan_direct 3\nnr_free_pages 9\n"
CPUINFO = """processor\t: 0
cpu MHz\t\t: 5432.012

processor\t: 1
cpu MHz\t\t: 3000.000

processor\t: 2
cpu MHz\t\t: 4100.55
"""


def sampler(tmp: Path, *args):
    return [sys.executable, str(LIB / "sys_sampler.py"), "--out", str(tmp / "s.jsonl"), *args]


def lines(tmp: Path) -> list:
    return [json.loads(x) for x in (tmp / "s.jsonl").read_text().splitlines()]


class ParseTest(unittest.TestCase):
    def test_records(self):
        self.assertEqual(ss.parse_meminfo(MEMINFO),
                         {"MemTotal": 63361196, "MemFree": 23743380, "MemAvailable": 55014000,
                          "Cached": 29931864, "Dirty": 256, "Writeback": 0})
        self.assertEqual(ss.parse_vmstat(VMSTAT),
                         {"nr_dirty": 64, "nr_writeback": 0, "pgscan_kswapd": 12, "pgscan_direct": 3})
        disk = ss.parse_diskstat(" 10 1 800 5 20 2 1600 7 0 9 12\n")
        self.assertEqual((disk["read_sectors"], disk["write_sectors"], disk["in_flight"],
                          disk["time_in_queue_ms"]), (800, 1600, 0, 12))
        self.assertNotIn("flush_ios", disk)          # an older kernel's 11 fields
        self.assertEqual(ss.parse_cpu_mhz(CPUINFO, [0, 2, 7]), {"0": 5432.0, "2": 4100.6})
        self.assertEqual(ss.expand_cpus("0-3,8, 10"), [0, 1, 2, 3, 8, 10])
        self.assertEqual(ss.expand_cpus(""), [])

    def test_host_log_tail_reads_whole_lines_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "host_log.jsonl"
            tail = ss.HostLogTail(str(log))
            self.assertIsNone(tail.poll())               # no log yet
            log.write_text('{"type":"header"}\n{"type":"stamp","name":"measure_st')
            self.assertIsNone(tail.poll())               # half a line is not read
            with log.open("a") as f:
                f.write('art","wall_us":123,"op":0}\n')
            self.assertEqual(tail.poll(), 123)
            self.assertEqual(tail.poll(), 123)
            self.assertIsNone(ss.HostLogTail(None).poll())

    def test_block_device_of_a_missing_folder_is_its_parents(self):
        with tempfile.TemporaryDirectory() as tmp:
            here = ss.block_device(Path(tmp))
            self.assertEqual(ss.block_device(Path(tmp) / "not" / "yet"), here)
            if here is not None:
                self.assertTrue(Path(here["stat"]).exists())

    def test_the_run_process_is_found_by_its_db_argument_never_this_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = f"{tmp}/db"
            self.assertIsNone(ss.find_run_pid(db, os.getpid()))
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", f"--db={db}"])
            try:
                deadline = time.time() + 5
                while ss.find_run_pid(db, os.getpid()) is None and time.time() < deadline:
                    time.sleep(0.05)
                self.assertEqual(ss.find_run_pid(db, os.getpid()), child.pid)
                self.assertEqual(ss.find_run_pid(db, child.pid), None)
                self.assertIsNone(ss.find_run_pid(db + "x", os.getpid()))
            finally:
                child.kill()
                child.wait()


class StopTest(unittest.TestCase):
    def test_it_stops_when_the_run_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.8)", f"--db={tmp}/db"])
            subprocess.run(sampler(tmp, "--db-dir", f"{tmp}/db", "--interval", "0.1", "--cpus", "0",
                                   "--max-seconds", "20"), check=True, timeout=30)
            child.wait()
            out = lines(tmp)
            self.assertEqual(out[0]["type"], "header")
            self.assertEqual(out[-1]["reason"], "run ended")
            samples = [r for r in out if r["type"] == "sample"]
            self.assertIn(child.pid, [r["pid"] for r in samples])
            self.assertIsNone(samples[-1]["pid"])
            self.assertIn("0", samples[0]["mhz"])
            self.assertEqual(out[-1]["samples"], len(samples))

    def test_it_stops_after_the_window_past_measure_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            log = tmp / "host_log.jsonl"
            log.write_text('{"type":"header"}\n')
            proc = subprocess.Popen(sampler(tmp, "--db-dir", f"{tmp}/db", "--host-log", str(log),
                                            "--interval", "0.1", "--after-measure", "0.3",
                                            "--max-seconds", "20"))
            time.sleep(0.4)
            now = time.time_ns() // 1000
            with log.open("a") as f:
                f.write(json.dumps({"type": "stamp", "name": "measure_start", "wall_us": now, "op": 0}) + "\n")
            proc.wait(timeout=20)
            out = lines(tmp)
            self.assertEqual(out[-1]["reason"], "window done")
            self.assertEqual(out[-1]["measure_start_wall_us"], now)
            last = [r for r in out if r["type"] == "sample"][-1]
            self.assertGreaterEqual(last["since_measure_s"], 0.3)

    def test_it_stops_on_sigterm_and_at_max_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = subprocess.Popen(sampler(tmp, "--db-dir", f"{tmp}/db", "--interval", "5"))
            deadline = time.time() + 10
            while (not (tmp / "s.jsonl").exists() or len(lines(tmp)) < 2) and time.time() < deadline:
                time.sleep(0.05)
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=10), 0)
            self.assertEqual(lines(tmp)[-1]["reason"], f"signal {int(signal.SIGTERM)}")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            subprocess.run(sampler(tmp, "--db-dir", f"{tmp}/db", "--interval", "0.1",
                                   "--max-seconds", "0.35"), check=True, timeout=20)
            out = lines(tmp)
            self.assertEqual(out[-1]["reason"], "max time")
            self.assertGreaterEqual(out[-1]["samples"], 3)

    def test_bad_arguments_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            ran = subprocess.run(sampler(Path(tmp), "--db-dir", tmp, "--interval", "0"),
                                 capture_output=True, text=True)
            self.assertEqual(ran.returncode, 2)
            self.assertIn("must be positive", ran.stderr)


if __name__ == "__main__":
    unittest.main()
