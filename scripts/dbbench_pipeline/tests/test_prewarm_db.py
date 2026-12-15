"""prewarm_db.py (C5, 2026-12-14): reads a database folder into the page
cache, proves residency with mincore, writes its record, and fails when the
tables cannot be made resident."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import prewarm_db as pw

LIB = Path(__file__).resolve().parents[1] / "lib"


def evict(folder: Path) -> None:
    os.sync()
    for path in folder.iterdir():
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


class PrewarmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "db"
        self.db.mkdir()
        for n in range(3):
            (self.db / f"00000{n}.sst").write_bytes(os.urandom(300_000 + n))
        (self.db / "MANIFEST-000005").write_bytes(b"m" * 1000)
        (self.db / "CURRENT").write_text("MANIFEST-000005\n")

    def test_residency_counts_only_tables(self):
        r = pw.residency(self.db)
        self.assertEqual(3, r["files"])
        self.assertEqual(900_003, r["bytes"])
        self.assertEqual(sum((300_000 + n + pw.PAGE - 1) // pw.PAGE for n in range(3)), r["pages"])

    def test_evicted_tables_are_read_back_and_recorded(self):
        evict(self.db)
        out = Path(self.tmp.name) / "prewarm.json"
        done = subprocess.run([sys.executable, str(LIB / "prewarm_db.py"), str(self.db),
                               "--out", str(out)], capture_output=True, text=True)
        self.assertEqual(0, done.returncode, done.stderr)
        record = json.loads(out.read_text())
        self.assertTrue(record["ok"])
        self.assertGreaterEqual(record["final_pct"], 99.9)
        self.assertGreaterEqual(len(record["passes"]), 1)
        self.assertGreaterEqual(record["passes"][0]["read_bytes"], 900_003 + 1000)
        self.assertLess(record["before"]["pct"], 100.0)   # the eviction took
        self.assertIn("memory_max", record)
        self.assertFalse(out.with_name(out.name + ".tmp").exists())

    def test_it_fails_when_residency_stays_too_low(self):
        # A target no table can reach in one pass stands in for a cap too small.
        real = pw.residency
        pw.residency = lambda folder: {**real(folder), "pct": 50.0}
        try:
            record = pw.prewarm(self.db, min_pct=99.9, max_passes=2)
        finally:
            pw.residency = real
        self.assertFalse(record["ok"])
        self.assertEqual(2, len(record["passes"]))

    def test_a_folder_without_tables_is_refused(self):
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        done = subprocess.run([sys.executable, str(LIB / "prewarm_db.py"), str(empty)],
                              capture_output=True, text=True)
        self.assertEqual(1, done.returncode)
        self.assertIn("no *.sst", done.stderr)


if __name__ == "__main__":
    unittest.main()
