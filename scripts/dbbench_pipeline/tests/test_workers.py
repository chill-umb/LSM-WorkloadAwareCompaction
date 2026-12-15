"""The `workers` mode of 01_preflight.sh and 02_calibrate_machine.sh (lib/workers.sh), and the calibration spec
(lib/calibration_spec.py). Each machine is a folder of its own: a stand-in ssh runs the command there with HOME set
to it (stdin passed on), a stand-in tmux runs a new session's command at once and reports a session as running for
one look when a test marks it so, and stand-in preflight and calibration scripts in a fake repository record their
environment and fail where a test says."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE / "lib"))
import calibration_spec  # noqa: E402

SSH = r"""#!/usr/bin/env bash
echo "ssh $*" >> "$CALLS"
while (( $# )); do
  case "$1" in -n) shift ;; -o|-i) shift 2 ;; *) break ;; esac
done
ip="${1#*@}"; shift
case " $UNREACHABLE " in *" $ip "*)
  echo "ssh: connect to host $ip port 22: Connection timed out" >&2; exit 255 ;; esac
export HOME="$HOMES/$ip" FAKE_IP="$ip"
mkdir -p "$HOME"
cd "$HOME"
exec bash -c "$*"
"""
TMUX = r"""#!/usr/bin/env bash
echo "tmux $* [${FAKE_IP:-self}]" >> "$CALLS"
case "$1" in
  has-session)
    running="$HOME/.tmux-running-${3#=}"
    [[ -e "$running" ]] || exit 1
    rm -f "$running" ;;
  new-session) bash -c "$5" ;;
esac
"""
PGREP = r"""#!/usr/bin/env bash
[[ " $BUSY " == *" ${FAKE_IP:-self} "* ]]
"""
HOSTNAME = r"""#!/usr/bin/env bash
if [[ "${1:-}" == -I ]]; then echo "$SELF_IPS"; elif [[ -n "${FAKE_IP:-}" ]]; then echo "node-$FAKE_IP"; else echo prime; fi
"""
PREFLIGHT = r"""#!/usr/bin/env bash
echo "preflight on ${FAKE_IP:-self} confirm=$CONFIRM_PREFLIGHT_VERIFICATION" >> "$CALLS"
echo "[step 1] PASS"
case " $FAIL_HOSTS " in *" ${FAKE_IP:-self} "*)
  echo "[step 4] FAIL: the evaluator refused the arm" >&2; exit 1 ;; esac
echo "passed: 1 2 3 4 5 6"
echo "skipped: none"
"""
CALIBRATE = r"""#!/usr/bin/env bash
echo "calibrate on ${FAKE_IP:-self} T=$CAL_T ops=$CAL_OPS tag=$CAL_TAG dir=$MACHINE_CAL_DIR nvme=$NVME" \
     "root_disk=$ALLOW_ROOT_DISK setting=$CAL_SETTING base=$BASE_PRICES_FILE prices=$PRICES_FILE" \
     "short=${PREFLIGHT_SHORT_RUN_MAX_M:-} confirm=$CONFIRM_MACHINE_CALIBRATION" >> "$CALLS"
case " $FAIL_T " in *" ${FAKE_IP:-self}:$CAL_T "*)
  echo "[38] fit: no preflight turn smoke; c_set not measured" >&2; echo "MACHINE_CAL_EXIT=5"; exit 5 ;; esac
echo "MACHINE_CAL_EXIT=0"
"""


class WorkersBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, text in (("ssh", SSH), ("tmux", TMUX), ("pgrep", PGREP), ("hostname", HOSTNAME)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        self.repo = self.root / "repo"
        steps = self.repo / "scripts" / "dbbench_pipeline"
        steps.mkdir(parents=True)
        (steps / "01_preflight.sh").write_text(PREFLIGHT)
        (steps / "02_calibrate_machine.sh").write_text(CALIBRATE)
        self.homes = self.root / "homes"
        self.homes.mkdir()
        self.home = self.root / "prime"
        self.home.mkdir()
        key = self.root / "key.pem"
        key.write_text("key\n")
        self.ips = self.root / "worker_private_ip.txt"
        self.env = {
            **os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(self.home),
            "NODE_OPS_DIR": str(self.home / "node_ops"), "CALLS": str(self.root / "calls.txt"),
            "HOMES": str(self.homes), "WORKER_IP_FILE": str(self.ips), "MACHINES_SSH_KEY": str(key),
            "MACHINES_USER": "cc", "WORKERS_POLL_SECONDS": "0", "WORKERS_REMOTE_ROOT": str(self.repo),
            "PYTHON_VENV": str(self.root / "no-venv"), "SELF_IPS": "10.9.9.9",
            "UNREACHABLE": "", "BUSY": "", "FAIL_HOSTS": "", "FAIL_T": ""}

    def run_step(self, script, listing, *args, **overrides):
        self.ips.write_text(listing)
        return subprocess.run(["bash", str(PIPELINE / script), *args], env={**self.env, **overrides},
                              capture_output=True, text=True)

    def calls(self, prefix=""):
        path = self.root / "calls.txt"
        return [x for x in (path.read_text().splitlines() if path.exists() else []) if x.startswith(prefix)]

    @staticmethod
    def lines(ran):
        return {x.split()[1].rstrip(":"): x for x in ran.stdout.splitlines() if x[:5] in ("[01] ", "[02] ")
                and x.split()[1][0].isdigit()}


class PreflightWorkersTest(WorkersBase):
    def preflight(self, listing, **overrides):
        return self.run_step("01_preflight.sh", listing, "workers",
                             **{"CONFIRM_PREFLIGHT_VERIFICATION": "YES", **overrides})

    def test_every_machine_runs_its_preflight_in_tmux_and_reports(self):
        ran = self.preflight("1 10.0.0.11\n2 10.0.0.12\n")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.strip().splitlines()[-1], "PREFLIGHT_EXIT=0")
        lines = self.lines(ran)
        self.assertEqual(sorted(lines), ["10.0.0.11", "10.0.0.12"])
        for ip, line in lines.items():
            self.assertIn(f"(node-{ip}): SUCCESS, preflight passed (skipped: none)", line)
        self.assertEqual(sorted(self.calls("preflight")),
                         ["preflight on 10.0.0.11 confirm=YES", "preflight on 10.0.0.12 confirm=YES"])
        self.assertEqual(len(self.calls("tmux new-session -d -s fleet-preflight")), 2)
        job = self.homes / "10.0.0.11" / "node_ops" / "fleet-jobs" / "fleet-preflight.log"
        self.assertEqual(job.read_text().splitlines()[-1], "JOB_EXIT=0")
        self.assertIn("all 2 machine(s) passed", ran.stdout)

    def test_each_failure_is_named_and_a_busy_machine_is_left_alone(self):
        ran = self.preflight("10.0.0.11\n10.0.0.12\n10.0.0.13\n10.0.0.14\n",
                             FAIL_HOSTS="10.0.0.12", BUSY="10.0.0.13", UNREACHABLE="10.0.0.14")
        self.assertEqual(ran.returncode, 1)
        self.assertEqual(ran.stdout.strip().splitlines()[-1], "PREFLIGHT_EXIT=1")
        lines = self.lines(ran)
        self.assertIn("SUCCESS", lines["10.0.0.11"])
        self.assertIn("FAILED, exit 1: [step 4] FAIL: the evaluator refused the arm", lines["10.0.0.12"])
        self.assertIn("FAILED, a db_bench is running there", lines["10.0.0.13"])
        self.assertIn("FAILED, unreachable: ssh: connect to host 10.0.0.14", lines["10.0.0.14"])
        self.assertIn("passed: 1 of 4; not passed: 10.0.0.12 10.0.0.13 10.0.0.14", ran.stdout)
        self.assertFalse([x for x in self.calls("preflight") if "10.0.0.13" in x])

    def test_a_running_session_is_waited_for_not_started_again(self):
        home = self.homes / "10.0.0.11"
        (home / "node_ops" / "fleet-jobs").mkdir(parents=True)
        (home / ".tmux-running-fleet-preflight").touch()
        (home / "node_ops" / "fleet-jobs" / "fleet-preflight.log").write_text(
            "passed: 1 2 3 4 6\nskipped: 5=no prices\nJOB_EXIT=0\n")
        ran = self.preflight("10.0.0.11\n")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("SUCCESS, preflight passed (skipped: 5=no prices)", self.lines(ran)["10.0.0.11"])
        self.assertEqual(self.calls("preflight"), [])
        self.assertEqual(self.calls("tmux new-session"), [])

    def test_this_machine_runs_here(self):
        ran = self.preflight("10.9.9.9\n")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("(prime): SUCCESS", self.lines(ran)["10.9.9.9"])
        self.assertEqual(self.calls("ssh"), [])
        self.assertEqual(self.calls("preflight"), ["preflight on self confirm=YES"])

    def test_confirmation_and_usage(self):
        ran = self.run_step("01_preflight.sh", "10.0.0.11\n", "workers")
        self.assertEqual(ran.returncode, 2)
        self.assertIn("CONFIRM_PREFLIGHT_VERIFICATION=YES", ran.stderr)
        ran = self.run_step("01_preflight.sh", "10.0.0.11\n", "bogus", CONFIRM_PREFLIGHT_VERIFICATION="YES")
        self.assertEqual(ran.returncode, 2)
        self.assertIn("usage", ran.stderr)
        self.assertEqual(self.calls("ssh"), [])


class CalibrateWorkersTest(WorkersBase):
    def calibrate(self, listing, spec, **overrides):
        path = self.root / "calibration.json"
        path.write_text(json.dumps(spec))
        return self.run_step("02_calibrate_machine.sh", listing, "workers", str(path),
                             **{"CONFIRM_MACHINE_CALIBRATION": "YES", **overrides})

    def test_each_named_machine_calibrates_its_t_values_in_turn(self):
        ran = self.calibrate("1 10.0.0.11\n2 10.0.0.12\n3 10.0.0.13\n",
                             {"workloads": ["W3", "W4"], "machines": {"1": [2, 3], "2": [4]}})
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.strip().splitlines()[-1], "MACHINE_CAL_EXIT=0")
        lines = self.lines(ran)
        self.assertEqual(sorted(lines), ["10.0.0.11", "10.0.0.12"])
        self.assertIn("(node-10.0.0.11): SUCCESS, calibrated T2, T3 (W3:40 W4:40; "
                      "~/node_ops/machine-cal/this-machine-T<T>)", lines["10.0.0.11"])
        self.assertIn("SUCCESS, calibrated T4 ", lines["10.0.0.12"])
        self.assertFalse([x for x in self.calls() if "10.0.0.13" in x])
        runs = self.calls("calibrate on 10.0.0.11")
        self.assertEqual([x.split()[3] for x in runs], ["T=2", "T=3"])
        home = self.homes / "10.0.0.11"
        self.assertEqual(runs[0], (
            f"calibrate on 10.0.0.11 T=2 ops=W3:40 W4:40 tag=thismachinet2 "
            f"dir={home}/node_ops/machine-cal/this-machine-T2 nvme={self.repo}/db root_disk=1 setting=128:4 "
            f"base={home}/node_ops/prices/prices.base.v5.json prices={home}/node_ops/prices/prices.provisional.v5.json"
            f" short= confirm=YES"))
        self.assertEqual(len(self.calls("tmux new-session -d -s fleet-calibrate")), 2)
        # One log per calibration and T (12-14: a shared calibrate-T<T>.log was overwritten).
        jobs = home / "node_ops" / "fleet-jobs"
        self.assertTrue((jobs / "calibrate-this-machine-T2.log").is_file())
        self.assertTrue((jobs / "calibrate-this-machine-T3.log").is_file())
        self.assertFalse((jobs / "calibrate-T2.log").exists())

    def test_a_failed_t_is_named_and_the_next_t_still_runs(self):
        ran = self.calibrate("1 10.0.0.11\n2 10.0.0.12\n",
                             {"workloads": ["W1"], "machines": {"1": [2, 3, 5], "2": [4]}}, FAIL_T="10.0.0.11:3")
        self.assertEqual(ran.returncode, 5)
        self.assertEqual(ran.stdout.strip().splitlines()[-1], "MACHINE_CAL_EXIT=5")
        lines = self.lines(ran)
        self.assertIn("FAILED, T3 MACHINE_CAL_EXIT=5 [38] fit: no preflight turn smoke; c_set not measured",
                      lines["10.0.0.11"])
        self.assertIn("SUCCESS", lines["10.0.0.12"])
        self.assertEqual([x.split()[3] for x in self.calls("calibrate on 10.0.0.11")], ["T=2", "T=3", "T=5"])
        self.assertIn("calibrated: 1 of 2; not calibrated: 10.0.0.11", ran.stdout)

    def test_name_ops_setting_and_no_preflight(self):
        ran = self.calibrate("4 10.0.0.14\n", {"workloads": ["W5"], "machines": {"4": [8]}, "name": "w5only",
                                               "ops_m": 20, "setting": "64:2", "preflight": 0,
                                               "base_prices": "/data/base.json"})
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        run = self.calls("calibrate on 10.0.0.14")[0]
        for part in ("T=8", "ops=W5:20", "tag=w5onlyt8", "dir=" + str(self.homes / "10.0.0.14")
                     + "/node_ops/machine-cal/w5only-T8", "setting=64:2", "base=/data/base.json", "short=20"):
            self.assertIn(part, run)

    def test_a_bad_spec_touches_no_machine(self):
        ran = self.calibrate("1 10.0.0.11\n", {"workloads": ["W1"], "machines": {"2": [4]}})
        self.assertEqual(ran.returncode, 2)
        self.assertIn("machine '2' is not in the worker list", ran.stderr)
        ran = self.calibrate("1 10.0.0.11\n", {"workload": ["W1"], "machines": {"1": [4]}})
        self.assertEqual(ran.returncode, 2)
        self.assertIn("did you mean 'workloads'", ran.stderr)
        self.assertEqual(self.calls("ssh"), [])

    def test_confirmation_and_usage(self):
        ran = self.run_step("02_calibrate_machine.sh", "1 10.0.0.11\n", "workers", "x.json")
        self.assertEqual(ran.returncode, 2)
        self.assertIn("CONFIRM_MACHINE_CALIBRATION=YES", ran.stderr)
        ran = self.run_step("02_calibrate_machine.sh", "1 10.0.0.11\n", "workers", CONFIRM_MACHINE_CALIBRATION="YES")
        self.assertEqual(ran.returncode, 2)
        self.assertIn("usage", ran.stderr)


class CalibrationSpecTest(unittest.TestCase):
    LISTED = [("1", "10.0.0.11"), ("2", "10.0.0.12"), ("3", "10.0.0.13"), ("4", "10.0.0.14")]

    def plan(self, **spec):
        return calibration_spec.plan(spec, self.LISTED)

    def refused(self, says, **spec):
        with self.assertRaises(calibration_spec.SpecError) as e:
            self.plan(**spec)
        self.assertIn(says, str(e.exception))

    def test_the_owners_example_with_defaults(self):
        lines = self.plan(workloads=["W1", "W2", "W3", "W4", "W5"],
                          machines={"1": [2, 3], "2": [4, 5], "3": [6, 7], "4": [8]})
        self.assertEqual(lines, [
            "set ops W1:40 W2:40 W3:40 W4:40 W5:40", "set name this-machine", "set tag thismachine",
            "set setting 128:4", "set base_prices ~/node_ops/prices/prices.base.v5.json",
            "set prices ~/node_ops/prices/prices.provisional.v5.json", "set preflight 1",
            "machine 1 10.0.0.11 2 3", "machine 2 10.0.0.12 4 5", "machine 3 10.0.0.13 6 7",
            "machine 4 10.0.0.14 8"])

    def test_machines_follow_the_list_order_and_unnamed_ones_are_skipped(self):
        lines = self.plan(workloads=["W2"], machines={"4": [8], "2": [3]})
        self.assertEqual([x for x in lines if x.startswith("machine")],
                         ["machine 2 10.0.0.12 3", "machine 4 10.0.0.14 8"])

    def test_tag_from_name(self):
        self.assertIn("set tag cal2026w345", self.plan(workloads=["W3"], machines={"1": [2]}, name="2026-w345"))
        self.assertIn("set preflight 0", self.plan(workloads=["W3"], machines={"1": [2]}, preflight=False))

    def test_refusals(self):
        self.refused("'machines' is missing", workloads=["W1"])
        self.refused("did you mean 'machines'", workloads=["W1"], machine={"1": [2]})
        self.refused("'workloads' is a list", workloads=["W6"], machines={"1": [2]})
        self.refused("'workloads' is a list", workloads=["W1", "W1"], machines={"1": [2]})
        self.refused("'workloads' is a list", workloads=[], machines={"1": [2]})
        self.refused("machine '9' is not in the worker list", workloads=["W1"], machines={"9": [2]})
        for bad in ([], [1], [2, 2], ["3"], [True], 3):
            self.refused("T values", workloads=["W1"], machines={"1": bad})
        self.refused("'machines' maps", workloads=["W1"], machines={})
        self.refused("'ops_m'", workloads=["W1"], machines={"1": [2]}, ops_m=0)
        self.refused("'name'", workloads=["W1"], machines={"1": [2]}, name="a b")
        self.refused("'setting'", workloads=["W1"], machines={"1": [2]}, setting="128")
        self.refused("'preflight'", workloads=["W1"], machines={"1": [2]}, preflight=2)

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "s.json"
            spec.write_text(json.dumps({"workloads": ["W1"], "machines": {"1": [2]}}))
            ran = subprocess.run([sys.executable, str(PIPELINE / "lib" / "calibration_spec.py"), str(spec)],
                                 input="1 10.0.0.11\n", capture_output=True, text=True)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            self.assertEqual(ran.stdout.splitlines()[-1], "machine 1 10.0.0.11 2")
            spec.write_text("{not json")
            ran = subprocess.run([sys.executable, str(PIPELINE / "lib" / "calibration_spec.py"), str(spec)],
                                 input="1 10.0.0.11\n", capture_output=True, text=True)
            self.assertEqual(ran.returncode, 2)
            self.assertIn("cannot read the calibration spec", ran.stderr)


if __name__ == "__main__":
    unittest.main()
