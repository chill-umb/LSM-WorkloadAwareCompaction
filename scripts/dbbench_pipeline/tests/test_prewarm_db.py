"""prewarm_db.py (C5, 2026-12-14): reads a database folder into the page
cache, proves residency with mincore, writes its record, and fails when the
tables cannot be made resident."""

import contextlib
import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def cli(self, *args):
        return subprocess.run([sys.executable, str(LIB / "prewarm_db.py"), *args],
                              capture_output=True, text=True)

    def test_evict_drops_dirty_tables_and_records_json(self):
        other = self.db.parent / "copy"
        other.mkdir()
        (other / "1.sst").write_bytes(b"x" * (512 * 1024))
        (other / "linked.sst").symlink_to(self.db / "000000.sst")
        (other / "nested").mkdir()
        (other / "nested" / "2.sst").write_bytes(b"x")
        out = self.db.parent / "evict.json"
        done = self.cli("--evict", self.db, other, "--out", out)
        self.assertEqual(done.returncode, 0, done.stderr)
        record = json.loads(out.read_text())
        self.assertEqual(record["mode"], "evict")
        self.assertTrue(record["ok"])
        self.assertEqual(len(record["targets"]), 2)
        self.assertEqual([r["evicted_files"] for r in record["targets"]], [5, 1])
        for folder, r in zip((self.db, other), record["targets"]):
            self.assertEqual(r["dir"], str(folder))
            self.assertEqual(r["scope"], "sst")
            self.assertGreater(r["before"]["pct"], 50)
            self.assertLessEqual(r["final_pct"], 1.0)
            self.assertLessEqual(pw.residency(folder)["pct"], 1.0)
        self.assertFalse(out.with_name(out.name + ".tmp").exists())

    def test_evict_fails_when_residency_stays_high(self):
        err = io.StringIO()
        out = self.db.parent / "failed.json"
        with mock.patch.object(pw, "residency_of", return_value={"pct": 50.0, "bytes": 1000}):
            self.assertFalse(pw.evict([self.db])["ok"])
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(pw.main(["--evict", str(self.db), "--out", str(out)]), 1)
        self.assertIn("still 50.000% resident", err.getvalue())
        self.assertFalse(json.loads(out.read_text())["ok"])

    def test_evict_allow_no_tables_evicts_log_folder_and_excludes_out(self):
        logs = self.db.parent / "logs"
        logs.mkdir()
        self.assertEqual(pw.evict_one(logs, allow_no_tables=True)["final_pct"], 0.0)
        for name in ("rocksdb_LOG.txt", "host_log.jsonl"):
            (logs / name).write_bytes(b"x" * (512 * 1024))
        done = self.cli("--evict", logs)
        self.assertEqual(done.returncode, 1)
        self.assertIn("no *.sst", done.stderr)
        out = logs / "evict.json"
        out.write_text("{}")
        done = self.cli("--evict", "--allow-no-tables", "--out", out, logs)
        self.assertEqual(done.returncode, 0, done.stderr)
        target = json.loads(out.read_text())["targets"][0]
        self.assertEqual(target["scope"], "all")
        self.assertEqual(target["evicted_files"], 2)
        self.assertEqual(target["after"]["files"], 2)
        self.assertEqual(target["evicted_bytes"], 1 << 20)
        self.assertLessEqual(target["final_pct"], 1.0)

    def test_evict_handles_read_only_fsync_but_propagates_io_errors(self):
        with mock.patch.object(pw.os, "fsync", side_effect=OSError(errno.EINVAL, "unsupported")):
            self.assertTrue(pw.evict_one(self.db, max_pct=100.0)["ok"])
        with mock.patch.object(pw.os, "fsync", side_effect=OSError(errno.EIO, "I/O error")):
            with self.assertRaises(OSError) as caught:
                pw.evict_one(self.db)
            self.assertEqual(caught.exception.errno, errno.EIO)

    def test_prewarm_rejects_multiple_dirs(self):
        done = self.cli(self.db, self.db)
        self.assertEqual(done.returncode, 2)
        self.assertIn("prewarm takes exactly one database folder", done.stderr)

    def test_evict_refuses_invalid_limits(self):
        for limit in ("-1", "100.1", "nan"):
            with self.subTest(limit=limit):
                self.assertEqual(self.cli("--evict", self.db, "--max-pct", limit).returncode, 2)

    def test_sweep_recursively_evicts_respects_min_bytes_and_skips_symlinks(self):
        root = Path(self.tmp.name) / "sweep_root"
        sub = root / "a" / "b"
        sub.mkdir(parents=True)
        big = sub / "big.sst"
        small = sub / "small.txt"
        big.write_bytes(os.urandom(600_000))
        small.write_bytes(b"s" * 1024)
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        out_file = outside / "outside.sst"
        out_file.write_bytes(os.urandom(600_000))
        (root / "link_dir").symlink_to(outside)
        (sub / "link_file.sst").symlink_to(out_file)
        out = root / "sweep.json"
        done = self.cli("--sweep", root, "--min-bytes", "500000", "--out", out)
        self.assertEqual(done.returncode, 0, done.stderr)
        rec = json.loads(out.read_text())
        self.assertEqual(rec["mode"], "sweep")
        self.assertTrue(rec["ok"])
        target = rec["targets"][0]
        self.assertEqual(target["evicted_files"], 1)
        self.assertEqual(target["evicted_bytes"], 600_000)
        self.assertLessEqual(pw.residency_of([big])["pct"], 1.0)
        # Symlink target outside root was not touched.
        self.assertGreater(pw.residency_of([out_file])["pct"], 50.0)
        # Mutually exclusive flags and negative min-bytes refused.
        self.assertEqual(self.cli("--evict", "--sweep", root).returncode, 2)
        self.assertEqual(self.cli("--sweep", root, "--min-bytes", "-1").returncode, 2)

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
