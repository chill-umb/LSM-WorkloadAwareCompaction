"""10_run_batch.py and 11_machines.py: the queue is validated whole before any run (a start K the plugin
refuses, a missing q-bar), the stub plans the runs in the batch's order with each arm's settings (its base plus
the spec's edits and the machine's c_set), and the per-run checks (command against the native twin, ttl, plugin
config, trainer lag) and the status line read the files as written."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_plugin_config import PRICES6

PIPELINE = Path(__file__).resolve().parents[1]
REPO = PIPELINE.parents[1]


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, PIPELINE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


RB = load("run_batch_10", "10_run_batch.py")
MA = load("machines_11", "11_machines.py")
TURN = json.loads((REPO / "config" / "turn_settings.json").read_text())


def kit(root: Path, blocks, workloads=("W1", "W2"), qbar=None, name="tb") -> Path:
    home, k = root / "home", root / "kit"
    cal = home / "node_ops" / "machine-cal" / "this-machine"
    cal.mkdir(parents=True)
    (cal / "MACHINE_CALIBRATED").write_text("sealed\n")
    (cal / "prices.machine.json").write_text(json.dumps(PRICES6))
    (cal / "qbar.json").write_text(json.dumps(qbar or {w: 50000.0 for w in workloads}))
    (cal / "turn_settings.machine.json").write_text(json.dumps({"trainer": {"c_set": 3.1e-8}}))
    k.mkdir()
    (k / "base.json").write_text(json.dumps(TURN))
    (k / "bounds.json").write_text(json.dumps({"k0_min": 2, "k0_cap": 8}))
    (k / "rules.json").write_text(json.dumps({"b_max": 1.0}))
    spec = {"name": name, "ops_m": 40, "beta_star": 10, "workloads": list(workloads),
            "priorities": ["write", "read"], "action_bounds": "bounds.json", "controller_rules": "rules.json",
            "env": {"DECAY": 0, "LEVEL_READS": 1},
            "arms": [{"tag": "n", "role": "native", "arm": "native"},
                     {"tag": "c", "role": "control", "arm": "turn_vdn", "base": "base.json", "env": {"L0_BILL": 1}},
                     {"tag": "f", "role": "treatment", "arm": "turn_vdn", "base": "base.json",
                      "set": {"trainer.gamma": 0.5, "plugin.turn_acting": 2}, "scan_stride": 16}],
            "machines": [{"name": "pr", "ip": "10.9.9.9", "seed_base": 5000, "blocks": blocks}]}
    (k / "spec.json").write_text(json.dumps(spec))
    return k


def stub(root: Path, name="tb"):
    done = subprocess.run([sys.executable, str(PIPELINE / "10_run_batch.py"), str(root / "kit" / "spec.json"), "pr",
                           "--stub"], capture_output=True, text=True, env={**os.environ, "HOME": str(root / "home")})
    log = (root / "home" / "node_ops" / name / "stub.log").read_text()
    return done, log


class QueueTest(unittest.TestCase):
    def test_the_stub_plans_every_run_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kit(root, [{"T": 2, "L1": 128, "K": 4, "estimate_min": 10}, {"T": 2, "L1": 256, "K": 8}])
            done, log = stub(root)
            self.assertEqual(done.returncode, 0, log)
            self.assertTrue(log.rstrip().endswith("SKIPPED=0\nEXIT=0"), log[-300:])
            starts = [x.split("] ", 1)[0].split(" ", 3)[3] + "] " + x.split("] ", 1)[1].split(" 40M")[0]
                      for x in log.splitlines() if x.endswith(" start")]
            self.assertEqual(starts[:6], ["n [native] write W1 T2-l1128-k4", "n [native] write W2 T2-l1128-k4",
                                          "c [turn_vdn] write W1 T2-l1128-k4", "f [turn_vdn] write W1 T2-l1128-k4",
                                          "c [turn_vdn] read W1 T2-l1128-k4", "f [turn_vdn] read W1 T2-l1128-k4"])
            self.assertEqual(len(starts), 2 * (2 + 2 * 2 * 2))
            stubs = [x for x in log.splitlines() if x.startswith("STUB")]
            f = next(x for x in stubs if "RL_TAG=f " in x)
            for part in ("RL_SCAN_SAMPLE_STRIDE=16", "POLICY_SEED_BASE=5000", "RL_SETTING=128:4", "DECAY=0",
                         "LEVEL_READS=1", "MACHINE_CAL=off", "DBBENCH_TTL_SECONDS=0", "RL_BETA_STAR=10"):
                self.assertIn(part, f)
            self.assertIn("L0_BILL=1", next(x for x in stubs if "RL_TAG=c " in x))
            self.assertIn("POLICY_SEED_BASE=6000", stubs[-1])           # block 2: base + 1000
            settings = json.loads((root / "home" / "node_ops" / "tb" / "settings" / "f.T2.json").read_text())
            self.assertEqual((settings["trainer"]["gamma"], settings["plugin"]["turn_acting"],
                              settings["trainer"]["c_set"]), (0.5, 2, 3.1e-8))
            self.assertEqual({k: v for k, v in settings["plugin"].items() if k != "turn_acting"},
                             {k: v for k, v in TURN["plugin"].items() if k != "turn_acting"})

    def test_a_start_k_the_plugin_refuses_stops_the_queue_before_any_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kit(root, [{"T": 3, "L1": 256, "K": 16}])
            done, log = stub(root)
            self.assertEqual(done.returncode, 1)
            self.assertIn("INVALID c T3-l1256-k16: start K 16 is outside the plugin's [k0_min, k0_cap] = [2, 8]", log)
            self.assertIn("start K 16 is not on the K ladder", log)
            self.assertTrue(log.rstrip().endswith("EXIT=QUEUE_INVALID"))
            self.assertNotIn("STUB", log)

    def test_an_unset_key_is_removed_and_a_missing_one_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = json.loads((kit(root, [{"T": 2, "L1": 128, "K": 4}]) / "spec.json").read_text())
            spec["_dir"] = str(root / "kit")
            cal = root / "home" / "node_ops" / "machine-cal" / "this-machine"
            arm = {**spec["arms"][2], "unset": ["trainer.n_step", "plugin"]}
            settings, problems = RB.settings_for(spec, arm, cal)
            self.assertEqual(problems, [])
            self.assertNotIn("n_step", settings["trainer"])
            self.assertNotIn("plugin", settings)
            self.assertEqual(settings["trainer"]["gamma"], 0.5)
            _, problems = RB.settings_for(spec, {**arm, "unset": ["trainer.no_such_key"]}, cal)
            self.assertEqual(problems, ["f: unset trainer.no_such_key is not in base.json"])

    def test_a_missing_q_bar_stops_the_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kit(root, [{"T": 2, "L1": 128, "K": 4}], qbar={"W1": 50000.0})
            done, log = stub(root)
            self.assertIn("qbar.json has no positive q-bar for W2", log)
            self.assertTrue(log.rstrip().endswith("EXIT=QUEUE_INVALID"))


class ChecksTest(unittest.TestCase):
    def test_the_command_against_the_native_twin(self):
        root = Path("/r")
        native = ("db_bench --benchmarks=x --rl_host_log=/r/a/host_log.jsonl --reads=40000000 --db=/r/suite-dbs/W1/n "
                  "--ttl_seconds=0 --max_bytes_for_level_base=134217728")
        arm = ("db_bench --benchmarks=x --rl_host_log=/r/b/host_log.jsonl --reads=2000000 --db=/r/suite-dbs/W1/c "
               "--ttl_seconds=0 --max_bytes_for_level_base=134217728 --rl_plugin=/p.so --rl_plugin_config=/c.json "
               "--rl_scan_sample_stride=16")
        self.assertEqual(RB.norm(native, root), RB.norm(arm, root))
        self.assertNotEqual(RB.norm(native, root), RB.norm(arm.replace("134217728", "268435456"), root))

    def test_a_reused_twin_names_its_own_batch(self):
        """A native reused from an earlier batch names that batch's folders and the tree checker's old path;
        they are normalised, and the tree's identity is still compared."""
        root = Path("/repo/db/new")
        tail = ("taskset -c 0-7 /repo/build-dbbench/db_bench --benchmarks=x --db={db} --ttl_seconds=0 "
                "--max_bytes_for_level_base=134217728")
        head = ("copy-and-check {trees}/T2-l1128-k4-n20000000-s1000/db {db} /repo/.venv-dbbench/bin/python {check} "
                "{ident} ")
        native = (head + tail).format(trees="/repo/db/natives-20261129/suite-trees", ident="0ac2",
                                      db="/repo/db/natives-20261129/suite-dbs/W1/T2-l1128-k4/40M/T2/native",
                                      check="/repo/scripts/dbbench_pipeline/tree_identity.py")
        arm = (head + tail).format(trees="/repo/db/new/suite-trees", ident="0ac2",
                                   db="/repo/db/new/suite-dbs/W1/T2-l1128-k4-h-read/40M/T2/turn_vdn",
                                   check="/repo/scripts/dbbench_pipeline/lib/tree_identity.py")
        self.assertEqual(RB.norm(native, root), RB.norm(arm, root))
        self.assertNotEqual(RB.norm(native, root), RB.norm(arm.replace(" 0ac2 ", " 342f "), root))
        self.assertNotEqual(RB.norm(native, root), RB.norm(arm.replace("k4-n2", "k8-n2"), root))

    def test_a_prewarmed_copy_names_its_own_record(self):
        """PREWARM_TREE_COPY=1: each run's command names prewarm.json in its own result folder (tier4-20261215
        smoke on .176/.244 failed on exactly this); the prewarm itself must still be on both sides."""
        root = Path("/repo/db/b")
        cmd = ("bash -c S copy-and-check /repo/db/b/suite-trees/T5-l1512-k8-n20000000-s1000/db {db} "
               "/repo/.venv-dbbench/bin/python /repo/scripts/dbbench_pipeline/lib/tree_identity.py 0ac2 "
               "/repo/scripts/dbbench_pipeline/lib/prewarm_db.py {rd}/prewarm.json taskset -c 0-7 db_bench "
               "--benchmarks=x --rl_host_log={rd}/host_log.jsonl --reads={n} --db={db} --ttl_seconds=0{extra}")
        native = cmd.format(db="/repo/db/b/suite-dbs/W1/T5-l1512-k8-nat-read/40M/T5/native",
                            rd="/repo/db/b/nat-read-W1/T5-l1512-k8/40M/T5/native", n=40000000, extra="")
        arm = cmd.format(db="/repo/db/b/suite-dbs/W1/T5-l1512-k8-sl0v2-read/2M/T5/turn_vdn",
                         rd="/repo/db/b/sl0v2-read-W1/T5-l1512-k8/2M/T5/turn_vdn", n=2000000,
                         extra=" --rl_plugin=/p.so --rl_plugin_config=/c.json --rl_scan_sample_stride=16")
        self.assertEqual(RB.norm(native, root), RB.norm(arm, root))
        unwarmed = arm.replace("/repo/scripts/dbbench_pipeline/lib/prewarm_db.py /repo/db/b/sl0v2-read-W1/"
                               "T5-l1512-k8/2M/T5/turn_vdn/prewarm.json ", "")
        self.assertNotEqual(RB.norm(native, root), RB.norm(unwarmed, root))

    def test_isolated_twins_may_differ_only_in_eviction_record_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nat, fon = root / "native", root / "online"
            nat.mkdir()
            fon.mkdir()
            copy = "bash -c 'check && evict --evict' copy-and-check tree/db DBDIR py tree_identity.py abc"
            for run in (nat, fon):
                cmd = f"{copy} /lib/prewarm_db.py {run}/evict.json systemd-run -- db_bench"
                (run / "command.txt").write_text(cmd)
                self.assertIn("EVICTREC", RB.norm(cmd, root))
            self.assertTrue(RB.same_command(fon, nat, root))
            (fon / "command.txt").write_text(cmd.replace("abc", "def"))
            self.assertFalse(RB.same_command(fon, nat, root))
            (fon / "command.txt").write_text("systemd-run -- bash -c check copy-and-check tree/db "
                                            "DBDIR py tree_identity.py abc db_bench")
            self.assertFalse(RB.same_command(fon, nat, root))

    def test_ttl_config_and_lag(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "command.txt").write_text("db_bench --ttl_seconds=0 --x=1\n")
            (d / "rocksdb_LOG.txt").write_text("a\n  Options.ttl: 0\nb\n")
            (d / "metadata.env").write_text("experiment_fingerprint=w1:40M:dio0:ttl0:settle10\n")
            self.assertTrue(RB.ttl_ok(d, 0))
            self.assertFalse(RB.ttl_ok(d, 5))
            (d / "plugin_config.json").write_text(json.dumps({"seed": 5, "turn_acting": 2, "level_reads": 1}))
            self.assertEqual(RB.config_problems(d, {"plugin": {"turn_acting": 2, "x": 9}}, 5), [])
            self.assertEqual(RB.config_problems(d, {"plugin": {"turn_acting": 1}}, 6),
                             ["seed 5, want 6", "turn_acting 2, settings 1"])
            self.assertIsNone(RB.trainer_lag(d))
            (d / "host_log.jsonl").write_text("{}\n")
            (d / "turn_trainer_summary.json").write_text("{}\n")
            os.utime(d / "host_log.jsonl", (1000, 1000))
            os.utime(d / "turn_trainer_summary.json", (1007, 1007))
            self.assertEqual(RB.trainer_lag(d), 7)


class ReuseTest(unittest.TestCase):
    """The native arm's reuse_trees / reuse_runs: an earlier batch's tree is hard-linked and its completed natives
    copied (without their summaries) into this batch's folders before the block; a missing source, an existing
    folder or the stub copies nothing; a tree whose database was removed is not linked and its natives are not
    copied; the spec refuses the keys on another arm or outside <repo>/db, and reuse_runs without reuse_trees."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.old_repo = RB.batch_spec.REPO
        RB.batch_spec.REPO = self.repo
        old = self.repo / "db" / "old"
        tree = old / "suite-trees" / "T2-l1128-k4-n20000000-s1000"
        (tree / "db").mkdir(parents=True)
        (tree / "db" / "000009.sst").write_text("sst")
        (tree / "COMPLETED").write_text("")
        (old / "suite-trees" / "T2-l1128-k8-n20000000-s1000").mkdir()
        for w in ("W1",):            # W2 has no native there: it runs here
            run = old / f"suite-{w}" / "T2-l1128-k4" / "40M" / "T2" / "native"
            run.mkdir(parents=True)
            for f in ("COMPLETED", "command.txt", "host_log.jsonl", "run_summary.json", "turn_check.json"):
                (run / f).write_text(f)
        self.spec = {"name": "new", "ops_m": 40, "workloads": ["W1", "W2"], "priorities": ["read", "write"],
                     "arms": [{"tag": "n", "role": "native", "arm": "native", "reuse_trees": "old/suite-trees",
                               "reuse_runs": "old/suite-{W}/{setting}/40M/T{T}/native"}]}
        self.block = {"T": 2, "L1": 128, "K": 4}

    def tearDown(self):
        RB.batch_spec.REPO = self.old_repo
        self.tmp.cleanup()

    def batch(self, stub=False):
        return RB.Batch(self.spec, {"name": "pr"}, RB.Log(self.repo / "log.txt"), stub)

    def test_the_tree_is_linked_and_the_native_copied(self):
        self.batch().reuse(self.block)
        new = self.repo / "db" / "new"
        sst = new / "suite-trees" / "T2-l1128-k4-n20000000-s1000" / "db" / "000009.sst"
        old_sst = self.repo / "db" / "old" / "suite-trees" / "T2-l1128-k4-n20000000-s1000" / "db" / "000009.sst"
        self.assertTrue(os.path.samefile(sst, old_sst))                         # a hard link
        self.assertFalse((new / "suite-trees" / "T2-l1128-k8-n20000000-s1000").exists())
        run = new / "n-read-W1" / "T2-l1128-k4" / "40M" / "T2" / "native"
        self.assertEqual(sorted(p.name for p in run.iterdir()), ["COMPLETED", "command.txt", "host_log.jsonl"])
        old_cmd = self.repo / "db" / "old" / "suite-W1" / "T2-l1128-k4" / "40M" / "T2" / "native" / "command.txt"
        self.assertFalse(os.path.samefile(run / "command.txt", old_cmd))       # a copy
        self.assertFalse((new / "n-read-W2").exists())
        self.assertIn("reusing the native", (self.repo / "log.txt").read_text())
        (run / "host_log.jsonl").write_text("kept")                            # an existing folder stays
        self.batch().reuse(self.block)
        self.assertEqual((run / "host_log.jsonl").read_text(), "kept")
        self.assertEqual(list((new / "n-read-W1" / "T2-l1128-k4" / "40M" / "T2").iterdir()), [run])

    def test_sweep_db_cache_respects_isolate_flag(self):
        big = self.repo / "db" / "old" / "suite-trees" / "T2-l1128-k4-n20000000-s1000" / "db" / "big.sst"
        big.write_bytes(os.urandom(1 << 20))
        log = RB.Log(self.repo / "sweep_log.txt")
        RB.sweep_db_cache({"env": {"ISOLATE_TREE_COPY": 0}}, log)
        self.assertFalse((self.repo / "sweep_log.txt").exists())
        RB.sweep_db_cache({"env": {"ISOLATE_TREE_COPY": 1}}, log)
        text = (self.repo / "sweep_log.txt").read_text()
        self.assertIn("released cache for", text)

    def test_a_removed_tree_is_not_reused_nor_its_natives(self):
        """11-29 trees whose database was deleted to free disk: hd1 linked them and the tree step failed."""
        tree = self.repo / "db" / "old" / "suite-trees" / "T2-l1128-k4-n20000000-s1000"
        for marker in (True, False):
            with self.subTest(marker=marker):
                shutil.rmtree(tree / "db", ignore_errors=True)
                if marker:
                    (tree / "DATABASE_REMOVED").write_text("")
                else:
                    (tree / "DATABASE_REMOVED").unlink(missing_ok=True)
                self.batch().reuse(self.block)
                self.assertFalse((self.repo / "db" / "new").exists())
                self.assertIn("its database was removed", (self.repo / "log.txt").read_text())
        (tree / "db").mkdir()
        (tree / "DATABASE_REMOVED").write_text("")                             # the marker alone is enough
        self.batch().reuse(self.block)
        self.assertFalse((self.repo / "db" / "new").exists())

    def test_the_stub_copies_nothing_and_no_keys_no_reuse(self):
        self.batch(stub=True).reuse(self.block)
        self.assertFalse((self.repo / "db" / "new").exists())
        self.assertIn("(stub)", (self.repo / "log.txt").read_text())
        for key in ("reuse_trees", "reuse_runs"):
            del self.spec["arms"][0][key]
        self.batch().reuse(self.block)
        self.assertFalse((self.repo / "db" / "new").exists())

    def test_the_spec_checks_the_keys(self):
        base = {"name": "x", "ops_m": 40, "beta_star": 10, "workloads": ["W1"], "priorities": ["read"],
                "machines": [{"name": "pr", "blocks": [{"T": 2, "L1": 128, "K": 4}]}]}
        good = {"tag": "n", "role": "native", "arm": "native", "reuse_trees": "a/suite-trees",
                "reuse_runs": "a/suite-{W}/{setting}/40M/T{T}/native"}
        self.assertEqual(RB.batch_spec.check({**base, "arms": [good]}), [])
        for bad, why in (({"reuse_runs": "a/{setting}"}, "{W}"), ({"reuse_trees": None}, "needs reuse_trees"),
                         ({"reuse_trees": "/abs"}, "under <repo>/db"),
                         ({"reuse_trees": "../x"}, "under <repo>/db"), ({"reuse_trees": 3}, "under <repo>/db")):
            problems = RB.batch_spec.check({**base, "arms": [{**good, **bad}]})
            self.assertTrue(any(why in x for x in problems), (bad, problems))
        other = {"tag": "s", "role": "treatment", "arm": "static:a", "reuse_trees": "a/suite-trees"}
        self.assertTrue(any("the native arm's" in x for x in RB.batch_spec.check({**base, "arms": [good, other]})))


class MachinesTest(unittest.TestCase):
    def test_the_status_line(self):
        log = "\n".join([
            "=== 2026-12-01 10:00:00 block 1 T2-l1128-k4 at 0 min, seed base 1000",
            "=== 2026-12-01 10:10:00 n [native] write W1 T2-l1128-k4 40M seed base 1000 rc=0",
            "=== 2026-12-01 10:20:00 c [turn_vdn] write W1 T2-l1128-k4 40M seed base 1000 rc=5",
            "TTLCHECK FAIL ttl 0 not in the command, the RocksDB LOG or the fingerprint",
            "SKIPPED=0", "EXIT=1"])
        line = MA.status_line(log)
        self.assertTrue(line.startswith("runs 2, fail lines 2 | block 1 T2-l1128-k4"), line)
        self.assertTrue(line.endswith("| EXIT=1"))
        self.assertEqual(MA.status_line(""), "no log")

    def test_local_and_busy(self):
        self.assertTrue(MA.is_local({"ip": "10.0.0.1"}, {"10.0.0.1"}))
        self.assertFalse(MA.is_local({"ip": "10.0.0.2"}, {"10.0.0.1"}))
        self.assertIn("tmux has-session -t =v3b", MA.busy_cmd("v3b"))


if __name__ == "__main__":
    unittest.main()
