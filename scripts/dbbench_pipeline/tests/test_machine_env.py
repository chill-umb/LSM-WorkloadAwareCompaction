"""config.sh's per-machine file (MACHINE_ENV_FILE, default ~/node_ops/machine.env).

A machine type other than the NCAR Zen 5 nodes gives its build target and CPU pinning there: the file replaces
config.sh's defaults, the environment wins over the file, and anything but the listed keys as KEY=VALUE is refused
before a step uses a wrong value.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

PIPELINE = Path(__file__).resolve().parents[1]
ROOT = PIPELINE.parents[1]
KEYS = ("ROCKSDB_PORTABLE", "DBBENCH_CPUS", "CONTROLLER_CPUS")
SHOW = ('for k in ROCKSDB_PORTABLE DBBENCH_CPUS CONTROLLER_CPUS MACHINE_ENV_APPLIED; do '
        'printf "%s=%s|\\n" "$k" "${!k-<unset>}"; done')


class MachineEnvTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "machine.env"

    def source(self, text=None, body=SHOW, **env):
        """Sources config.sh in a fresh bash; returns (exit code, {name: value}, stderr)."""
        if text is not None:
            self.file.write_text(text)
        base = {k: v for k, v in os.environ.items() if k not in KEYS and not k.startswith("MACHINE_ENV")}
        base.update({"PROJECT_ROOT": str(ROOT), "MACHINE_ENV_FILE": str(self.file), **env})
        script = f'source "$1/config.sh" >/dev/null || exit 9\n{body}'
        r = subprocess.run(["bash", "-c", script, "config", str(PIPELINE / "lib")], env=base,
                           capture_output=True, text=True)
        values = dict(line[:-1].split("=", 1) for line in r.stdout.splitlines() if line.endswith("|"))
        return r.returncode, values, r.stderr

    def test_no_file_keeps_the_defaults(self):
        for env in ({}, {"MACHINE_ENV_FILE": ""}):
            code, v, _ = self.source(**env)
            self.assertEqual(code, 0)
            self.assertEqual((v["ROCKSDB_PORTABLE"], v["DBBENCH_CPUS"], v["CONTROLLER_CPUS"]),
                             ("znver5", "0-7", "8"))
            self.assertEqual(v["MACHINE_ENV_APPLIED"], "")

    def test_the_default_path_is_under_node_ops(self):
        node_ops = self.dir / "node_ops"
        node_ops.mkdir()
        (node_ops / "machine.env").write_text("ROCKSDB_PORTABLE=cascadelake\n")
        base = {k: v for k, v in os.environ.items() if k not in KEYS and not k.startswith("MACHINE_ENV")}
        base.update(PROJECT_ROOT=str(ROOT), HOME=str(self.dir))
        base.pop("NODE_OPS_DIR", None)
        out = subprocess.run(["bash", "-c", 'source "$1/config.sh" >/dev/null; echo "$ROCKSDB_PORTABLE $MACHINE_ENV_FILE"',
                              "config", str(PIPELINE / "lib")], env=base, capture_output=True, text=True).stdout
        self.assertEqual(out.split(), ["cascadelake", str(node_ops / "machine.env")])

    def test_the_file_replaces_the_defaults(self):
        code, v, _ = self.source("# TACC cascadelake_r\n\nROCKSDB_PORTABLE=cascadelake\n"
                                 "  DBBENCH_CPUS=0,4,8,12,16,20,24,28   # socket 0\n"
                                 'CONTROLLER_CPUS="1"')  # no newline at the end
        self.assertEqual(code, 0)
        self.assertEqual((v["ROCKSDB_PORTABLE"], v["DBBENCH_CPUS"], v["CONTROLLER_CPUS"]),
                         ("cascadelake", "0,4,8,12,16,20,24,28", "1"))
        self.assertEqual(v["MACHINE_ENV_APPLIED"],
                         "ROCKSDB_PORTABLE=cascadelake DBBENCH_CPUS=0,4,8,12,16,20,24,28 CONTROLLER_CPUS=1")

    def test_the_environment_wins_over_the_file(self):
        text = "ROCKSDB_PORTABLE=cascadelake\nDBBENCH_CPUS=0,4\nCONTROLLER_CPUS=1\n"
        code, v, _ = self.source(text, DBBENCH_CPUS="2-3")
        self.assertEqual(code, 0)
        self.assertEqual((v["ROCKSDB_PORTABLE"], v["DBBENCH_CPUS"], v["CONTROLLER_CPUS"]),
                         ("cascadelake", "2-3", "1"))
        self.assertEqual(v["MACHINE_ENV_APPLIED"], "ROCKSDB_PORTABLE=cascadelake CONTROLLER_CPUS=1")
        # An empty pinning in the environment still means unpinned.
        code, v, _ = self.source(text, DBBENCH_CPUS="", CONTROLLER_CPUS="")
        self.assertEqual((v["DBBENCH_CPUS"], v["CONTROLLER_CPUS"]), ("", ""))

    def test_an_empty_value_in_the_file_unpins(self):
        code, v, _ = self.source("DBBENCH_CPUS=\nCONTROLLER_CPUS=''\n")
        self.assertEqual(code, 0)
        self.assertEqual((v["DBBENCH_CPUS"], v["CONTROLLER_CPUS"], v["ROCKSDB_PORTABLE"]), ("", "", "znver5"))

    def test_a_bad_file_is_refused_and_names_the_line(self):
        cases = (
            ("DBBENCH_CPUS=0-7\nNVME=/data\n", "line 2: NVME is not one of"),
            ("DBBENCH_CPUS=0-7\nDBBENCH_CPUS=0-3\n", "line 2: DBBENCH_CPUS is given twice"),
            ("ROCKSDB_PORTABLE=cascadelake\nexport CONTROLLER_CPUS=1\n", "line 2 is not KEY=VALUE"),
            ("CONTROLLER_CPUS=$(touch x)\n", "line 1: CONTROLLER_CPUS's value '$(touch x)' has characters"),
            ("DBBENCH_CPUS=0 4\n", "line 1: DBBENCH_CPUS's value '0 4' has characters"),
            ("rocksdb_portable=x\n", "line 1 is not KEY=VALUE"),
        )
        for text, message in cases:
            code, v, err = self.source(text)
            self.assertEqual(code, 9, text)
            self.assertIn(f"{self.file} {message}", err, text)
        self.assertFalse((Path.cwd() / "x").exists())
        self.file.unlink()
        self.file.mkdir()
        code, _, err = self.source()
        self.assertEqual(code, 9)
        self.assertIn("cannot read MACHINE_ENV_FILE", err)

    def test_sourcing_twice_keeps_the_values_and_the_record(self):
        code, v, _ = self.source("ROCKSDB_PORTABLE=cascadelake\nCONTROLLER_CPUS=1\n",
                                 body=f'source "$1/config.sh" >/dev/null || exit 8\n{SHOW}')
        self.assertEqual(code, 0)
        self.assertEqual((v["ROCKSDB_PORTABLE"], v["CONTROLLER_CPUS"]), ("cascadelake", "1"))
        self.assertEqual(v["MACHINE_ENV_APPLIED"], "ROCKSDB_PORTABLE=cascadelake CONTROLLER_CPUS=1")

    def test_a_child_step_reads_the_file_too(self):
        # The values are not exported; a step started from a step sources config.sh again and gets the same.
        code, v, _ = self.source("CONTROLLER_CPUS=1\n",
                                 body='bash -c \'source "$1/config.sh" >/dev/null; printf "CONTROLLER_CPUS=%s|\\n" '
                                      '"$CONTROLLER_CPUS"\' child "$1"')
        self.assertEqual(code, 0)
        self.assertEqual(v["CONTROLLER_CPUS"], "1")


if __name__ == "__main__":
    unittest.main()
